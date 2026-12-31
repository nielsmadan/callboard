import CallboardKit
import Foundation
import Observation
import Synchronization
import Testing

private enum HarnessError: Error {
    case noFeed(Int)
}

@MainActor
private final class Harness {
    let source = FakeSource()
    let reader: FakeReader
    let store: ChatStore
    private let suiteName = "callboard-chatstore-\(UUID().uuidString)"
    private var task: Task<Void, Never>?

    let tracker: RecordingTracker

    init(reader: FakeReader = FakeReader(pages: [:]), threadLimit: Int = 1000) {
        self.reader = reader
        let defaults = UserDefaults(suiteName: suiteName) ?? .standard
        tracker = RecordingTracker(LocalViewTracker(defaults: defaults))
        store = ChatStore(
            reader: reader,
            source: source,
            tracker: tracker,
            backoff: { _ in .zero },
            threadLimit: threadLimit
        )
    }

    func start() async throws -> FakeSource.Feed {
        task = Task { [store] in await store.run() }
        return try await feed(0)
    }

    func feed(_ index: Int) async throws -> FakeSource.Feed {
        guard let feed = await source.feed(index) else {
            await stop()
            throw HarnessError.noFeed(index)
        }
        return feed
    }

    func finished() async {
        await task?.value
    }

    func stop() async {
        task?.cancel()
        await task?.value
        UserDefaults.standard.removePersistentDomain(forName: suiteName)
    }

    func send(_ event: WatchEvent, on feed: FakeSource.Feed, until condition: () -> Bool) async -> Bool {
        feed.yield(event)
        return await eventually(condition)
    }
}

@Suite("ChatStore", .timeLimit(.minutes(1)))
@MainActor
struct ChatStoreTests {
    private let ops = "group:ops"
    private let dm = "dm:enki:nanna"

    private var opening: WatchEvent {
        Make.snapshot([Make.conversation(ops, name: "ops", seqs: [1, 2]), Make.conversation(dm, seqs: [3])])
    }

    private func opsPage(_ seqs: [Int64], more: Bool = false) -> HistoryPage {
        Make.page(Make.conversation(ops, seqs: seqs), seqs.map { Make.message($0, in: ops) }, more: more)
    }

    private func opsBatch(_ added: [Int64], total: [Int64]) -> WatchEvent {
        Make.batch(added.map { Make.message($0, in: ops) }, touching: [Make.conversation(ops, seqs: total)])
    }

    private func submitted(_ seq: Int64, state: String, revision: Int64) -> JSONObject {
        var message = Make.message(seq, in: ops)
        message["submission"] = ["state": state, "error": NSNull()]
        message["status_revision"] = revision
        return message
    }

    @Test func firstLaunchCountsNothingAsNew() async throws {
        let harness = Harness()
        let feed = try await harness.start()
        #expect(await harness.send(opening, on: feed) { harness.store.state == .live })
        #expect(harness.store.conversations.map(\.id) == [ops, dm])
        #expect(harness.store.store == Make.store)
        #expect(harness.store.totalNew == 0)
        await harness.stop()
    }

