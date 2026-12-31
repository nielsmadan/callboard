import CallboardKit
import Foundation
import Synchronization
import Testing

@MainActor @Suite("Fleet")
struct FleetTests {
    private let sharedID = "group:release"
    private let suite = "callboard-fleet-\(UUID().uuidString)"

    @Test func groupedSectionsFollowMachineOrderAndRecentUsesMessageDates() async throws {
        let defaults = try #require(UserDefaults(suiteName: suite))
        defer { defaults.removePersistentDomain(forName: suite) }
        let local = TestMachine(defaults: defaults)
        let studio = try TestMachine(RemoteHost(destination: "studio"), defaults: defaults)
        let fleet = Fleet(feeds: [local.feed, studio.feed])
        fleet.start()
        defer { fleet.stop() }
        let left = try #require(await local.source.feed(0))
        let right = try #require(await studio.source.feed(0))
        left.yield(Make.snapshot([
            Make.conversation("dm:nanna"),
            Make.conversation(sharedID, name: "release", seqs: [100], joining: ["open": true, "remote_open": false])
        ]))
        right.yield(Make.snapshot([
            Make.conversation(sharedID, name: "release", seqs: [2], lastAt: "2026-11-15T09:00:00Z"),
            Make.conversation("group:archive", name: "archive", seqs: [1], archived: true)
        ]))
        try #require(await eventually { fleet.state == .live })
        #expect(fleet.storeDescription == "This Mac · \(Make.store)\nstudio · \(Make.store)")

        let grouped = fleet.sections(mode: .grouped)
        #expect(grouped.map(\.title) == ["This Mac", "studio"])
        #expect(grouped.map { $0.rows.map(\.id) } == [
            ["local|group:release", "local|dm:nanna"], ["host:studio|group:release"]
        ])
        let recent = fleet.sections(mode: .recent).flatMap(\.rows)
        #expect(recent.map(\.id) == ["host:studio|group:release", "local|group:release", "local|dm:nanna"])
        #expect(recent.map(\.machine) == ["studio", "This Mac", "This Mac"])
        #expect(recent.map(\.joining?.local) == [.unknown, .open, nil])
        #expect(recent.map(\.joining?.pairedMachines) == [.unknown, .closed, nil])
        fleet.show(.archive)
        #expect(fleet.sections(mode: .grouped).flatMap(\.rows).map(\.id) == ["host:studio|group:archive"])
    }

    @Test func historyAndViewMarksFollowTheMachineEvenWhenStoreAndConversationIDsMatch() async throws {
        let defaults = try #require(UserDefaults(suiteName: suite))
        defer { defaults.removePersistentDomain(forName: suite) }
        let initial = Make.conversation(sharedID, name: "release", seqs: [1])
        let localChat = Make.conversation(sharedID, name: "release", seqs: [1, 2])
        let remoteChat = Make.conversation(sharedID, name: "release", seqs: [1, 2, 3])
        let local = TestMachine(defaults: defaults, reader: FakeReader(pages: [
            sharedID: Make.page(localChat, [Make.message(2, in: sharedID, body: "from this Mac")])
        ]))
        let recent = Make.page(remoteChat, [Make.message(3, in: sharedID, body: "from studio")], more: true)
        let older = Make.page(remoteChat, [Make.message(2, in: sharedID, body: "older from studio")])
        let studioReader = FakeReader { request in request.before == nil ? recent : older }
        let studio = try TestMachine(RemoteHost(destination: "studio"), defaults: defaults, reader: studioReader)
        let fleet = Fleet(feeds: [local.feed, studio.feed])
        fleet.start()
        defer { fleet.stop() }
        let left = try #require(await local.source.feed(0))
        let right = try #require(await studio.source.feed(0))
        left.yield(Make.snapshot([initial]))
        right.yield(Make.snapshot([initial]))
        try #require(await eventually { fleet.state == .live })
        left.yield(Make.batch([], touching: [localChat]))
        right.yield(Make.batch([], touching: [remoteChat]))
        try #require(await eventually { fleet.totalNew == 3 })

        fleet.isViewing = true
        await fleet.select("host:studio|\(sharedID)")
        let selected = try #require(fleet.selected)
        #expect(selected.id == "host:studio|\(sharedID)")
        #expect(selected.machine == "studio")
        #expect(selected.conversation.messages == 3)
        #expect(selected.thread.messages.map(\.body) == ["from studio"])
        #expect(selected.attachments.remoteDestination == "studio")
        #expect(fleet.totalNew == 1)
        let reopenedLocal = LocalViewTracker(defaults: defaults, command: local.command)
        let reopenedRemote = LocalViewTracker(defaults: defaults, command: studio.command)
        let localSummary = Make.summary(localChat)
        let remoteSummary = Make.summary(remoteChat)
        reopenedLocal.begin(store: Make.store, snapshot: [localSummary])
        reopenedRemote.begin(store: Make.store, snapshot: [remoteSummary])
        #expect(reopenedLocal.newCount(for: localSummary) == 1)
        #expect(reopenedRemote.newCount(for: remoteSummary) == 0)
        await fleet.loadOlder()
        #expect(fleet.selected?.thread.messages.map(\.body) == ["older from studio", "from studio"])
        #expect(await studioReader.requests.map(\.before) == [nil, 3])

        await fleet.select("local|\(sharedID)")
        #expect(fleet.selected?.thread.messages.map(\.body) == ["from this Mac"])
        #expect(fleet.selectedId == "local|\(sharedID)")
        #expect(fleet.totalNew == 0)
        await fleet.select("host:studio|\(sharedID)")
        #expect(fleet.selectedId == "host:studio|\(sharedID)")
        fleet.show(.archive)
        #expect(fleet.selected == nil)
    }

    @Test func oneTerminalFailureLeavesTheOtherMachineAvailable() async throws {
        let defaults = try #require(UserDefaults(suiteName: suite))
        defer { defaults.removePersistentDomain(forName: suite) }
        let local = TestMachine(defaults: defaults)
        let studio = try TestMachine(RemoteHost(destination: "studio"), defaults: defaults)
        let fleet = Fleet(feeds: [local.feed, studio.feed])
        fleet.start()
        defer { fleet.stop() }
        let left = try #require(await local.source.feed(0))
        let right = try #require(await studio.source.feed(0))
        let initial = Make.conversation(sharedID, seqs: [1])
        left.yield(Make.snapshot([initial]))
        let error = CallboardError.unsupportedSchema(2)
        right.finish(throwing: error)
        let problem = "studio: \(error.localizedDescription)"
        try #require(await eventually { fleet.state == .partialFailure(problem) && !fleet.isEmpty })

        left.yield(Make.batch([], touching: [Make.conversation(sharedID, seqs: [1, 2])]))
        #expect(await eventually { fleet.totalNew == 1 })
        #expect(fleet.sections(mode: .grouped).compactMap(\.title) == ["This Mac"])
        #expect(fleet.canRetry)
        fleet.retryFailed { nil }
        let retry = try #require(await studio.source.feed(1))
        retry.yield(Make.snapshot([initial]))
        try #require(await eventually { fleet.state == .live })
        #expect(local.source.calls == 1)
        retry.finish(throwing: error)
        left.finish(throwing: error)
        #expect(await eventually { fleet.state == .failed("This Mac: \(error.localizedDescription)\n\(problem)") })
    }

    @Test func theLocalExecutableCanAppearWhileTheRemoteFeedIsLive() async throws {
        let defaults = try #require(UserDefaults(suiteName: suite))
        defer { defaults.removePersistentDomain(forName: suite) }
        let studio = try TestMachine(RemoteHost(destination: "studio"), defaults: defaults)
        let local = TestMachine(defaults: defaults)
        let fleet = Fleet(feeds: [studio.feed], localFailure: "callboard was not found")
        fleet.start()
        defer { fleet.stop() }
        let remote = try #require(await studio.source.feed(0))
        remote.yield(Make.snapshot([Make.conversation(sharedID)]))
        try #require(await eventually { !fleet.isEmpty })
        #expect(fleet.state == .partialFailure("This Mac: callboard was not found"))
        fleet.show(.archive)
        fleet.update([local.feed, studio.feed])
        let opened = try #require(await local.source.feed(0))
        opened.yield(Make.snapshot([Make.conversation(sharedID, archived: true)]))
        try #require(await eventually { fleet.state == .live })
        #expect(fleet.sections(mode: .recent).flatMap(\.rows).map(\.id) == ["local|group:release"])
    }

    private func history(_ seqs: [Int64], more: Bool = false) -> HistoryPage {
        Make.page(Make.conversation(sharedID, seqs: seqs), seqs.map { Make.message($0, in: sharedID) }, more: more)
    }

    private func moved(to path: String, reader: FakeReader = FakeReader(pages: [:]), source: FakeSource)
        -> FeedConnection {
        FeedConnection(command: CallboardCommand(executable: URL(filePath: path)), reader: reader, source: source)
    }

    @Test func retryingAFailedLocalFeedFollowsTheMovedExecutableAndKeepsTheOpenChat() async throws {
        let defaults = try #require(UserDefaults(suiteName: suite))
        defer { defaults.removePersistentDomain(forName: suite) }
        let local = TestMachine(defaults: defaults, reader: FakeReader { [sharedID] request in
            Make.page(
                Make.conversation(sharedID, seqs: [1, 2]),
                [Make.message(request.before == nil ? 2 : 1, in: sharedID)],
                more: request.before == nil
            )
        })
        let studio = try TestMachine(RemoteHost(destination: "studio"), defaults: defaults)
        let fleet = Fleet(feeds: [local.feed, studio.feed])
        fleet.start()
        defer { fleet.stop() }
        let left = try #require(await local.source.feed(0))
        let right = try #require(await studio.source.feed(0))
        left.yield(Make.snapshot([Make.conversation(sharedID, seqs: [1, 2])]))
        right.yield(Make.snapshot([]))
        try #require(await eventually { fleet.state == .live })
        await fleet.select("local|\(sharedID)")
        await fleet.loadOlder()
        left.finish(throwing: CallboardError.executableNotFound(searched: ["/unused"]))
        try #require(await eventually { fleet.canRetry })

        let source = FakeSource()
        let connection = moved(to: "/moved", reader: FakeReader(pages: [sharedID: history([2, 3], more: true)]),
                               source: source)
        fleet.retryFailed { connection }
        let next = try #require(await source.feed(0))
        next.yield(Make.snapshot([Make.conversation(sharedID, seqs: [1, 2, 3])]))
        #expect(await eventually { fleet.selected?.thread.messages.map(\.seq) == [1, 2, 3] })
        #expect(fleet.state == .live)
        #expect(local.source.calls == 1)
        #expect(studio.source.calls == 1)
        fleet.update([TestMachine(path: "/moved", defaults: defaults).feed, studio.feed])
        #expect(fleet.selectedId == "local|\(sharedID)")
    }

    @Test(arguments: [nil, "/unused"])
    func retryingAFailedLocalFeedThatDidNotMoveStartsItsOwnWatchAgain(found: String?) async throws {
        let defaults = try #require(UserDefaults(suiteName: suite))
        defer { defaults.removePersistentDomain(forName: suite) }
        let local = TestMachine(defaults: defaults)
        let fleet = Fleet(feeds: [local.feed])
        fleet.start()
        defer { fleet.stop() }
        let left = try #require(await local.source.feed(0))
        left.finish(throwing: CallboardError.executableNotFound(searched: ["/unused"]))
        try #require(await eventually { fleet.canRetry })
        let source = FakeSource()
        fleet.retryFailed { found.map { moved(to: $0, source: source) } }
        #expect(await local.source.feed(1) != nil)
        #expect(source.calls == 0)
    }

    @Test func retryingARemoteFeedLeavesTheLocalOneAlone() async throws {
        let defaults = try #require(UserDefaults(suiteName: suite))
        defer { defaults.removePersistentDomain(forName: suite) }
        let local = TestMachine(defaults: defaults)
        let studio = try TestMachine(RemoteHost(destination: "studio"), defaults: defaults)
        let fleet = Fleet(feeds: [local.feed, studio.feed])
        fleet.start()
        defer { fleet.stop() }
        let left = try #require(await local.source.feed(0))
        let right = try #require(await studio.source.feed(0))
        left.yield(Make.snapshot([Make.conversation(sharedID)]))
        right.finish(throwing: CallboardError.unsupportedSchema(2))
        try #require(await eventually { fleet.canRetry && !fleet.isEmpty })
        var lookups = 0
        fleet.retryFailed {
            lookups += 1
            return nil
        }
        #expect(await studio.source.feed(1) != nil)
        #expect(lookups == 0)
        #expect(local.source.calls == 1)
    }

    @Test func retryingALocalChatReadsWithTheMovedExecutableWhileTheOldWatchRuns() async throws {
        let defaults = try #require(UserDefaults(suiteName: suite))
        defer { defaults.removePersistentDomain(forName: suite) }
        let calls = Mutex(0)
        let page = history([1, 2])
        let old = FakeReader { _ in
            let first = calls.withLock { count in
                count += 1
                return count == 1
            }
            guard first else { throw CallboardError.executableNotFound(searched: ["/unused"]) }
            return page
        }
        let local = TestMachine(defaults: defaults, reader: old)
        let fleet = Fleet(feeds: [local.feed])
        fleet.start()
        defer { fleet.stop() }
        let left = try #require(await local.source.feed(0))
        left.yield(Make.snapshot([Make.conversation(sharedID, seqs: [1, 2])]))
        try #require(await eventually { fleet.state == .live })
        await fleet.select("local|\(sharedID)")
        left.yield(Make.snapshot([Make.conversation(sharedID, seqs: [1, 2, 3])]))
        try #require(await eventually { fleet.selected?.thread.error != nil })

        let source = FakeSource()
        let connection = moved(to: "/moved", reader: FakeReader(pages: [sharedID: history([1, 2, 3])]), source: source)
        fleet.retryHistory { connection }
        #expect(await eventually { fleet.selected?.thread.messages.map(\.seq) == [1, 2, 3] })
        #expect(fleet.selected?.thread.error == nil)
        #expect(source.calls == 0)
        left.finish()
        #expect(await source.feed(0) != nil)
        #expect(local.source.calls == 1)
    }

    @Test func retryingARemoteChatDoesNotLookForTheLocalExecutable() async throws {
        let defaults = try #require(UserDefaults(suiteName: suite))
        defer { defaults.removePersistentDomain(forName: suite) }
        let studio = try TestMachine(RemoteHost(destination: "studio"), defaults: defaults)
        let local = TestMachine(defaults: defaults)
        let fleet = Fleet(feeds: [local.feed, studio.feed])
        fleet.start()
        defer { fleet.stop() }
        let right = try #require(await studio.source.feed(0))
        right.yield(Make.snapshot([Make.conversation(sharedID, seqs: [1])]))
        try #require(await eventually { !fleet.isEmpty })
        await fleet.select("host:studio|\(sharedID)")
        try #require(fleet.selected?.thread.error != nil)
        var lookups = 0
        fleet.retryHistory {
            lookups += 1
            return nil
        }
        #expect(await eventually { fleet.selected?.thread.refreshing == false })
        #expect(lookups == 0)
        #expect(fleet.selected?.attachments.remoteDestination == "studio")
    }

    @Test func changingOneHostRetainsAnUnchangedFeedAndItsHistory() async throws {
        let defaults = try #require(UserDefaults(suiteName: suite))
        defer { defaults.removePersistentDomain(forName: suite) }
        let summary = Make.conversation(sharedID, seqs: [1])
        let page = Make.page(summary, [Make.message(1, in: sharedID, body: "retained")])
        let local = TestMachine(defaults: defaults, reader: FakeReader(pages: [sharedID: page]))
        let studio = try TestMachine(RemoteHost(destination: "studio"), defaults: defaults)
        let fleet = Fleet(feeds: [local.feed, studio.feed])
        fleet.start()
        defer { fleet.stop() }
        let left = try #require(await local.source.feed(0))
        let right = try #require(await studio.source.feed(0))
        left.yield(Make.snapshot([summary]))
        right.yield(Make.snapshot([summary]))
        try #require(await eventually { fleet.state == .live })
        await fleet.select("local|\(sharedID)")
        let updated = try TestMachine(RemoteHost(destination: "studio", callboardPath: "~/bin/new"), defaults: defaults)
        let unchanged = TestMachine(defaults: defaults)
        let retired = Gate()
        right.onTermination = { if case .cancelled = $0 { retired.open() } }
        fleet.update([unchanged.feed, updated.feed])
        _ = try #require(await updated.source.feed(0))
        #expect(await retired.wait(releasing: Gate()))
        #expect(local.source.calls == 1)
        #expect(fleet.selected?.thread.messages.map(\.body) == ["retained"])
    }

    @Test func removingAMachineCancelsItsHistoryRequest() async throws {
        let defaults = try #require(UserDefaults(suiteName: suite))
        defer { defaults.removePersistentDomain(forName: suite) }
        let entered = Gate()
        let cancelled = Gate()
        let release = Gate()
        let reader = FakeReader { _ in
            entered.open()
            await release.wait()
            if Task.isCancelled { cancelled.open() }
            throw CancellationError()
        }
        let studio = try TestMachine(RemoteHost(destination: "studio"), defaults: defaults, reader: reader)
        let fleet = Fleet(feeds: [studio.feed])
        fleet.start()
        defer { fleet.stop() }
        let right = try #require(await studio.source.feed(0))
        right.yield(Make.snapshot([Make.conversation(sharedID)]))
        try #require(await eventually { fleet.state == .live })
        let selection = Task { await fleet.select("host:studio|\(sharedID)") }
        defer { selection.cancel() }
        try #require(await entered.wait(releasing: release))
        fleet.update([])
        #expect(await cancelled.wait(releasing: release))
        await selection.value
    }

    @Test func combinedNewCountsSaturateInsteadOfOverflowing() async throws {
        let defaults = try #require(UserDefaults(suiteName: suite))
        defer { defaults.removePersistentDomain(forName: suite) }
        let local = TestMachine(defaults: defaults)
        let studio = try TestMachine(RemoteHost(destination: "studio"), defaults: defaults)
        let fleet = Fleet(feeds: [local.feed, studio.feed])
        fleet.start()
        defer { fleet.stop() }
        let left = try #require(await local.source.feed(0))
        let right = try #require(await studio.source.feed(0))
        let initial = Make.snapshot([Make.conversation(sharedID, seqs: [1])])
        left.yield(initial)
        right.yield(initial)
        try #require(await eventually { fleet.state == .live })
        let batch = Make.batch([], touching: [Make.conversation(sharedID, seqs: [1, 2], messages: .max)])
        left.yield(batch)
        right.yield(batch)
        #expect(await eventually { fleet.totalNew == .max })
    }
}

@MainActor
private struct TestMachine {
    let feed: MachineFeed
    let source = FakeSource()
    let command: CallboardCommand

    init(
        _ host: RemoteHost? = nil, path: String = "/unused", defaults: UserDefaults,
        reader: FakeReader = FakeReader(pages: [:])
    ) {
        command = host.map { CallboardCommand(ssh: $0) }
            ?? CallboardCommand(executable: URL(filePath: path))
        let store = ChatStore(
            reader: reader, source: source,
            tracker: LocalViewTracker(defaults: defaults, command: command),
            backoff: { _ in .zero }
        )
        feed = MachineFeed(store: store, command: command)
    }
}