    @Test func batchRaisesCountToTheServerValue() async throws {
        let harness = Harness()
        let feed = try await harness.start()
        feed.yield(opening)
        #expect(await harness.send(opsBatch([4, 5], total: [1, 2, 4, 5]), on: feed) {
            harness.store.newCount(for: ops) == 2
        })
        #expect(harness.store.totalNew == 2)
        #expect(harness.store.conversations.first?.last?.seq == 5)
        await harness.stop()
    }

    @Test func replayedBatchKeepsTheServerCount() async throws {
        let harness = Harness()
        let feed = try await harness.start()
        feed.yield(opening)
        feed.yield(opsBatch([4], total: [1, 2, 4]))
        feed.yield(opsBatch([4], total: [1, 2, 4]))
        let sentinel = Make.batch([Make.message(5, in: dm)], touching: [Make.conversation(dm, seqs: [3, 5])])
        #expect(await harness.send(sentinel, on: feed) { harness.store.newCount(for: dm) == 1 })
        #expect(harness.store.newCount(for: ops) == 1)
        #expect(harness.store.totalNew == 2)
        await harness.stop()
    }

    @Test func viewingTheSelectionKeepsItSeenWhileTheThreadAppends() async throws {
        let harness = Harness(reader: FakeReader(pages: [ops: opsPage([1, 2])]))
        let feed = try await harness.start()
        #expect(await harness.send(opening, on: feed) { harness.store.state == .live })
        harness.store.isViewing = true
        await harness.store.select(ops)
        #expect(await harness.send(opsBatch([3], total: [1, 2, 3]), on: feed) {
            harness.store.thread.messages.map(\.seq) == [1, 2, 3]
        })
        #expect(harness.store.conversations.first?.messages == 3)
        #expect(harness.store.newCount(for: ops) == 0)
        await harness.stop()
    }

    @Test func aHomeAcknowledgementUpdatesTheOpenMessageAndKeepsItsViewMark() async throws {
        let summary = Make.conversation(ops, seqs: [1])
        let pending = submitted(1, state: "queued", revision: 1)
        let reader = FakeReader(pages: [ops: Make.page(summary, [pending])])
        let harness = Harness(reader: reader)
        let feed = try await harness.start()
        #expect(await harness.send(Make.snapshot([summary], statusCursor: 1), on: feed) {
            harness.store.state == .live
        })
        harness.store.isViewing = true
        await harness.store.select(ops)
        #expect(harness.store.thread.messages.first?.submission?.label == "Queued")
        let viewed = harness.tracker.marked
        let ack = Make.status([submitted(1, state: "received", revision: 2)], cursor: 2)
        #expect(await harness.send(ack, on: feed) {
            harness.store.thread.messages.first?.submission?.label == "Received"
        })
        #expect(harness.store.thread.messages.map(\.seq) == [1])
        #expect(harness.store.conversations.first?.messages == 1)
        #expect(harness.store.totalNew == 0)
        #expect(harness.tracker.marked == viewed)
        #expect(await reader.requests == [HistoryRequest(conversationId: ops, before: nil, limit: 50)])
        await harness.stop()
    }

    @Test func onlyTheChangedDestinationHasANewDeliveryState() async throws {
        let summary = Make.conversation(ops, seqs: [1])
        let workshop: JSONObject = ["recipient": "workshop/maya", "delivery": ["state": "queued"]]
        var pending = submitted(1, state: "received", revision: 1)
        pending["deliveries"] = [["recipient": "studio/alex", "delivery": ["state": "queued"]], workshop]
        let harness = Harness(reader: FakeReader(pages: [ops: Make.page(summary, [pending])]))
        let feed = try await harness.start()
        #expect(await harness.send(Make.snapshot([summary], statusCursor: 1), on: feed) {
            harness.store.state == .live
        })
        await harness.store.select(ops)
        #expect(harness.store.thread.messages.first?.deliveries?.map(\.delivery.label) == ["Queued", "Queued"])
        var changed = submitted(1, state: "received", revision: 2)
        changed["deliveries"] = [["recipient": "studio/alex", "delivery": ["state": "received"]], workshop]
        changed["deliveries_truncated"] = true
        #expect(await harness.send(Make.status([changed], cursor: 2), on: feed) {
            harness.store.thread.messages.first?.deliveries?.map(\.delivery.label) == ["Received", "Queued"]
        })
        #expect(harness.store.thread.messages.first?.deliveries?.map(\.recipient) == ["studio/alex", "workshop/maya"])
        #expect(harness.store.thread.messages.first?.deliveriesTruncated == true)
        await harness.stop()
    }

    @Test func anOlderPageUsesAStatusThatArrivedWhileItWasLoading() async throws {
        let arrived = Gate()
        let release = Gate()
        let summary = Make.conversation(ops, seqs: [1, 2])
        let latest = Make.page(summary, [submitted(2, state: "queued", revision: 2)], more: true)
        let older = Make.page(summary, [submitted(1, state: "queued", revision: 1)])
        let harness = Harness(reader: FakeReader { request in
            guard request.before != nil else { return latest }
            arrived.open()
            await release.wait()
            return older
        })
        let feed = try await harness.start()
        #expect(await harness.send(Make.snapshot([summary], statusCursor: 2), on: feed) {
            harness.store.state == .live
        })
        await harness.store.select(ops)
        let paging = Task { await harness.store.loadOlder() }
        try #require(await arrived.wait(releasing: release))
        let ack = Make.status([
            submitted(1, state: "received", revision: 3),
            submitted(2, state: "received", revision: 4)
        ], cursor: 4)
        #expect(await harness.send(ack, on: feed) {
            harness.store.thread.messages.first?.submission?.label == "Received"
        })
        release.open()
        await paging.value
        #expect(harness.store.thread.messages.map(\.seq) == [1, 2])
        #expect(harness.store.thread.messages.map { $0.submission?.label } == ["Received", "Received"])
        await harness.stop()
    }

    @Test func aMembershipSnapshotKeepsTheReconnectRefreshOfOlderMessages() async throws {
        let statusRequests = Mutex(0)
        let arrived = Gate()
        let release = Gate()
        let summary = Make.conversation(ops, seqs: [1, 2])
        let latest = Make.page(summary, [Make.message(2, in: ops)], more: true)
        let pending = Make.page(summary, [submitted(1, state: "queued", revision: 1)])
        let accepted = Make.statusUpdates([submitted(1, state: "received", revision: 2)])
        let reader = FakeReader(statuses: { _ in
            let call = statusRequests.withLock {
                $0 += 1
                return $0
            }
            if call == 1 {
                arrived.open()
                await release.wait()
            }
            return accepted
        }) { request in
            request.before == nil ? latest : pending
        }
        let harness = Harness(reader: reader)
        let feed = try await harness.start()
        #expect(await harness.send(Make.snapshot([summary], statusCursor: 1), on: feed) {
            harness.store.state == .live
        })
        harness.store.isViewing = true
        await harness.store.select(ops)
        await harness.store.loadOlder()
        #expect(harness.store.thread.messages.first?.submission?.label == "Queued")
        let viewed = harness.tracker.marked
        feed.finish()
        let next = try await harness.feed(1)
        next.yield(Make.snapshot([summary], statusCursor: 2))
        try #require(await arrived.wait(releasing: release))
        let membership = Make.conversation(ops, members: ["enki", "nanna", "utu"], seqs: [1, 2])
        #expect(await harness.send(Make.snapshot([membership], statusCursor: 2), on: next) {
            harness.store.conversations.first?.members.contains("utu") == true
        })
        release.open()
        #expect(await eventually {
            harness.store.thread.messages.first?.submission?.label == "Received"
        })
        #expect(harness.store.thread.messages.map(\.seq) == [1, 2])
        #expect(harness.store.thread.more == false)
        #expect(harness.store.totalNew == 0)
        #expect(harness.tracker.marked == viewed)
        #expect(await reader.requests.map(\.before) == [nil, 2, nil, nil])
        #expect(await reader.requests.map(\.limit) == [50, 50, 50, 50])
        #expect(await reader.statusRequests.map(\.conversationId) == [ops, ops])
        #expect(await reader.statusRequests.map(\.ids) == [["cb_1"], ["cb_1"]])
        await harness.stop()
    }

    @Test func replacementAtTheSamePathResetsStatusEvenWithAnEqualCursor() async throws {
        let replaced = Mutex(false)
        let summary = Make.conversation(ops, seqs: [1, 2])
        let old = Make.page(summary, [Make.message(1, in: ops), submitted(2, state: "received", revision: 4)])
        let new = Make.page(summary, [Make.message(1, in: ops), submitted(2, state: "queued", revision: 2)])
        let harness = Harness(reader: FakeReader { _ in replaced.withLock { $0 } ? new : old })
        let feed = try await harness.start()
        #expect(await harness.send(Make.snapshot([summary], statusCursor: 4, storeIdentity: "1:2"), on: feed) {
            harness.store.state == .live
        })
        harness.store.isViewing = true
        await harness.store.select(ops)
        #expect(harness.store.thread.messages.last?.submission?.label == "Received")
        let viewed = harness.tracker.marked
        replaced.withLock { $0 = true }
        #expect(await harness.send(Make.snapshot([summary], statusCursor: 4, storeIdentity: "1:3"), on: feed) {
            harness.store.thread.messages.last?.submission?.label == "Queued"
        })
        #expect(harness.store.thread.messages.map(\.seq) == [1, 2])
        #expect(harness.store.totalNew == 0)
        #expect(harness.tracker.marked == viewed)
        await harness.stop()
    }

    @Test func anOlderPageKeepsItsContentAcrossUnrelatedSnapshotsAndRefreshesItsStatusByID() async throws {
        let arrived = Gate()
        let release = Gate()
        let requests = Mutex(0)
        let summary = Make.conversation(ops, seqs: [1, 2])
        let latest = Make.page(summary, [Make.message(2, in: ops)], more: true)
        let pending = Make.page(summary, [submitted(1, state: "queued", revision: 1)])
        let accepted = Make.statusUpdates([submitted(1, state: "received", revision: 3)])
        let reader = FakeReader(statuses: { _ in accepted }) { request in
            guard request.before != nil else { return latest }
            let call = requests.withLock {
                $0 += 1
                return $0
            }
            if call == 1 {
                arrived.open()
                await release.wait()
            }
            return pending
        }
        let harness = Harness(reader: reader)
        let feed = try await harness.start()
        #expect(await harness.send(Make.snapshot([summary], statusCursor: 1), on: feed) {
            harness.store.state == .live
        })
        await harness.store.select(ops)
        let paging = Task { await harness.store.loadOlder() }
        try #require(await arrived.wait(releasing: release))
        feed.finish()
        let next = try await harness.feed(1)
        #expect(await harness.send(
            Make.snapshot([summary, Make.conversation(dm, seqs: [4])], statusCursor: 2),
            on: next
        ) {
            harness.store.conversations.first { $0.id == dm }?.messages == 1
        })
        #expect(await harness.send(
            Make.snapshot([summary, Make.conversation(dm, seqs: [4, 5])], statusCursor: 3), on: next
        ) {
            harness.store.conversations.first { $0.id == dm }?.messages == 2
        })
        release.open()
        await paging.value
        #expect(harness.store.thread.messages.map(\.seq) == [1, 2])
        #expect(harness.store.thread.messages.first?.submission?.label == "Received")
        #expect(requests.withLock { $0 } == 1)
        let statusRequests = await reader.statusRequests
        #expect(Set(statusRequests.map(\.conversationId)) == [ops])
        #expect(Set(statusRequests.flatMap(\.ids)) == ["cb_1"])
        await harness.stop()
    }

    @Test func notViewingRaisesTheCountUntilViewingResumes() async throws {
        let harness = Harness(reader: FakeReader(pages: [ops: opsPage([1, 2])]))
        let feed = try await harness.start()
        #expect(await harness.send(opening, on: feed) { harness.store.state == .live })
        await harness.store.select(ops)
        #expect(await harness.send(opsBatch([3], total: [1, 2, 3]), on: feed) {
            harness.store.thread.messages.map(\.seq) == [1, 2, 3]
        })
        #expect(harness.store.newCount(for: ops) == 1)
        harness.store.isViewing = true
        #expect(harness.store.newCount(for: ops) == 0)
        #expect(harness.store.totalNew == 0)
        await harness.stop()
    }

    @Test func recreatedConversationCountsAllItsMessages() async throws {
        let harness = Harness()
        let feed = try await harness.start()
        feed.yield(opening)
        let recreated = Make.snapshot([Make.conversation(ops, seqs: [7, 8, 9]), Make.conversation(dm, seqs: [3])])
        #expect(await harness.send(recreated, on: feed) { harness.store.newCount(for: ops) == 3 })
        await harness.stop()
    }

    @Test func eachStoreKeepsItsOwnMarksAndBaseline() async throws {
        let other = "/stores/demo/callboard.sqlite"
        let harness = Harness()
        let feed = try await harness.start()
        feed.yield(opening)
        #expect(await harness.send(opsBatch([4], total: [1, 2, 4]), on: feed) {
            harness.store.newCount(for: ops) == 1
        })
        let demo = Make.snapshot([Make.conversation(ops, seqs: [1, 2, 3, 4, 5])], store: other)
        #expect(await harness.send(demo, on: feed) { harness.store.store == other })
        #expect(harness.store.totalNew == 0)
        let back = Make.snapshot([Make.conversation(ops, seqs: [1, 2, 4]), Make.conversation(dm, seqs: [3])])
        #expect(await harness.send(back, on: feed) { harness.store.store == Make.store })
        #expect(harness.store.newCount(for: ops) == 1)
        await harness.stop()
    }

    @Test func selectionDisappearingFromASnapshotClearsIt() async throws {
        let harness = Harness(reader: FakeReader(pages: [ops: opsPage([1, 2])]))
        let feed = try await harness.start()
        #expect(await harness.send(opening, on: feed) { harness.store.state == .live })
        await harness.store.select(ops)
        #expect(harness.store.selectedId == ops)
        #expect(await harness.send(Make.snapshot([Make.conversation(dm, seqs: [3])]), on: feed) {
            harness.store.selectedId == nil
        })
        #expect(harness.store.thread.messages.isEmpty)
        await harness.stop()
    }

    @Test func theSelectionFollowsARename() async throws {
        let standup = "group:standup"
        let renamed = Make.conversation(standup, name: "standup", seqs: [1, 2, 4], aliases: [ops])
        let harness = Harness(reader: FakeReader(pages: [
            ops: opsPage([1, 2]),
            standup: Make.page(renamed, [1, 2, 4].map { Make.message($0, in: standup) })
        ]))
        let feed = try await harness.start()
        #expect(await harness.send(opening, on: feed) { harness.store.state == .live })
        harness.store.isViewing = true
        await harness.store.select(ops)
        #expect(await harness.send(Make.snapshot([renamed, Make.conversation(dm, seqs: [3])]), on: feed) {
            harness.store.thread.messages.map(\.seq) == [1, 2, 4]
        })
        #expect(harness.store.selectedId == standup)
        #expect(await harness.reader.requests.last == HistoryRequest(conversationId: standup, before: nil, limit: 50))
        #expect(harness.tracker.marked.last == standup)
        #expect(harness.store.newCount(for: standup) == 0)
        await harness.stop()
    }

    @Test func aDeletedSelectionClearsWhileOtherGroupsCarryFormerIds() async throws {
        let harness = Harness(reader: FakeReader(pages: [ops: opsPage([1, 2])]))
        let feed = try await harness.start()
        #expect(await harness.send(opening, on: feed) { harness.store.state == .live })
        await harness.store.select(ops)
        let other = Make.conversation("group:other", name: "other", seqs: [5], aliases: ["group:old"])
        #expect(await harness.send(Make.snapshot([other, Make.conversation(dm, seqs: [3])]), on: feed) {
            harness.store.selectedId == nil
        })
        #expect(harness.store.thread.messages.isEmpty)
        await harness.stop()
    }

    @Test func snapshotReloadsTheSelectedThread() async throws {
        let calls = Mutex(0)
        let harness = Harness(reader: FakeReader { [ops] _ in
            let seqs: [Int64] = calls.withLock { count in
                count += 1
                return count == 1 ? [1, 2] : [1, 2, 3]
            }
            return Make.page(Make.conversation(ops, seqs: seqs), seqs.map { Make.message($0, in: ops) })
        })
        let feed = try await harness.start()
        #expect(await harness.send(opening, on: feed) { harness.store.state == .live })
        await harness.store.select(ops)
        #expect(harness.store.thread.messages.map(\.seq) == [1, 2])
        #expect(await harness.send(opening, on: feed) { harness.store.thread.messages.map(\.seq) == [1, 2, 3] })
        await harness.stop()
    }

    @Test func streamErrorReconnectsAndTheNextSnapshotGoesLive() async throws {
        let harness = Harness()
        let feed = try await harness.start()
        #expect(await harness.send(opening, on: feed) { harness.store.state == .live })
        feed.finish(throwing: CallboardError.streamEnded(exitCode: 1, standardError: "store vanished"))
        let next = try await harness.feed(1)
        if case let .reconnecting(reason) = harness.store.state {
            #expect(reason.contains("store vanished"))
        } else {
            Issue.record("expected reconnecting, got \(harness.store.state)")
        }
        #expect(await harness.send(opening, on: next) { harness.store.state == .live })
        await harness.stop()
    }

    @Test func terminalErrorFailsWithoutRetrying() async throws {
        let harness = Harness()
        let feed = try await harness.start()
        feed.finish(throwing: CallboardError.executableNotFound(searched: ["/opt/callboard"]))
        await harness.finished()
        if case let .failed(reason) = harness.store.state {
            #expect(reason.contains("/opt/callboard"))
        } else {
            Issue.record("expected failed, got \(harness.store.state)")
        }
        #expect(harness.source.calls == 1)
        await harness.stop()
    }

    @Test func staleSelectResponseIsIgnored() async throws {
        let arrived = Gate()
        let release = Gate()
        let first = opsPage([1, 2])
        let second = Make.page(Make.conversation(dm, seqs: [3]), [Make.message(3, in: dm)])
        let harness = Harness(reader: FakeReader { [ops] request in
            guard request.conversationId == ops else { return second }
            arrived.open()
            await release.wait()
            return first
        })
        let pending = Task { await harness.store.select(ops) }
        try #require(await arrived.wait(releasing: release))
        await harness.store.select(dm)
        release.open()
        await pending.value
        #expect(harness.store.selectedId == dm)
        #expect(harness.store.thread.messages.map(\.id) == ["cb_3"])
        await harness.stop()
    }

    @Test func historyMergesWithMessagesAppendedDuringTheLoad() async throws {
        let arrived = Gate()
        let release = Gate()
        let page = opsPage([1, 2, 3])
        let harness = Harness(reader: FakeReader { _ in
            arrived.open()
            await release.wait()
            return page
        })
        let feed = try await harness.start()
        #expect(await harness.send(opening, on: feed) { harness.store.state == .live })
        let pending = Task { await harness.store.select(ops) }
        try #require(await arrived.wait(releasing: release))
        #expect(await harness.send(opsBatch([3], total: [1, 2, 3]), on: feed) {
            harness.store.thread.messages.map(\.seq) == [3]
        })
        release.open()
        await pending.value
        #expect(harness.store.thread.messages.map(\.seq) == [1, 2, 3])
        #expect(harness.store.thread.loading == false)
        await harness.stop()
    }

    @Test func reconnectSupersedesThePendingInitialPage() async throws {
        let arrived = Gate()
        let release = Gate()
        let initialRequested = Mutex(false)
        let initial = opsPage(Array(1 ... 50))
        let latest = opsPage(Array(62 ... 111), more: true)
        let older = opsPage(Array(12 ... 61), more: true)
        let oldest = opsPage(Array(1 ... 11))
        let harness = Harness(reader: FakeReader { request in
            if let before = request.before { return before == 62 ? older : oldest }
            let first = initialRequested.withLock { requested in
                defer { requested = true }
                return !requested
            }
            if !first { return latest }
            arrived.open()
            await release.wait()
            return initial
        })
        let opening = Make.snapshot([Make.conversation(ops, seqs: Array(1 ... 50))], statusCursor: 50)
        let reconnected = Make.snapshot([Make.conversation(ops, seqs: Array(1 ... 111))], statusCursor: 111)
        let feed = try await harness.start()
        #expect(await harness.send(opening, on: feed) { harness.store.state == .live })
        let pending = Task { await harness.store.select(ops) }
        defer { release.open() }
        try #require(await arrived.wait(releasing: release))
        feed.finish()
        let next = try await harness.feed(1)
        #expect(await harness.send(reconnected, on: next) {
            harness.store.thread.messages.first?.seq == 62
        })
        #expect(harness.store.thread.loading == false)
        release.open()
        await pending.value
        #expect(harness.store.thread.messages.map(\.seq) == Array(62 ... 111))
        #expect(harness.store.thread.more)
        await harness.store.loadOlder()
        #expect(harness.store.thread.messages.map(\.seq) == Array(12 ... 111))
        #expect(harness.store.thread.more)
        await harness.store.loadOlder()
        #expect(harness.store.thread.messages.map(\.seq) == Array(1 ... 111))
        #expect(harness.store.thread.more == false)
        #expect(await harness.reader.requests.map(\.before) == [nil, nil, 62, 12])
        await harness.stop()
    }

    @Test func loadOlderPrependsUntilNothingMoreRemains() async throws {
        let harness = Harness(reader: FakeReader { [ops] request in
            request.before == nil
                ? Make.page(
                    Make.conversation(ops, seqs: [1, 2, 3, 4]),
                    [3, 4].map { Make.message($0, in: ops) },
                    more: true
                )
                : Make.page(Make.conversation(ops, seqs: [1, 2, 3, 4]), [1, 2].map { Make.message($0, in: ops) })
        })
        await harness.store.select(ops)
        #expect(harness.store.thread.more)
        await harness.store.loadOlder()
        #expect(harness.store.thread.messages.map(\.seq) == [1, 2, 3, 4])
        #expect(harness.store.thread.more == false)
        await harness.store.loadOlder()
        #expect(await harness.reader.requests.map(\.before) == [nil, 3])
        await harness.stop()
    }

    @Test func liveThreadTrimsTheOldestAtTheLimit() async throws {
        let harness = Harness(reader: FakeReader(pages: [ops: opsPage([1, 2])]), threadLimit: 3)
        let feed = try await harness.start()
        #expect(await harness.send(opening, on: feed) { harness.store.state == .live })
        await harness.store.select(ops)
        #expect(await harness.send(opsBatch([3, 4], total: [1, 2, 3, 4]), on: feed) {
            harness.store.thread.messages.map(\.seq) == [2, 3, 4]
        })
        #expect(harness.store.thread.more)
        await harness.stop()
    }

    @Test func historyFailureIsReportedOnTheThread() async throws {
        let harness = Harness()
        await harness.store.select(ops)
        #expect(harness.store.thread.error?.contains(ops) == true)
        #expect(harness.store.thread.loading == false)
        await harness.store.select(nil)
        #expect(harness.store.selectedId == nil)
        await harness.stop()
    }

    @Test func sectionsArrangeTheStoreConversations() async throws {
        let harness = Harness()
        let feed = try await harness.start()
        let event = Make.snapshot([
            Make.conversation(ops, name: "ops", seqs: [1, 2]),
            Make.conversation(dm, seqs: [3]),
            Make.conversation("mail:1", seqs: [4])
        ])
        #expect(await harness.send(event, on: feed) { harness.store.state == .live })
        #expect(harness.store.allChats.map(\.id) == [ops, dm])
        #expect(harness.store.sections(mode: .recent).flatMap(\.rows).map(\.id) == [dm, ops])
        await harness.stop()
    }

    @Test func emptyConversationsStillBaselineSoLaterMessagesCount() async throws {
        let harness = Harness()
        let feed = try await harness.start()
        let empty = Make.snapshot([Make.conversation(ops, name: "ops")])
        #expect(await harness.send(empty, on: feed) { harness.store.state == .live })
        #expect(await harness.send(opsBatch([1, 2], total: [1, 2]), on: feed) { harness.store.newCount(for: ops) == 2 })
        #expect(harness.store.totalNew == 2)
        await harness.stop()
    }

    @Test(arguments: [
        ([Make.snapshot([Make.conversation("mail:1", seqs: [1])])], 1),
        ([Make.snapshot([], otherConversations: true)], 1),
        ([Make.snapshot([], otherConversations: false), Make.snapshot([], otherConversations: true)], 1),
        ([Make.snapshot([], otherConversations: false)], 0)
    ])
    func theFirstChatIsNewOnlyWhenTheStoreHeldMailBefore(_ earlier: [WatchEvent], new: Int) async throws {
        let harness = Harness()
        let feed = try await harness.start()
        earlier.forEach { feed.yield($0) }
        let chat = Make.snapshot([Make.conversation(dm, seqs: [2])])
        #expect(await harness.send(chat, on: feed) { harness.store.allChats.map(\.id) == [dm] })
        #expect(harness.store.totalNew == new)
        await harness.stop()
    }

    @Test func reconnectPageThatSkipsTheThreadReplacesIt() async throws {
        let calls = Mutex(0)
        let harness = Harness(reader: FakeReader { [ops] _ in
            let first = calls.withLock { count in
                count += 1
                return count == 1
            }
            return first
                ? Make.page(Make.conversation(ops, seqs: [1, 2, 3]), [1, 2, 3].map { Make.message($0, in: ops) })
                : Make.page(
                    Make.conversation(ops, seqs: Array(1 ... 61)),
                    [60, 61].map { Make.message($0, in: ops) },
                    more: true
                )
        })
        let feed = try await harness.start()
        #expect(await harness.send(opening, on: feed) { harness.store.state == .live })
        await harness.store.select(ops)
        #expect(harness.store.thread.messages.map(\.seq) == [1, 2, 3])
        #expect(await harness.send(opening, on: feed) { harness.store.thread.messages.map(\.seq) == [60, 61] })
        #expect(harness.store.thread.more)
        await harness.stop()
    }

    private struct LatestPage: Sendable {
        let page: HistoryPage?
        let arrived = Gate()
        let release = Gate()

        init(_ page: HistoryPage?, held: Bool = false) {
            self.page = page
            if !held { release.open() }
        }
    }

    private func reader(_ latest: [LatestPage], all: [Int64], older: LatestPage? = nil) -> FakeReader {
        let calls = Mutex(0)
        return FakeReader { request in
            let id = request.conversationId
            if let before = request.before {
                older?.arrived.open()
                await older?.release.wait()
                let earlier = all.filter { $0 < before }
                return Make.page(
                    Make.conversation(id, seqs: all),
                    earlier.suffix(50).map { Make.message($0, in: id) },
                    more: earlier.count > 50
                )
            }
            let call = calls.withLock { count in
                defer { count += 1 }
                return count
            }
            let step = latest[min(call, latest.count - 1)]
            step.arrived.open()
            await step.release.wait()
            guard let page = step.page else {
                throw CallboardError.commandFailed(
                    command: "admin history", exitCode: 1, code: "busy", message: "synthetic failure"
                )
            }
            return page
        }
    }

    private func opsSnapshot(_ seqs: [Int64], store: String = Make.store) -> WatchEvent {
        Make.snapshot([Make.conversation(ops, seqs: seqs)], store: store)
    }

    private func opened(_ harness: Harness, _ seqs: [Int64]) async throws -> FakeSource.Feed {
        let feed = try await harness.start()
        #expect(await harness.send(opsSnapshot(seqs), on: feed) { harness.store.state == .live })
        await harness.store.select(ops)
        #expect(harness.store.thread.messages.map(\.seq) == seqs.suffix(50))
        return feed
    }

    @Test func aLiveMessageBeforeTheReloadPageDoesNotHideTheMissedOnes() async throws {
        let reload = LatestPage(opsPage(Array(62 ... 111), more: true), held: true)
        let harness = Harness(reader: reader([LatestPage(opsPage(Array(1 ... 50))), reload], all: Array(1 ... 112)))
        let feed = try await opened(harness, Array(1 ... 50))
        feed.finish()
        let next = try await harness.feed(1)
        next.yield(opsSnapshot(Array(1 ... 111)))
        try #require(await reload.arrived.wait(releasing: reload.release))
        #expect(await harness.send(opsBatch([112], total: Array(1 ... 112)), on: next) {
            harness.store.thread.messages.last?.seq == 112
        })
        reload.release.open()
        #expect(await eventually { harness.store.thread.messages.contains { $0.seq == 111 } })
        #expect(harness.store.thread.messages.map(\.seq) == Array(62 ... 112))
        #expect(harness.store.thread.more)
        await harness.store.loadOlder()
        #expect(harness.store.thread.messages.map(\.seq) == Array(12 ... 112))
        await harness.store.loadOlder()
        #expect(harness.store.thread.messages.map(\.seq) == Array(1 ... 112))
        #expect(harness.store.thread.more == false)
        #expect(await harness.reader.requests.map(\.before) == [nil, nil, 62, 12])
        await harness.stop()
    }

    @Test func liveBatchesThatOverlapASparseReloadPageAllSurviveTheGap() async throws {
        let all = (1 ... 115).map { Int64($0 * 7) }
        let reload = LatestPage(opsPage(Array(all[63 ..< 113]), more: true), held: true)
        let harness = Harness(reader: reader([LatestPage(opsPage(Array(all[..<50]))), reload], all: all))
        let feed = try await opened(harness, Array(all[..<50]))
        feed.yield(opsSnapshot(Array(all[..<111])))
        try #require(await reload.arrived.wait(releasing: reload.release))
        feed.yield(opsBatch(Array(all[111 ..< 113]), total: Array(all[..<113])))
        #expect(await harness.send(opsBatch(Array(all[113...]), total: all), on: feed) {
            harness.store.thread.messages.last?.seq == all.last
        })
        reload.release.open()
        #expect(await eventually { harness.store.thread.messages.contains { $0.seq == all[110] } })
        #expect(harness.store.thread.messages.map(\.seq) == Array(all[63...]))
        #expect(harness.store.thread.more)
        await harness.store.loadOlder()
        #expect(harness.store.thread.messages.map(\.seq) == Array(all[13...]))
        await harness.stop()
    }

    @Test func aSecondSnapshotDropsLiveMessagesThatItsPageSkips() async throws {
        let first = LatestPage(opsPage(Array(62 ... 111), more: true), held: true)
        let second = LatestPage(opsPage(Array(151 ... 200), more: true), held: true)
        let harness = Harness(reader: reader(
            [LatestPage(opsPage(Array(1 ... 50))), first, second], all: Array(1 ... 201)
        ))
        let feed = try await opened(harness, Array(1 ... 50))
        feed.yield(opsSnapshot(Array(1 ... 111)))
        try #require(await first.arrived.wait(releasing: first.release))
        feed.yield(opsBatch([112], total: Array(1 ... 112)))
        feed.yield(opsSnapshot(Array(1 ... 200)))
        try #require(await second.arrived.wait(releasing: second.release))
        #expect(await harness.send(opsBatch([201], total: Array(1 ... 201)), on: feed) {
            harness.store.thread.messages.last?.seq == 201
        })
        first.release.open()
        second.release.open()
        #expect(await eventually { harness.store.thread.messages.contains { $0.seq == 200 } })
        #expect(harness.store.thread.messages.map(\.seq) == Array(151 ... 201))
        await harness.store.loadOlder()
        #expect(harness.store.thread.messages.map(\.seq) == Array(101 ... 201))
        await harness.stop()
    }

    @Test func aSecondSnapshotKeepsTheGapFromBeforeTheFirst() async throws {
        let first = LatestPage(opsPage(Array(62 ... 111), more: true), held: true)
        let second = LatestPage(opsPage(Array(101 ... 150), more: true), held: true)
        let harness = Harness(reader: reader(
            [LatestPage(opsPage(Array(1 ... 50))), first, second], all: Array(1 ... 150)
        ))
        let feed = try await opened(harness, Array(1 ... 50))
        feed.yield(opsSnapshot(Array(1 ... 111)))
        try #require(await first.arrived.wait(releasing: first.release))
        feed.yield(opsBatch([112], total: Array(1 ... 112)))
        feed.yield(opsSnapshot(Array(1 ... 150)))
        try #require(await second.arrived.wait(releasing: second.release))
        first.release.open()
        try #require(await merge(harness, releasing: second))
        #expect(harness.store.thread.messages.map(\.seq) == Array(101 ... 150))
        #expect(harness.store.thread.more)
        await harness.stop()
    }

    @Test func aGapAfterTheFirstLiveMessagesOfAnEmptyThreadIsDetected() async throws {
        let second = LatestPage(opsPage(Array(151 ... 200), more: true), held: true)
        let harness = Harness(reader: reader(
            [LatestPage(opsPage([1, 2])), LatestPage(nil), second], all: Array(1 ... 201)
        ))
        let other = "/stores/demo/callboard.sqlite"
        let feed = try await opened(harness, [1, 2])
        #expect(await harness.send(opsSnapshot(Array(1 ... 111), store: other), on: feed) {
            harness.store.thread.error != nil
        })
        feed.yield(opsBatch([112], total: Array(1 ... 112)))
        feed.yield(opsSnapshot(Array(1 ... 200), store: other))
        try #require(await second.arrived.wait(releasing: second.release))
        #expect(await harness.send(opsBatch([201], total: Array(1 ... 201)), on: feed) {
            harness.store.thread.messages.map(\.seq) == [112, 201]
        })
        try #require(await merge(harness, releasing: second))
        #expect(harness.store.thread.messages.map(\.seq) == Array(151 ... 201))
        #expect(harness.store.thread.more)
        await harness.stop()
    }

    @Test func aFailedReloadKeepsTheGapForTheNextSnapshot() async throws {
        let retry = LatestPage(opsPage(Array(63 ... 112), more: true))
        let harness = Harness(reader: reader(
            [LatestPage(opsPage(Array(1 ... 50))), LatestPage(nil), retry], all: Array(1 ... 112)
        ))
        let feed = try await opened(harness, Array(1 ... 50))
        #expect(await harness.send(opsSnapshot(Array(1 ... 111)), on: feed) { harness.store.thread.error != nil })
        #expect(await harness.send(opsBatch([112], total: Array(1 ... 112)), on: feed) {
            harness.store.thread.messages.last?.seq == 112
        })
        #expect(await harness.send(opsSnapshot(Array(1 ... 112)), on: feed) { harness.store.thread.error == nil })
        #expect(harness.store.thread.messages.map(\.seq) == Array(63 ... 112))
        #expect(harness.store.thread.more)
        await harness.stop()
    }

    private func failedReload(_ harness: Harness, opened seqs: [Int64], snapshot: [Int64]) async throws
        -> FakeSource.Feed {
        let feed = try await opened(harness, seqs)
        try #require(await harness.send(opsSnapshot(snapshot), on: feed) { harness.store.thread.error != nil })
        #expect(harness.store.thread.messages.map(\.seq) == seqs.suffix(50))
        return feed
    }

    @Test func aRetryAfterAFailedReloadKeepsThePagesLoadedOlder() async throws {
        let retry = LatestPage(opsPage(Array(111 ... 160), more: true), held: true)
        let harness = Harness(reader: reader(
            [LatestPage(opsPage(Array(101 ... 150), more: true)), LatestPage(nil), retry], all: Array(1 ... 160)
        ))
        _ = try await failedReload(harness, opened: Array(1 ... 150), snapshot: Array(1 ... 160))
        await harness.store.loadOlder()
        #expect(harness.store.thread.error != nil)
        harness.store.retryHistory()
        try #require(await retry.arrived.wait(releasing: retry.release))
        #expect(harness.store.thread.refreshing)
        #expect(harness.store.thread.messages.map(\.seq) == Array(51 ... 150))
        retry.release.open()
        #expect(await eventually { harness.store.thread.error == nil && !harness.store.thread.refreshing })
        #expect(harness.store.thread.messages.map(\.seq) == Array(51 ... 160))
        #expect(harness.store.thread.more)
        await harness.stop()
    }

    @Test func aRetryBehindALiveMessageDoesNotHideTheMissedOnes() async throws {
        let harness = Harness(reader: reader([
            LatestPage(opsPage(Array(1 ... 50))), LatestPage(nil), LatestPage(opsPage(Array(63 ... 112), more: true))
        ], all: Array(1 ... 112)))
        let feed = try await failedReload(harness, opened: Array(1 ... 50), snapshot: Array(1 ... 111))
        #expect(await harness.send(opsBatch([112], total: Array(1 ... 112)), on: feed) {
            harness.store.thread.messages.last?.seq == 112
        })
        harness.store.retryHistory()
        #expect(await eventually { harness.store.thread.messages.map(\.seq) == Array(63 ... 112) })
        #expect(harness.store.thread.error == nil)
        await harness.store.loadOlder()
        await harness.store.loadOlder()
        #expect(harness.store.thread.messages.map(\.seq) == Array(1 ... 112))
        await harness.stop()
    }

    @Test func aRetryThatFailsKeepsTheMessagesAndCanBeRepeated() async throws {
        let second = LatestPage(nil, held: true)
        let harness = Harness(reader: reader([
            LatestPage(opsPage([1, 2])), LatestPage(nil), second, LatestPage(opsPage([1, 2, 3]))
        ], all: [1, 2, 3]))
        _ = try await failedReload(harness, opened: [1, 2], snapshot: [1, 2, 3])
        harness.store.retryHistory()
        try #require(await second.arrived.wait(releasing: second.release))
        harness.store.retryHistory()
        second.release.open()
        #expect(await eventually { !harness.store.thread.refreshing })
        #expect(harness.store.thread.error != nil)
        #expect(harness.store.thread.messages.map(\.seq) == [1, 2])
        #expect(await harness.reader.requests.count == 3)
        harness.store.retryHistory()
        #expect(await eventually { harness.store.thread.messages.map(\.seq) == [1, 2, 3] })
        #expect(harness.store.thread.error == nil)
        await harness.stop()
    }

    @Test func aRetriedFirstPageFillsTheThreadAndMarksItViewed() async throws {
        let harness = Harness(reader: reader([LatestPage(nil), LatestPage(opsPage([1, 2]))], all: [1, 2]))
        let feed = try await harness.start()
        #expect(await harness.send(opsSnapshot([1, 2]), on: feed) { harness.store.state == .live })
        await harness.store.select(ops)
        harness.store.isViewing = true
        let marks = harness.tracker.marked.count
        harness.store.retryHistory()
        #expect(await eventually { harness.store.thread.messages.map(\.seq) == [1, 2] })
        #expect(harness.store.thread.error == nil)
        #expect(harness.store.thread.more == false)
        #expect(harness.tracker.marked.count == marks + 1)
        await harness.stop()
    }

    @Test func aRetryPendingWhenAnotherChatOpensStaysOut() async throws {
        let retry = LatestPage(opsPage([1, 2, 4]), held: true)
        let other = LatestPage(Make.page(Make.conversation(dm, seqs: [3]), [Make.message(3, in: dm)]))
        let harness = Harness(reader: reader(
            [LatestPage(opsPage([1, 2])), LatestPage(nil), retry, other], all: [1, 2, 4]
        ))
        _ = try await failedReload(harness, opened: [1, 2], snapshot: [1, 2, 4])
        harness.store.retryHistory()
        try #require(await retry.arrived.wait(releasing: retry.release))
        await harness.store.select(dm)
        retry.release.open()
        for _ in 0 ..< 100 { await Task.yield() }
        #expect(harness.store.thread.messages.map(\.seq) == [3])
        #expect(harness.store.thread.error == nil)
        #expect(harness.store.thread.refreshing == false)
        await harness.stop()
    }

    @Test func aSnapshotDuringARetryReplacesIt() async throws {
        let retry = LatestPage(opsPage(Array(61 ... 110), more: true), held: true)
        let reload = LatestPage(opsPage(Array(101 ... 150), more: true), held: true)
        let harness = Harness(reader: reader(
            [LatestPage(opsPage(Array(1 ... 50))), LatestPage(nil), retry, reload], all: Array(1 ... 150)
        ))
        let feed = try await failedReload(harness, opened: Array(1 ... 50), snapshot: Array(1 ... 110))
        harness.store.retryHistory()
        try #require(await retry.arrived.wait(releasing: retry.release))
        feed.finish()
        let next = try await harness.feed(1)
        next.yield(opsSnapshot(Array(1 ... 150)))
        try #require(await reload.arrived.wait(releasing: reload.release))
        retry.release.open()
        for _ in 0 ..< 100 { await Task.yield() }
        #expect(harness.store.thread.messages.map(\.seq) == Array(1 ... 50))
        #expect(harness.store.thread.refreshing)
        reload.release.open()
        #expect(await eventually { !harness.store.thread.refreshing })
        #expect(harness.store.thread.messages.map(\.seq) == Array(101 ... 150))
        #expect(harness.store.thread.error == nil)
        await harness.stop()
    }

    @Test func aRetryCancelledWithTheWatchCanBeRepeated() async throws {
        let retry = LatestPage(opsPage([1, 2, 3]), held: true)
        let harness = Harness(reader: reader(
            [LatestPage(opsPage([1, 2])), LatestPage(nil), retry, LatestPage(opsPage([1, 2, 3]))], all: [1, 2, 3]
        ))
        let feed = try await failedReload(harness, opened: [1, 2], snapshot: [1, 2, 3])
        harness.store.retryHistory()
        try #require(await retry.arrived.wait(releasing: retry.release))
        feed.finish(throwing: CallboardError.unsupportedSchema(2))
        await harness.finished()
        #expect(harness.store.thread.refreshing == false)
        #expect(harness.store.thread.error != nil)
        retry.release.open()
        harness.store.retryHistory()
        #expect(await eventually { harness.store.thread.messages.map(\.seq) == [1, 2, 3] })
        await harness.stop()
    }

    @Test func aRetryRepeatsAFailedStatusRefreshOfTheOlderMessages() async throws {
        let failures = Mutex(1)
        let updated = Make.statusUpdates([submitted(1, state: "received", revision: 2)])
        let latest = opsPage([2, 3], more: true)
        let older = opsPage([1])
        let harness = Harness(reader: FakeReader(statuses: { _ in
            let fails = failures.withLock { count in
                defer { count = 0 }
                return count > 0
            }
            if fails { throw CallboardError.timedOut(command: "admin message-status") }
            return updated
        }, { request in request.before == nil ? latest : older }))
        let feed = try await opened(harness, [2, 3])
        await harness.store.loadOlder()
        let changed = Make.snapshot([Make.conversation(ops, seqs: [1, 2, 3])], statusCursor: 2)
        #expect(await harness.send(changed, on: feed) { harness.store.thread.error != nil })
        #expect(harness.store.thread.messages.map(\.seq) == [1, 2, 3])
        harness.store.retryHistory()
        #expect(await eventually { harness.store.thread.error == nil })
        #expect(harness.store.thread.messages.first?.submission?.label == "Received")
        #expect(await harness.reader.statusRequests.map(\.ids) == [["cb_1"], ["cb_1"]])
        await harness.stop()
    }

    @Test func aFirstPageThatReachesTheSnapshotClearsTheErrorOfItsFailedReload() async throws {
        let initial = LatestPage(opsPage([1, 2, 3]), held: true)
        let harness = Harness(reader: reader([initial, LatestPage(nil)], all: [1, 2, 3]))
        let feed = try await harness.start()
        #expect(await harness.send(opsSnapshot([1, 2]), on: feed) { harness.store.state == .live })
        let pending = Task { await harness.store.select(ops) }
        try #require(await initial.arrived.wait(releasing: initial.release))
        #expect(await harness.send(opsSnapshot([1, 2, 3]), on: feed) { harness.store.thread.error != nil })
        initial.release.open()
        await pending.value
        #expect(harness.store.thread.messages.map(\.seq) == [1, 2, 3])
        #expect(harness.store.thread.error == nil)
        await harness.stop()
    }

    @Test func aShortFirstPageKeepsTheErrorOfItsFailedReloadForARetry() async throws {
        let initial = LatestPage(opsPage(Array(1 ... 50)), held: true)
        let harness = Harness(reader: reader(
            [initial, LatestPage(nil), LatestPage(opsPage(Array(62 ... 111), more: true))], all: Array(1 ... 111)
        ))
        let feed = try await harness.start()
        #expect(await harness.send(opsSnapshot(Array(1 ... 50)), on: feed) { harness.store.state == .live })
        let pending = Task { await harness.store.select(ops) }
        try #require(await initial.arrived.wait(releasing: initial.release))
        #expect(await harness.send(opsSnapshot(Array(1 ... 111)), on: feed) { harness.store.thread.error != nil })
        initial.release.open()
        await pending.value
        #expect(harness.store.thread.messages.map(\.seq) == Array(1 ... 50))
        #expect(harness.store.thread.error != nil)
        harness.store.retryHistory()
        #expect(await eventually { harness.store.thread.error == nil })
        #expect(harness.store.thread.messages.map(\.seq) == Array(62 ... 111))
        await harness.stop()
    }

    private func failingOlderPages(_ failures: Int) -> FakeReader {
        let remaining = Mutex(failures)
        let latest = opsPage([2, 3], more: true)
        let older = opsPage([1])
        return FakeReader { request in
            if request.before == nil { return latest }
            let fails = remaining.withLock { count in
                defer { count -= 1 }
                return count > 0
            }
            if fails { throw CallboardError.timedOut(command: "admin history") }
            return older
        }
    }

    @Test func loadingOlderMessagesAgainClearsTheErrorOfTheFailedPage() async throws {
        let harness = Harness(reader: failingOlderPages(1))
        _ = try await opened(harness, [2, 3])
        await harness.store.loadOlder()
        try #require(harness.store.thread.olderError != nil)
        await harness.store.loadOlder()
        #expect(harness.store.thread.messages.map(\.seq) == [1, 2, 3])
        #expect(harness.store.thread.olderError == nil)
        await harness.stop()
    }

    @Test func aReloadClearsTheErrorOfAFailedOlderPage() async throws {
        let harness = Harness(reader: failingOlderPages(1))
        let feed = try await opened(harness, [2, 3])
        await harness.store.loadOlder()
        try #require(harness.store.thread.olderError != nil)
        #expect(await harness.send(opsSnapshot([2, 3]), on: feed) { harness.store.thread.olderError == nil })
        #expect(harness.store.thread.messages.map(\.seq) == [2, 3])
        await harness.stop()
    }

    @Test func aFailedOlderPageIsReportedApartFromTheRefresh() async throws {
        let harness = Harness(reader: failingOlderPages(1))
        _ = try await opened(harness, [2, 3])
        await harness.store.loadOlder()
        #expect(harness.store.thread.olderError?.contains("did not finish") == true)
        #expect(harness.store.thread.error == nil)
        harness.store.retryHistory()
        #expect(harness.store.thread.refreshing == false)
        await harness.stop()
    }

    @Test func aFirstPageLandingAfterASnapshotDoesNotHideTheMissedOnes() async throws {
        let initial = LatestPage(opsPage(Array(1 ... 50)), held: true)
        let reload = LatestPage(opsPage(Array(62 ... 111), more: true), held: true)
        let harness = Harness(reader: reader([initial, reload], all: Array(1 ... 112)))
        let feed = try await harness.start()
        #expect(await harness.send(opsSnapshot(Array(1 ... 50)), on: feed) { harness.store.state == .live })
        let pending = Task { await harness.store.select(ops) }
        try #require(await initial.arrived.wait(releasing: initial.release))
        feed.yield(opsSnapshot(Array(1 ... 111)))
        try #require(await reload.arrived.wait(releasing: reload.release))
        #expect(await harness.send(opsBatch([112], total: Array(1 ... 112)), on: feed) {
            harness.store.thread.messages.map(\.seq) == [112]
        })
        initial.release.open()
        await pending.value
        reload.release.open()
        #expect(await eventually { harness.store.thread.messages.contains { $0.seq == 111 } })
        #expect(harness.store.thread.messages.map(\.seq) == Array(62 ... 112))
        #expect(harness.store.thread.more)
        #expect(harness.store.thread.loading == false)
        await harness.stop()
    }

    struct UnbrokenFirstLoad: Sendable, CustomTestStringConvertible {
        let testDescription: String
        let liveBefore: Range<Int64>
        let snapshotEnd: Int64
        let firstPage: ClosedRange<Int64>
        let liveAfter: ClosedRange<Int64>
    }

    @Test(arguments: [
        UnbrokenFirstLoad(testDescription: "snapshot reports nothing new", liveBefore: 51 ..< 51,
                          snapshotEnd: 50, firstPage: 1 ... 50, liveAfter: 51 ... 111),
        UnbrokenFirstLoad(testDescription: "snapshot reports only live messages", liveBefore: 51 ..< 61,
                          snapshotEnd: 60, firstPage: 1 ... 50, liveAfter: 61 ... 120),
        UnbrokenFirstLoad(testDescription: "first page reaches the snapshot's end", liveBefore: 51 ..< 51,
                          snapshotEnd: 111, firstPage: 62 ... 111, liveAfter: 112 ... 170)
    ])
    func aLateFirstPageWithoutAGapSurvivesTheReloadPage(_ load: UnbrokenFirstLoad) async throws {
        let seq = { (index: Int64) in index * 7 }
        let end = load.liveAfter.upperBound
        let initial = LatestPage(opsPage(load.firstPage.map(seq), more: load.firstPage.lowerBound > 1), held: true)
        let reload = LatestPage(opsPage((end - 49 ... end).map(seq), more: true), held: true)
        let harness = Harness(reader: reader([initial, reload], all: (1 ... end).map(seq)))
        let feed = try await harness.start()
        #expect(await harness.send(opsSnapshot((1 ... 50).map(seq)), on: feed) { harness.store.state == .live })
        let pending = Task { await harness.store.select(ops) }
        try #require(await initial.arrived.wait(releasing: initial.release))
        feed.yield(opsBatch(load.liveBefore.map(seq), total: (1 ..< load.liveBefore.upperBound).map(seq)))
        feed.yield(opsSnapshot((1 ... load.snapshotEnd).map(seq)))
        try #require(await reload.arrived.wait(releasing: reload.release))
        initial.release.open()
        await pending.value
        #expect(await harness.send(opsBatch(load.liveAfter.map(seq), total: (1 ... end).map(seq)), on: feed) {
            harness.store.thread.messages.last?.seq == seq(end)
        })
        try #require(await merge(harness, releasing: reload))
        #expect(harness.store.thread.messages.map(\.seq) == (load.firstPage.lowerBound ... end).map(seq))
        #expect(harness.store.thread.more == (load.firstPage.lowerBound > 1))
        await harness.stop()
    }

    struct FirstLoadSnapshot: Sendable, CustomTestStringConvertible {
        let testDescription: String
        let end: Int64
    }

    @Test(arguments: [
        FirstLoadSnapshot(testDescription: "first snapshot reports nothing new", end: 100),
        FirstLoadSnapshot(testDescription: "first snapshot reports missed messages", end: 160)
    ])
    func aFirstPageThatReachesTheFirstSnapshotSurvivesASecondOne(_ snapshot: FirstLoadSnapshot) async throws {
        let end = snapshot.end
        let initial = LatestPage(opsPage(Array(end - 49 ... end), more: true), held: true)
        let first = LatestPage(opsPage(Array(end - 49 ... end), more: true), held: true)
        let second = LatestPage(opsPage(Array(end + 2 ... end + 51), more: true), held: true)
        let harness = Harness(reader: reader([initial, first, second], all: Array(1 ... end + 51)))
        let feed = try await harness.start()
        #expect(await harness.send(opsSnapshot(Array(1 ... 100)), on: feed) { harness.store.state == .live })
        let pending = Task { await harness.store.select(ops) }
        try #require(await initial.arrived.wait(releasing: initial.release))
        feed.yield(opsSnapshot(Array(1 ... end)))
        try #require(await first.arrived.wait(releasing: first.release))
        feed.yield(opsBatch([end + 1], total: Array(1 ... end + 1)))
        feed.yield(opsSnapshot(Array(1 ... end + 1)))
        try #require(await second.arrived.wait(releasing: second.release))
        initial.release.open()
        await pending.value
        first.release.open()
        #expect(await harness.send(opsBatch(Array(end + 2 ... end + 51), total: Array(1 ... end + 51)), on: feed) {
            harness.store.thread.messages.last?.seq == end + 51
        })
        try #require(await merge(harness, releasing: second))
        #expect(harness.store.thread.messages.map(\.seq) == Array(end - 49 ... end + 51))
        #expect(harness.store.thread.more)
        await harness.stop()
    }

    @Test func aFirstPageLandingAfterTwoSnapshotsDoesNotHideTheMissedOnes() async throws {
        let initial = LatestPage(opsPage(Array(1 ... 50)), held: true)
        let first = LatestPage(opsPage(Array(62 ... 111), more: true), held: true)
        let second = LatestPage(opsPage(Array(63 ... 112), more: true), held: true)
        let harness = Harness(reader: reader([initial, first, second], all: Array(1 ... 112)))
        let feed = try await harness.start()
        #expect(await harness.send(opsSnapshot(Array(1 ... 50)), on: feed) { harness.store.state == .live })
        let pending = Task { await harness.store.select(ops) }
        try #require(await initial.arrived.wait(releasing: initial.release))
        feed.yield(opsSnapshot(Array(1 ... 111)))
        try #require(await first.arrived.wait(releasing: first.release))
        feed.yield(opsBatch([112], total: Array(1 ... 112)))
        feed.yield(opsSnapshot(Array(1 ... 112)))
        try #require(await second.arrived.wait(releasing: second.release))
        #expect(harness.store.thread.messages.map(\.seq) == [112])
        initial.release.open()
        await pending.value
        first.release.open()
        try #require(await merge(harness, releasing: second))
        #expect(harness.store.thread.messages.map(\.seq) == Array(63 ... 112))
        #expect(harness.store.thread.more)
        await harness.store.loadOlder()
        #expect(harness.store.thread.messages.map(\.seq) == Array(13 ... 112))
        await harness.stop()
    }

    @Test func aFirstPageLandingBeforeAFailedReloadKeepsTheGapForTheNextSnapshot() async throws {
        let initial = LatestPage(opsPage(Array(1 ... 50)), held: true)
        let failing = LatestPage(nil, held: true)
        let retry = LatestPage(opsPage(Array(63 ... 112), more: true))
        let harness = Harness(reader: reader([initial, failing, retry], all: Array(1 ... 112)))
        let feed = try await harness.start()
        #expect(await harness.send(opsSnapshot(Array(1 ... 50)), on: feed) { harness.store.state == .live })
        let pending = Task { await harness.store.select(ops) }
        try #require(await initial.arrived.wait(releasing: initial.release))
        feed.yield(opsSnapshot(Array(1 ... 111)))
        try #require(await failing.arrived.wait(releasing: failing.release))
        initial.release.open()
        await pending.value
        failing.release.open()
        #expect(await eventually { harness.store.thread.error != nil })
        #expect(await harness.send(opsBatch([112], total: Array(1 ... 112)), on: feed) {
            harness.store.thread.messages.last?.seq == 112
        })
        #expect(await harness.send(opsSnapshot(Array(1 ... 112)), on: feed) { harness.store.thread.error == nil })
        #expect(harness.store.thread.messages.map(\.seq) == Array(63 ... 112))
        #expect(harness.store.thread.more)
        await harness.stop()
    }

    @Test func aFirstPageThatSkipsALiveMessageFromBeforeTheSnapshotDropsIt() async throws {
        let initial = LatestPage(opsPage(Array(63 ... 112), more: true), held: true)
        let reload = LatestPage(opsPage(Array(63 ... 112), more: true), held: true)
        let harness = Harness(reader: reader([initial, reload], all: Array(1 ... 112)))
        let feed = try await harness.start()
        #expect(await harness.send(opsSnapshot(Array(1 ... 50)), on: feed) { harness.store.state == .live })
        let pending = Task { await harness.store.select(ops) }
        try #require(await initial.arrived.wait(releasing: initial.release))
        feed.yield(opsBatch([51], total: Array(1 ... 51)))
        feed.yield(opsSnapshot(Array(1 ... 111)))
        try #require(await reload.arrived.wait(releasing: reload.release))
        #expect(await harness.send(opsBatch([112], total: Array(1 ... 112)), on: feed) {
            harness.store.thread.messages.map(\.seq) == [51, 112]
        })
        initial.release.open()
        await pending.value
        #expect(harness.store.thread.messages.map(\.seq) == Array(63 ... 112))
        #expect(harness.store.thread.more)
        reload.release.open()
        await harness.stop()
    }

    private func expectOlderMessagesBefore101(_ harness: Harness) async {
        #expect(await eventually { harness.store.thread.messages.last?.seq == 152 })
        #expect(harness.store.thread.messages.map(\.seq) == Array(101 ... 152))
        #expect(harness.store.thread.more)
        await harness.store.loadOlder()
        #expect(harness.store.thread.messages.map(\.seq) == Array(51 ... 152))
    }

    @Test func aFirstPageThatStartsInsideTheLiveMessagesOffersOlderOnes() async throws {
        let initial = LatestPage(opsPage(Array(103 ... 152), more: true), held: true)
        let harness = Harness(reader: reader([initial], all: Array(1 ... 152)))
        let feed = try await harness.start()
        #expect(await harness.send(opsSnapshot(Array(1 ... 100)), on: feed) { harness.store.state == .live })
        let pending = Task { await harness.store.select(ops) }
        try #require(await initial.arrived.wait(releasing: initial.release))
        #expect(await harness.send(opsBatch(Array(101 ... 151), total: Array(1 ... 151)), on: feed) {
            harness.store.thread.messages.last?.seq == 151
        })
        initial.release.open()
        await pending.value
        await expectOlderMessagesBefore101(harness)
        await harness.stop()
    }

    @Test func aReloadPageThatStartsInsideTheLiveMessagesOffersOlderOnes() async throws {
        let other = "/stores/demo/callboard.sqlite"
        let harness = Harness(reader: reader([
            LatestPage(opsPage([1, 2])), LatestPage(nil), LatestPage(opsPage(Array(103 ... 152), more: true))
        ], all: Array(1 ... 152)))
        let feed = try await opened(harness, [1, 2])
        #expect(await harness.send(opsSnapshot(Array(1 ... 100), store: other), on: feed) {
            harness.store.thread.error != nil
        })
        #expect(await harness.send(opsBatch(Array(101 ... 151), total: Array(1 ... 151)), on: feed) {
            harness.store.thread.messages.last?.seq == 151
        })
        feed.yield(opsSnapshot(Array(1 ... 151), store: other))
        await expectOlderMessagesBefore101(harness)
        await harness.stop()
    }

    private func merge(_ harness: Harness, releasing page: LatestPage) async -> Bool {
        let merged = Gate()
        withObservationTracking {
            _ = harness.store.thread
        } onChange: { merged.open() }
        page.release.open()
        return await merged.wait(releasing: page.release)
    }

    struct EmptiedThread: Sendable, CustomTestStringConvertible {
        let testDescription: String
        let opened: ClosedRange<Int64>
        let store: String
        let page: ClosedRange<Int64>
    }

    @Test(arguments: [
        EmptiedThread(testDescription: "new store, page ends before the live message", opened: 1 ... 2,
                      store: "/stores/demo/callboard.sqlite", page: 62 ... 111),
        EmptiedThread(testDescription: "new store, page holds the live message", opened: 1 ... 2,
                      store: "/stores/demo/callboard.sqlite", page: 63 ... 112),
        EmptiedThread(testDescription: "shrunken history, page ends before the live message", opened: 151 ... 200,
                      store: Make.store, page: 62 ... 111),
        EmptiedThread(testDescription: "shrunken history, page holds the live message", opened: 151 ... 200,
                      store: Make.store, page: 63 ... 112)
    ])
    func pagesLoadedWhileAnEmptiedThreadReloadsSurviveItsPage(_ emptied: EmptiedThread) async throws {
        let all = Array(Int64(1) ... 112)
        let reload = LatestPage(opsPage(Array(emptied.page), more: true), held: true)
        let harness = Harness(reader: reader([LatestPage(opsPage(Array(emptied.opened))), reload], all: all))
        let feed = try await opened(harness, Array(1 ... emptied.opened.upperBound))
        feed.yield(opsSnapshot(Array(all.dropLast()), store: emptied.store))
        try #require(await reload.arrived.wait(releasing: reload.release))
        #expect(await harness.send(opsBatch([112], total: all), on: feed) {
            harness.store.thread.messages.map(\.seq) == [112]
        })
        await harness.store.loadOlder()
        await harness.store.loadOlder()
        #expect(harness.store.thread.messages.map(\.seq) == Array(12 ... 112))
        try #require(await merge(harness, releasing: reload))
        #expect(harness.store.thread.messages.map(\.seq) == Array(12 ... 112))
        #expect(harness.store.thread.more)
        await harness.stop()
    }

    @Test func anOlderPagePendingWhileAnEmptiedThreadReloadsStillLands() async throws {
        let all = Array(Int64(1) ... 112)
        let older = LatestPage(nil, held: true)
        let reload = LatestPage(opsPage(Array(63 ... 112), more: true), held: true)
        let harness = Harness(reader: reader([LatestPage(opsPage([1, 2])), reload], all: all, older: older))
        let feed = try await opened(harness, [1, 2])
        feed.yield(opsSnapshot(Array(all.dropLast()), store: "/stores/demo/callboard.sqlite"))
        try #require(await reload.arrived.wait(releasing: reload.release))
        #expect(await harness.send(opsBatch([112], total: all), on: feed) {
            harness.store.thread.messages.map(\.seq) == [112]
        })
        let paging = Task { await harness.store.loadOlder() }
        try #require(await older.arrived.wait(releasing: older.release))
        try #require(await merge(harness, releasing: reload))
        #expect(harness.store.thread.messages.map(\.seq) == Array(63 ... 112))
        #expect(harness.store.thread.loading)
        older.release.open()
        await paging.value
        #expect(harness.store.thread.messages.map(\.seq) == Array(62 ... 112))
        #expect(harness.store.thread.loading == false)
        await harness.stop()
    }

    @Test func anEmptiedThreadStillDetectsAPageThatSkipsItsLiveMessages() async throws {
        let all = Array(Int64(1) ... 219)
        let reload = LatestPage(opsPage(Array(170 ... 219), more: true), held: true)
        let harness = Harness(reader: reader([LatestPage(opsPage([1, 2])), reload], all: all))
        let feed = try await opened(harness, [1, 2])
        feed.yield(opsSnapshot(Array(1 ... 111), store: "/stores/demo/callboard.sqlite"))
        try #require(await reload.arrived.wait(releasing: reload.release))
        #expect(await harness.send(opsBatch([112], total: Array(1 ... 112)), on: feed) {
            harness.store.thread.messages.map(\.seq) == [112]
        })
        try #require(await merge(harness, releasing: reload))
        #expect(harness.store.thread.messages.map(\.seq) == Array(170 ... 219))
        await harness.store.loadOlder()
        #expect(harness.store.thread.messages.map(\.seq) == Array(120 ... 219))
        await harness.stop()
    }

    @Test func aFailedReloadThatMissedNothingKeepsThePagesLoadedOlder() async throws {
        let harness = Harness(reader: reader([
            LatestPage(opsPage(Array(51 ... 100), more: true)),
            LatestPage(nil),
            LatestPage(opsPage(Array(112 ... 161), more: true))
        ], all: Array(1 ... 161)))
        let feed = try await opened(harness, Array(1 ... 100))
        await harness.store.loadOlder()
        #expect(await harness.send(opsSnapshot(Array(1 ... 100)), on: feed) { harness.store.thread.error != nil })
        #expect(await harness.send(opsBatch(Array(101 ... 160), total: Array(1 ... 160)), on: feed) {
            harness.store.thread.messages.last?.seq == 160
        })
        #expect(await harness.send(opsSnapshot(Array(1 ... 161)), on: feed) {
            harness.store.thread.messages.last?.seq == 161
        })
        #expect(harness.store.thread.messages.map(\.seq) == Array(1 ... 161))
        #expect(harness.store.thread.more == false)
        await harness.stop()
    }

    @Test func liveMessagesThatStartTheConversationOfferNoOlderOnes() async throws {
        let harness = Harness(reader: reader([LatestPage(opsPage([]))], all: [1, 2]))
        let feed = try await harness.start()
        #expect(await harness.send(opsSnapshot([]), on: feed) { harness.store.state == .live })
        await harness.store.select(ops)
        #expect(await harness.send(opsBatch([1, 2], total: [1, 2]), on: feed) {
            harness.store.thread.messages.map(\.seq) == [1, 2]
        })
        #expect(harness.store.thread.more == false)
        await harness.stop()
    }

    @Test func aGapBehindALiveMessageDropsThePendingOlderPage() async throws {
        let older = LatestPage(nil, held: true)
        let reload = LatestPage(opsPage(Array(162 ... 211), more: true), held: true)
        let harness = Harness(reader: reader(
            [LatestPage(opsPage(Array(51 ... 100), more: true)), reload], all: Array(1 ... 212), older: older
        ))
        let feed = try await opened(harness, Array(1 ... 100))
        let paging = Task { await harness.store.loadOlder() }
        try #require(await older.arrived.wait(releasing: older.release))
        feed.yield(opsSnapshot(Array(1 ... 211)))
        try #require(await reload.arrived.wait(releasing: reload.release))
        #expect(await harness.send(opsBatch([212], total: Array(1 ... 212)), on: feed) {
            harness.store.thread.messages.last?.seq == 212
        })
        reload.release.open()
        #expect(await eventually { harness.store.thread.messages.contains { $0.seq == 211 } })
        #expect(harness.store.thread.loading == false)
        older.release.open()
        await paging.value
        #expect(harness.store.thread.messages.map(\.seq) == Array(162 ... 212))
        await harness.store.loadOlder()
        #expect(harness.store.thread.messages.map(\.seq) == Array(112 ... 212))
        #expect(await harness.reader.requests.map(\.before) == [nil, 51, nil, 162])
        await harness.stop()
    }

    @Test func aGapKeepsTheNewestStatusOfPageAndLiveMessages() async throws {
        let queued = Make.page(
            Make.conversation(ops, seqs: Array(1 ... 112)),
            (63 ... 112).map { submitted($0, state: "queued", revision: 1) },
            more: true
        )
        let reload = LatestPage(queued, held: true)
        let harness = Harness(reader: reader([LatestPage(opsPage(Array(1 ... 50))), reload], all: Array(1 ... 113)))
        let feed = try await opened(harness, Array(1 ... 50))
        feed.yield(Make.snapshot([Make.conversation(ops, seqs: Array(1 ... 111))], statusCursor: 1))
        try #require(await reload.arrived.wait(releasing: reload.release))
        feed.yield(Make.batch(
            [112, 113].map { submitted($0, state: "queued", revision: 1) },
            touching: [Make.conversation(ops, seqs: Array(1 ... 113))]
        ))
        let acknowledged = Make.status([111, 112, 113].map { submitted($0, state: "received", revision: 2) }, cursor: 2)
        #expect(await harness.send(acknowledged, on: feed) {
            harness.store.thread.messages.last?.submission?.label == "Received"
        })
        reload.release.open()
        #expect(await eventually { harness.store.thread.messages.contains { $0.seq == 111 } })
        #expect(harness.store.thread.messages.map(\.seq) == Array(63 ... 113))
        #expect(harness.store.thread.messages.suffix(4).map { $0.submission?.label }
            == ["Queued", "Received", "Received", "Received"])
        await harness.stop()
    }

    private func threadWithAnUnresolvedGapAt500(_ harness: Harness) async throws -> FakeSource.Feed {
        let feed = try await opened(harness, Array(1 ... 500))
        #expect(await harness.send(opsSnapshot(Array(1 ... 600)), on: feed) { harness.store.thread.error != nil })
        return feed
    }

    private func expectAGapBehindALiveMessage(
        _ harness: Harness, on feed: FakeSource.Feed, store: String = Make.store
    ) async {
        #expect(await harness.send(opsBatch([4], total: [1, 2, 3, 4]), on: feed) {
            harness.store.thread.messages.last?.seq == 4
        })
        #expect(await harness.send(opsSnapshot(Array(1 ... 600), store: store), on: feed) {
            harness.store.thread.messages.last?.seq == 100
        })
        #expect(harness.store.thread.messages.map(\.seq) == Array(51 ... 100))
        #expect(harness.store.thread.more)
    }

    private var readerWithTwoFailedLoads: FakeReader {
        reader([
            LatestPage(opsPage(Array(451 ... 500), more: true)),
            LatestPage(nil),
            LatestPage(nil),
            LatestPage(opsPage(Array(51 ... 100), more: true))
        ], all: Array(1 ... 100))
    }

    @Test(arguments: [Make.store, "/stores/demo/callboard.sqlite"])
    func anEmptiedThreadForgetsTheGapBeforeIt(store: String) async throws {
        let harness = Harness(reader: readerWithTwoFailedLoads)
        let feed = try await threadWithAnUnresolvedGapAt500(harness)
        #expect(await harness.send(opsSnapshot([1, 2, 3], store: store), on: feed) {
            harness.store.thread.messages.isEmpty && harness.store.thread.error != nil
        })
        await expectAGapBehindALiveMessage(harness, on: feed, store: store)
        await harness.stop()
    }

    @Test func aNewSelectionForgetsTheGapBeforeIt() async throws {
        let harness = Harness(reader: readerWithTwoFailedLoads)
        let feed = try await threadWithAnUnresolvedGapAt500(harness)
        await harness.store.select(nil)
        await harness.store.select(ops)
        await expectAGapBehindALiveMessage(harness, on: feed)
        await harness.stop()
    }

    @Test func aRenameDuringTheReloadKeepsTheGap() async throws {
        let renamed = "group:operations"
        let first = LatestPage(opsPage(Array(62 ... 111), more: true), held: true)
        let current = Make.page(
            Make.conversation(renamed, seqs: Array(1 ... 112)),
            (63 ... 112).map { Make.message($0, in: renamed) },
            more: true
        )
        let harness = Harness(reader: reader(
            [LatestPage(opsPage(Array(1 ... 50))), first, LatestPage(current)], all: Array(1 ... 112)
        ))
        let feed = try await opened(harness, Array(1 ... 50))
        feed.yield(opsSnapshot(Array(1 ... 111)))
        try #require(await first.arrived.wait(releasing: first.release))
        feed.yield(opsBatch([112], total: Array(1 ... 112)))
        let rename = Make.snapshot([Make.conversation(renamed, seqs: Array(1 ... 112), aliases: [ops])])
        #expect(await harness.send(rename, on: feed) { harness.store.thread.messages.contains { $0.seq == 111 } })
        first.release.open()
        #expect(harness.store.selectedId == renamed)
        #expect(harness.store.thread.messages.map(\.seq) == Array(63 ... 112))
        await harness.stop()
    }

    @Test func aReloadPageThatReachesTheThreadKeepsIt() async throws {
        let reload = LatestPage(opsPage(Array(11 ... 60), more: true), held: true)
        let harness = Harness(reader: reader([LatestPage(opsPage(Array(1 ... 50))), reload], all: Array(1 ... 61)))
        let feed = try await opened(harness, Array(1 ... 50))
        feed.yield(opsSnapshot(Array(1 ... 60)))
        try #require(await reload.arrived.wait(releasing: reload.release))
        #expect(await harness.send(opsBatch([61], total: Array(1 ... 61)), on: feed) {
            harness.store.thread.messages.last?.seq == 61
        })
        try #require(await merge(harness, releasing: reload))
        #expect(harness.store.thread.messages.map(\.seq) == Array(1 ... 61))
        #expect(harness.store.thread.more == false)
        await harness.stop()
    }

    @Test func aMergedReloadEndsItsGapCheck() async throws {
        let harness = Harness(reader: reader([
            LatestPage(opsPage(Array(1 ... 50))),
            LatestPage(opsPage(Array(11 ... 60), more: true)),
            LatestPage(opsPage(Array(72 ... 121), more: true))
        ], all: Array(1 ... 121)))
        let feed = try await opened(harness, Array(1 ... 50))
        #expect(await harness.send(opsSnapshot(Array(1 ... 60)), on: feed) {
            harness.store.thread.messages.last?.seq == 60
        })
        feed.yield(opsBatch(Array(61 ... 120), total: Array(1 ... 120)))
        #expect(await harness.send(opsSnapshot(Array(1 ... 121)), on: feed) {
            harness.store.thread.messages.last?.seq == 121
        })
        #expect(harness.store.thread.messages.map(\.seq) == Array(1 ... 121))
        await harness.stop()
    }

    @Test func pagesLoadedBehindALiveMessageSurviveTheNextSnapshot() async throws {
        let failing = LatestPage(nil)
        let harness = Harness(reader: reader(
            [LatestPage(nil), failing, LatestPage(opsPage(Array(64 ... 113), more: true))], all: Array(1 ... 113)
        ))
        let feed = try await harness.start()
        #expect(await harness.send(opsSnapshot(Array(1 ... 111)), on: feed) { harness.store.state == .live })
        await harness.store.select(ops)
        feed.yield(opsSnapshot(Array(1 ... 111)))
        try #require(await failing.arrived.wait(releasing: failing.release))
        #expect(await harness.send(opsBatch([112], total: Array(1 ... 112)), on: feed) {
            harness.store.thread.messages.map(\.seq) == [112]
        })
        await harness.store.loadOlder()
        #expect(harness.store.thread.messages.map(\.seq) == Array(62 ... 112))
        #expect(await harness.send(opsSnapshot(Array(1 ... 113)), on: feed) {
            harness.store.thread.messages.last?.seq == 113
        })
        #expect(harness.store.thread.messages.map(\.seq) == Array(62 ... 113))
        await harness.stop()
    }

    private func pagedReader() -> FakeReader {
        FakeReader { [ops] request in
            request.before == nil
                ? Make.page(
                    Make.conversation(ops, seqs: Array(1 ... 5)),
                    [3, 4, 5].map { Make.message($0, in: ops) },
                    more: true
                )
                : Make.page(Make.conversation(ops, seqs: Array(1 ... 5)), [1, 2].map { Make.message($0, in: ops) })
        }
    }

    @Test func liveAppendKeepsThePagesLoadedOlderUntilTheNextSelect() async throws {
        let harness = Harness(reader: pagedReader(), threadLimit: 3)
        let feed = try await harness.start()
        #expect(await harness.send(opening, on: feed) { harness.store.state == .live })
        await harness.store.select(ops)
        await harness.store.loadOlder()
        #expect(harness.store.thread.messages.map(\.seq) == [1, 2, 3, 4, 5])
        #expect(await harness.send(opsBatch([6], total: Array(1 ... 6)), on: feed) {
            harness.store.thread.messages.map(\.seq) == [2, 3, 4, 5, 6]
        })
        await harness.store.select(ops)
        #expect(await harness.send(opsBatch([6], total: Array(1 ... 6)), on: feed) {
            harness.store.thread.messages.map(\.seq) == [4, 5, 6]
        })
        await harness.stop()
    }

    @Test func liveAppendDuringLoadOlderDoesNotTrimAGapIntoTheThread() async throws {
        let arrived = Gate()
        let release = Gate()
        let paged = pagedReader()
        let harness = Harness(reader: FakeReader { [ops] request in
            if request.before != nil {
                arrived.open()
                await release.wait()
            }
            return try await paged.history(conversationId: ops, before: request.before, limit: 50)
        }, threadLimit: 3)
        let feed = try await harness.start()
        #expect(await harness.send(opening, on: feed) { harness.store.state == .live })
        await harness.store.select(ops)
        let pending = Task { await harness.store.loadOlder() }
        try #require(await arrived.wait(releasing: release))
        #expect(await harness.send(opsBatch([6], total: Array(1 ... 6)), on: feed) {
            harness.store.thread.messages.map(\.seq) == [3, 4, 5, 6]
        })
        release.open()
        await pending.value
        #expect(harness.store.thread.messages.map(\.seq) == [1, 2, 3, 4, 5, 6])
        await harness.stop()
    }

    @Test func reloadReplacingTheThreadDuringLoadOlderDropsTheOlderPage() async throws {
        let arrived = Gate()
        let release = Gate()
        let latestCalls = Mutex(0)
        let harness = Harness(reader: FakeReader { [ops] request in
            guard request.before == nil else {
                arrived.open()
                await release.wait()
                return Make.page(Make.conversation(ops, seqs: [1, 2]), [1, 2].map { Make.message($0, in: ops) })
            }
            let call = latestCalls.withLock { calls in
                calls += 1
                return calls
            }
            let seqs: [Int64] = call == 1 ? [3, 4, 5] : [60, 61]
            return Make.page(
                Make.conversation(ops, seqs: seqs), seqs.map { Make.message($0, in: ops) }, more: true
            )
        })
        let feed = try await harness.start()
        #expect(await harness.send(opening, on: feed) { harness.store.state == .live })
        await harness.store.select(ops)
        let pending = Task { await harness.store.loadOlder() }
        try #require(await arrived.wait(releasing: release))
        #expect(await harness.send(opening, on: feed) { harness.store.thread.messages.map(\.seq) == [60, 61] })
        release.open()
        await pending.value
        #expect(harness.store.thread.messages.map(\.seq) == [60, 61])
        #expect(harness.store.thread.more)
        #expect(harness.store.thread.loading == false)
        await harness.store.loadOlder()
        #expect(await harness.reader.requests.map(\.before) == [nil, 3, nil, 60])
        await harness.stop()
    }

    @Test func failedSelectStillOffersOlderMessagesOnceAppendsArrive() async throws {
        let harness = Harness()
        let feed = try await harness.start()
        #expect(await harness.send(opening, on: feed) { harness.store.state == .live })
        await harness.store.select(ops)
        #expect(await harness.send(opsBatch([3], total: [1, 2, 3]), on: feed) {
            harness.store.thread.messages.map(\.seq) == [3]
        })
        #expect(harness.store.thread.more)
        await harness.stop()
    }

    private func switchedStoreReader(firstGate: Gate? = nil, arrived: Gate? = nil) -> FakeReader {
        let calls = Mutex(0)
        return FakeReader { [ops] _ in
            let call = calls.withLock { count in
                count += 1
                return count
            }
            if call == 1, let firstGate {
                arrived?.open()
                await firstGate.wait()
            }
            let seqs: [Int64] = call == 1 ? [1, 2] : [10, 11]
            return Make.page(Make.conversation(ops, seqs: seqs), seqs.map { Make.message($0, in: ops) })
        }
    }

    @Test func storeChangeClearsTheSelectedThreadBeforeReloading() async throws {
        let other = "/stores/demo/callboard.sqlite"
        let harness = Harness(reader: switchedStoreReader())
        let feed = try await harness.start()
        #expect(await harness.send(opening, on: feed) { harness.store.state == .live })
        await harness.store.select(ops)
        #expect(harness.store.thread.messages.map(\.seq) == [1, 2])
        let demo = Make.snapshot([Make.conversation(ops, seqs: [10, 11])], store: other)
        #expect(await harness.send(demo, on: feed) { harness.store.thread.messages.map(\.seq) == [10, 11] })
        await harness.stop()
    }

    @Test func historyInFlightAcrossAStoreChangeIsIgnored() async throws {
        let other = "/stores/demo/callboard.sqlite"
        let arrived = Gate()
        let release = Gate()
        let harness = Harness(reader: switchedStoreReader(firstGate: release, arrived: arrived))
        let feed = try await harness.start()
        #expect(await harness.send(opening, on: feed) { harness.store.state == .live })
        let pending = Task { await harness.store.select(ops) }
        try #require(await arrived.wait(releasing: release))
        let demo = Make.snapshot([Make.conversation(ops, seqs: [10, 11])], store: other)
        #expect(await harness.send(demo, on: feed) { harness.store.thread.messages.map(\.seq) == [10, 11] })
        release.open()
        await pending.value
        #expect(harness.store.thread.messages.map(\.seq) == [10, 11])
        await harness.stop()
    }

    @Test func snapshotWhileViewingMarksTheSelectionViewed() async throws {
        let harness = Harness(reader: FakeReader(pages: [ops: opsPage([1, 2])]))
        let feed = try await harness.start()
        #expect(await harness.send(opening, on: feed) { harness.store.state == .live })
        harness.store.isViewing = true
        await harness.store.select(ops)
        let grown = Make.snapshot([Make.conversation(ops, seqs: [1, 2, 3, 4, 5]), Make.conversation(dm, seqs: [3])])
        #expect(await harness.send(grown, on: feed) { harness.store.conversations.first?.messages == 5 })
        #expect(harness.store.newCount(for: ops) == 0)
        await harness.stop()
    }

    @Test func batchesForOtherConversationsDoNotRewriteTheViewMarks() async throws {
        let harness = Harness(reader: FakeReader(pages: [ops: opsPage([1, 2])]))
        let feed = try await harness.start()
        #expect(await harness.send(opening, on: feed) { harness.store.state == .live })
        harness.store.isViewing = true
        await harness.store.select(ops)
        let marked = harness.tracker.marked
        let other = Make.batch([Make.message(5, in: dm)], touching: [Make.conversation(dm, seqs: [3, 5])])
        #expect(await harness.send(other, on: feed) { harness.store.newCount(for: dm) == 1 })
        #expect(harness.tracker.marked == marked)
        #expect(await harness.send(opsBatch([6], total: [1, 2, 6]), on: feed) {
            harness.store.thread.messages.map(\.seq) == [1, 2, 6]
        })
        #expect(harness.tracker.marked == marked + [ops])
        await harness.stop()
    }

    @Test func slowHistoryReloadDoesNotStallTheFeed() async throws {
        let release = Gate()
        let calls = Mutex(0)
        let harness = Harness(reader: FakeReader { [ops] _ in
            let call = calls.withLock { count in
                count += 1
                return count
            }
            if call > 1 { await release.wait() }
            return Make.page(Make.conversation(ops, seqs: [1, 2]), [1, 2].map { Make.message($0, in: ops) })
        })
        let feed = try await harness.start()
        #expect(await harness.send(opening, on: feed) { harness.store.state == .live })
        await harness.store.select(ops)
        feed.yield(opening)
        let other = Make.batch([Make.message(5, in: dm)], touching: [Make.conversation(dm, seqs: [3, 5])])
        #expect(await harness.send(other, on: feed) { harness.store.newCount(for: dm) == 1 })
        release.open()
        await harness.stop()
    }

    private func archiving(_ id: String, seqs: [Int64], archived: Bool = true) -> WatchEvent {
        Make.batch([], touching: [Make.conversation(id, seqs: seqs, archived: archived)])
    }

    private func rowIds(_ store: ChatStore, _ mode: ListMode = .grouped) -> [String] {
        store.sections(mode: mode).flatMap(\.rows).map(\.id)
    }

    @Test func theGoldenArchiveLineMovesAChatToTheArchiveLive() async throws {
        let decoder = JSONDecoder()
        decoder.keyDecodingStrategy = .convertFromSnakeCase
        decoder.dateDecodingStrategy = .iso8601
        let snapshot = try decoder.decode(Snapshot.self, from: Fixture.data("admin-watch-snapshot"))
        let batch = try decoder.decode(MessageBatch.self, from: Fixture.data("admin-watch-archive"))
        let harness = Harness()
        let feed = try await harness.start()
        #expect(await harness.send(.snapshot(snapshot), on: feed) { harness.store.state == .live })
        #expect(rowIds(harness.store) == [ops, dm])
        #expect(await harness.send(.messages(batch), on: feed) { rowIds(harness.store) == [dm] })
        #expect(harness.store.conversations.map(\.id) == [ops, dm])
        #expect(harness.store.conversations.first?.messages == 2)
        harness.store.show(.archive)
        #expect(harness.store.tab == .archive)
        #expect(rowIds(harness.store) == [ops])
        await harness.stop()
    }

    @Test func bothSortModesListOnlyTheCurrentTab() async throws {
        let harness = Harness()
        let feed = try await harness.start()
        let mixed = Make.snapshot([
            Make.conversation(ops, name: "ops", seqs: [1, 2]),
            Make.conversation("group:old", name: "old", seqs: [4], archived: true),
            Make.conversation(dm, seqs: [3]),
            Make.conversation("dm:enki:niels", members: ["enki", "niels"], seqs: [5], archived: true),
            Make.conversation("mail:1", seqs: [6], archived: true)
        ])
        #expect(await harness.send(mixed, on: feed) { harness.store.state == .live })
        #expect(rowIds(harness.store, .grouped) == [ops, dm])
        #expect(rowIds(harness.store, .recent) == [dm, ops])
        harness.store.show(.archive)
        #expect(rowIds(harness.store, .grouped) == ["group:old", "dm:enki:niels"])
        #expect(rowIds(harness.store, .recent) == ["dm:enki:niels", "group:old"])
        await harness.stop()
    }

    @Test func archivingTheSelectionClearsItBeforeTheViewMarkMoves() async throws {
        let harness = Harness(reader: FakeReader(pages: [ops: opsPage([1, 2])]))
        let feed = try await harness.start()
        #expect(await harness.send(opening, on: feed) { harness.store.state == .live })
        harness.store.isViewing = true
        await harness.store.select(ops)
        let marked = harness.tracker.marked
        let archived = Make.batch(
            [Make.message(4, in: ops)],
            touching: [Make.conversation(ops, name: "ops", seqs: [1, 2, 4], archived: true)]
        )
        #expect(await harness.send(archived, on: feed) { harness.store.selectedId == nil })
        #expect(harness.store.thread.messages.isEmpty)
        #expect(harness.store.thread.loading == false)
        #expect(harness.tracker.marked == marked)
        #expect(harness.store.newCount(for: ops) == 1)
        #expect(rowIds(harness.store) == [dm])
        harness.store.show(.archive)
        #expect(harness.store.sections(mode: .grouped).flatMap(\.rows).map(\.newCount) == [1])
        await harness.stop()
    }

    @Test func aSnapshotThatArchivesTheSelectionClearsIt() async throws {
        let harness = Harness(reader: FakeReader(pages: [ops: opsPage([1, 2])]))
        let feed = try await harness.start()
        #expect(await harness.send(opening, on: feed) { harness.store.state == .live })
        harness.store.isViewing = true
        await harness.store.select(ops)
        let marked = harness.tracker.marked
        let requests = await harness.reader.requests.count
        let archived = Make.snapshot([
            Make.conversation(ops, name: "ops", seqs: [1, 2], archived: true),
            Make.conversation(dm, seqs: [3])
        ])
        #expect(await harness.send(archived, on: feed) {
            harness.store.conversations.first?.isArchived == true
        })
        #expect(harness.store.selectedId == nil)
        #expect(harness.store.thread.messages.isEmpty)
        #expect(harness.tracker.marked == marked)
        #expect(await harness.reader.requests.count == requests)
        await harness.stop()
    }

    @Test func showingTheCurrentTabKeepsTheSelection() async throws {
        let harness = Harness(reader: FakeReader(pages: [ops: opsPage([1, 2])]))
        let feed = try await harness.start()
        #expect(await harness.send(opening, on: feed) { harness.store.state == .live })
        await harness.store.select(ops)
        harness.store.show(.chats)
        #expect(harness.store.selectedId == ops)
        #expect(harness.store.thread.messages.map(\.seq) == [1, 2])
        await harness.stop()
    }

    @Test func theBadgeCountsActiveChatsAndRestoreKeepsTheUnread() async throws {
        let harness = Harness()
        let feed = try await harness.start()
        feed.yield(opening)
        #expect(await harness.send(opsBatch([4, 5], total: [1, 2, 4, 5]), on: feed) { harness.store.totalNew == 2 })
        #expect(await harness.send(archiving(ops, seqs: [1, 2, 4, 5]), on: feed) { harness.store.totalNew == 0 })
        #expect(harness.store.newCount(for: ops) == 2)
        let whileArchived = Make.batch(
            [Make.message(6, in: ops)],
            touching: [Make.conversation(ops, seqs: [1, 2, 4, 5, 6], archived: true)]
        )
        #expect(await harness.send(whileArchived, on: feed) { harness.store.newCount(for: ops) == 3 })
        #expect(harness.store.totalNew == 0)
        let restored = archiving(ops, seqs: [1, 2, 4, 5, 6], archived: false)
        #expect(await harness.send(restored, on: feed) { harness.store.totalNew == 3 })
        #expect(rowIds(harness.store) == [ops, dm])
        await harness.stop()
    }

    @Test func anArchivedOnlyStoreKeepsTheArchiveReachable() async throws {
        let harness = Harness(reader: FakeReader(pages: [ops: opsPage([1, 2])]))
        let feed = try await harness.start()
        let allArchived = Make.snapshot([
            Make.conversation(ops, name: "ops", seqs: [1, 2], archived: true),
            Make.conversation(dm, seqs: [3], archived: true)
        ])
        #expect(await harness.send(allArchived, on: feed) { harness.store.state == .live })
        #expect(harness.store.allChats.map(\.id) == [ops, dm])
        #expect(harness.store.sections(mode: .grouped).isEmpty)
        #expect(ListNavigation.step(from: nil, by: 1, in: harness.store.sections(mode: .grouped)) == nil)
        harness.store.show(.archive)
        let sections = harness.store.sections(mode: .grouped)
        #expect(ListNavigation.step(from: nil, by: 1, in: sections) == ops)
        #expect(ListNavigation.step(from: ops, by: 1, in: sections) == dm)
        harness.store.isViewing = true
        await harness.store.select(ops)
        #expect(harness.store.thread.messages.map(\.seq) == [1, 2])
        #expect(harness.tracker.marked == [ops])
        await harness.stop()
    }

    @Test func keyboardNavigationStaysInTheCurrentTab() async throws {
        let harness = Harness()
        let feed = try await harness.start()
        let mixed = Make.snapshot([
            Make.conversation(ops, name: "ops", seqs: [1, 2]),
            Make.conversation("group:old", name: "old", seqs: [4], archived: true),
            Make.conversation(dm, seqs: [3])
        ])
        #expect(await harness.send(mixed, on: feed) { harness.store.state == .live })
        feed.yield(Make.batch(
            [Make.message(5, in: "group:old")],
            touching: [Make.conversation("group:old", name: "old", seqs: [4, 5], archived: true)]
        ))
        #expect(await harness.send(opsBatch([6], total: [1, 2, 6]), on: feed) { harness.store.newCount(for: ops) == 1 })
        let sections = harness.store.sections(mode: .grouped)
        #expect(ListNavigation.step(from: ops, by: 1, in: sections) == dm)
        #expect(ListNavigation.step(from: dm, by: 1, in: sections) == dm)
        #expect(ListNavigation.nextWithNew(after: ops, in: sections) == nil)
        #expect(ListNavigation.nextWithNew(after: dm, in: sections) == ops)
        await harness.stop()
    }

    @Test func switchingTabsClearsTheSelectionAndAQueuedSelectionStaysOut() async throws {
        let harness = Harness(reader: FakeReader(pages: [ops: opsPage([1, 2])]))
        let feed = try await harness.start()
        #expect(await harness.send(opening, on: feed) { harness.store.state == .live })
        await harness.store.select(ops)
        harness.store.show(.archive)
        #expect(harness.store.selectedId == nil)
        #expect(harness.store.thread.messages.isEmpty)
        #expect(harness.store.thread.loading == false)
        harness.store.show(.chats)
        let queued = Task { await harness.store.select(dm) }
        harness.store.show(.archive)
        await queued.value
        harness.store.show(.chats)
        let cancelled = Task { await harness.store.select(dm) }
        cancelled.cancel()
        await cancelled.value
        #expect(harness.store.selectedId == nil)
        #expect(await harness.reader.requests.map(\.conversationId) == [ops])
        await harness.stop()
    }

    @Test func aSelectSuspendedAcrossAnArchiveCannotResurrectTheThread() async throws {
        let arrived = Gate()
        let release = Gate()
        let harness = Harness(reader: FakeReader { [ops] _ in
            arrived.open()
            await release.wait()
            return Make.page(Make.conversation(ops, seqs: [1, 2]), [1, 2].map { Make.message($0, in: ops) })
        })
        let feed = try await harness.start()
        #expect(await harness.send(opening, on: feed) { harness.store.state == .live })
        harness.store.isViewing = true
        let pending = Task { await harness.store.select(ops) }
        await arrived.wait()
        #expect(await harness.send(archiving(ops, seqs: [1, 2]), on: feed) { harness.store.selectedId == nil })
        release.open()
        await pending.value
        #expect(harness.store.selectedId == nil)
        #expect(harness.store.thread.messages.isEmpty)
        #expect(harness.store.thread.loading == false)
        #expect(harness.tracker.marked.isEmpty)
        await harness.stop()
    }

    @Test func aReloadQueuedByASnapshotStaysOutAfterTheTabChanges() async throws {
        let harness = Harness(reader: FakeReader { [ops] _ in
            Make.page(Make.conversation(ops, seqs: [1, 2]), [1, 2].map { Make.message($0, in: ops) })
        })
        let feed = try await harness.start()
        #expect(await harness.send(opening, on: feed) { harness.store.state == .live })
        await harness.store.select(ops)
        #expect(await harness.reader.requests.count == 1)
        let changed = Make.snapshot([Make.conversation(ops, name: "ops", seqs: [1, 2], preview: "changed")])
        withObservationTracking {
            _ = harness.store.conversations
        } onChange: { [store = harness.store] in
            Task { @MainActor in store.show(.archive) }
        }
        #expect(await harness.send(changed, on: feed) { harness.store.tab == .archive })
        #expect(harness.store.conversations.contains { $0.last?.preview == "changed" })
        for _ in 0 ..< 50 {
            await Task.yield()
        }
        #expect(await harness.reader.requests.count == 1)
        #expect(harness.store.selectedId == nil)
        #expect(harness.store.thread.messages.isEmpty)
        #expect(harness.store.thread.loading == false)
        await harness.stop()
    }

    @Test func aReloadSuspendedAcrossAnArchiveCannotResurrectTheThread() async throws {
        let arrived = Gate()
        let release = Gate()
        let calls = Mutex(0)
        let returned = Mutex(false)
        let harness = Harness(reader: FakeReader { [ops] _ in
            let call = calls.withLock { count in
                count += 1
                return count
            }
            if call > 1 {
                arrived.open()
                await release.wait()
                returned.withLock { $0 = true }
            }
            let seqs: [Int64] = call == 1 ? [1, 2] : [1, 2, 3]
            return Make.page(Make.conversation(ops, seqs: seqs), seqs.map { Make.message($0, in: ops) })
        })
        let feed = try await harness.start()
        #expect(await harness.send(opening, on: feed) { harness.store.state == .live })
        harness.store.isViewing = true
        await harness.store.select(ops)
        feed.yield(opening)
        await arrived.wait()
        #expect(await harness.send(archiving(ops, seqs: [1, 2]), on: feed) { harness.store.selectedId == nil })
        let marked = harness.tracker.marked
        release.open()
        #expect(await eventually { returned.withLock { $0 } })
        for _ in 0 ..< 50 {
            await Task.yield()
        }
        #expect(harness.store.selectedId == nil)
        #expect(harness.store.thread.messages.isEmpty)
        #expect(harness.store.thread.loading == false)
        #expect(harness.tracker.marked == marked)
        await harness.stop()
    }

    @Test func attemptResetsOnlyAfterAStreamStayedUpLongEnough() {
        let cases: [(Int, Duration?, Int)] = [
            (3, nil, 3), (3, .seconds(29), 3), (3, .seconds(30), 0), (3, .seconds(300), 0)
        ]
        #expect(cases.map { ChatStore.nextAttempt($0.0, upFor: $0.1) } == cases.map(\.2))
    }

    @Test func defaultBackoffDoublesUpToThirtySeconds() {
        #expect((0 ..< 7).map(ChatStore.defaultBackoff) == [1, 2, 4, 8, 16, 30, 30].map { .seconds($0) })
    }

    @Test func aMissingReaderArrivalOpensTheReleaseGateAtTheDeadline() async {
        let arrived = Gate()
        let release = Gate()
        #expect(await arrived.wait(releasing: release, within: .milliseconds(20)) == false)
        #expect(await release.wait(releasing: arrived))
    }
}
