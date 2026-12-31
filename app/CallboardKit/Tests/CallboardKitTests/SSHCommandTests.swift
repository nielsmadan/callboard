import CallboardKit
import Foundation
import Testing

@Suite("SSH command")
struct SSHCommandTests {
    @Test(arguments: ["/bin/sh", "/bin/tcsh"])
    func historyPassesLiteralArgumentsToTheRemoteOverride(_ shell: String) async throws {
        try await SSHStub.with(shell: shell) { ssh in
            let path = "other tools/callboard '\u{301}special' $"
            try ssh.install("""
            printf '%s\\n' "$@" > argv
            exec cat "$FIXTURE"
            """, at: path)
            let host = try RemoteHost(destination: "alex@studio", callboardPath: "~/" + path)
            let command = try ssh.command(host, environment: ["FIXTURE": Fixture.url("admin-history").path])
            let id = "group:studio's $HOME; release!"
            let page = try await CallboardClient(command: command).history(conversationId: id, before: 12, limit: 6)
            let log = try String(contentsOf: ssh.directory.appending(path: "argv"), encoding: .utf8)
            #expect(log.split(separator: "\n").map(String.init) == [
                "admin", "history", id, "--limit", "6", "--before", "12", "--json"
            ])
            #expect(page.conversation.id == "group:ops")
            #expect(ssh.destinations == ["alex@studio"])
        }
    }

    @Test func usesTheHomeInstallationBeforePATH() async throws {
        try await SSHStub.with { ssh in
            try ssh.install("printf 'home\\n' >&2; exit 23", at: ".local/bin/callboard")
            try ssh.install("printf 'path\\n' >&2; exit 24", at: "bin/callboard")
            let command = try ssh.command(RemoteHost(destination: "studio"))
            await #expect(throws: CallboardError.commandFailed(
                command: "admin history", exitCode: 23, code: nil, message: "home"
            )) {
                try await CallboardClient(command: command).history(
                    conversationId: "group:release",
                    before: nil,
                    limit: 1
                )
            }
        }
    }

    @Test func missingOverrideReportsTheHostAndExitStatus() async throws {
        try await SSHStub.with { ssh in
            try ssh.install("exit 24", at: ".local/bin/callboard")
            let command = try ssh.command(RemoteHost(destination: "studio", callboardPath: "missing/callboard"))
            await #expect(throws: CallboardError.commandFailed(
                command: "admin history", exitCode: 127, code: nil, message: "callboard not found on studio"
            )) {
                try await CallboardClient(command: command).history(
                    conversationId: "group:release",
                    before: nil,
                    limit: 1
                )
            }
        }
    }

    @Test func cancellingTheWatchClosesRemoteStandardInput() async throws {
        try await SSHStub.with { ssh in
            let line = try WatchLine.snapshot()
            try line.appending("\n").write(
                to: ssh.directory.appending(path: "snapshot"),
                atomically: true,
                encoding: .utf8
            )
            try ssh.install("""
            cat snapshot
            cat > /dev/null
            touch eof
            """, at: ".local/bin/callboard")
            let command = try ssh.command(RemoteHost(destination: "studio"))
            let received = Gate()
            let task = Task {
                for try await event in CallboardWatch(command: command).events() {
                    if case .snapshot = event { received.open() }
                }
            }
            defer { task.cancel() }
            try #require(await received.wait(releasing: Gate()))
            task.cancel()
            try await task.value
            #expect(await WatchStub.until(.seconds(2)) {
                FileManager.default.fileExists(atPath: ssh.directory.appending(path: "eof").path)
            })
        }
    }

    @Test func aRemoteWatchThatNeverSendsASnapshotTimesOut() async throws {
        try await SSHStub.with { ssh in
            try ssh.install("exec cat > /dev/null", at: ".local/bin/callboard")
            let command = try ssh.command(RemoteHost(destination: "studio"))
            let watch = CallboardWatch(command: command, startupTimeout: .milliseconds(500))
            await #expect(throws: CallboardError.timedOut(command: "admin watch")) {
                for try await _ in watch.events() {}
            }
        }
    }

    @Test func anOlderRemoteCallboardIsWatchedWithoutTheFilter() async throws {
        try await SSHStub.with { ssh in
            try WatchLine.chatsOnlyRefusal().write(
                to: ssh.directory.appending(path: "refusal"), atomically: true, encoding: .utf8
            )
            try WatchLine.snapshot().appending("\n").write(
                to: ssh.directory.appending(path: "snapshot"), atomically: true, encoding: .utf8
            )
            try ssh.install("""
            case "$*" in *--chats-only*) cat refusal; exit 2;; esac
            cat snapshot
            exec cat > /dev/null
            """, at: ".local/bin/callboard")
            let command = try ssh.command(RemoteHost(destination: "studio"))
            var iterator = CallboardWatch(command: command).events().makeAsyncIterator()
            guard case .snapshot = try await iterator.next() else {
                Issue.record("expected a snapshot")
                return
            }
            #expect(ssh.destinations == ["studio", "studio"])
        }
    }

    @Test func theUnfilteredRemoteWatchKeepsTheFirstStartupDeadline() async throws {
        try await SSHStub.with { ssh in
            try WatchLine.chatsOnlyRefusal().write(
                to: ssh.directory.appending(path: "refusal"), atomically: true, encoding: .utf8
            )
            try ssh.install("""
            case "$*" in *--chats-only*) sleep 2; cat refusal; exit 2;; esac
            exec cat > /dev/null
            """, at: ".local/bin/callboard")
            let command = try ssh.command(RemoteHost(destination: "studio"))
            let watch = CallboardWatch(command: command, startupTimeout: .seconds(5))
            let clock = ContinuousClock()
            let elapsed = await clock.measure {
                await #expect(throws: CallboardError.timedOut(command: "admin watch")) {
                    for try await _ in watch.events() {}
                }
            }
            #expect(ssh.destinations == ["studio", "studio"])
            #expect(elapsed < .milliseconds(6900))
        }
    }

    @Test func aRemoteWatchCanDeliverEventsAfterItsStartupDeadline() async throws {
        try await SSHStub.with { ssh in
            try WatchLine.snapshot().appending("\n").write(
                to: ssh.directory.appending(path: "snapshot"), atomically: true, encoding: .utf8
            )
            try WatchLine.empty(cursor: 1).appending("\n").write(
                to: ssh.directory.appending(path: "messages"), atomically: true, encoding: .utf8
            )
            try ssh.install("""
            cat snapshot
            sleep 1.5
            cat messages
            """, at: ".local/bin/callboard")
            let command = try ssh.command(RemoteHost(destination: "studio"))
            let watch = CallboardWatch(command: command, startupTimeout: .seconds(1))
            var iterator = watch.events().makeAsyncIterator()
            guard case .snapshot? = try await iterator.next() else {
                Issue.record("expected the initial snapshot")
                return
            }
            guard case let .messages(batch)? = try await iterator.next() else {
                Issue.record("expected messages after the startup deadline")
                return
            }
            #expect(batch.cursor == 1)
        }
    }

    @Test func anUnreadSSHStreamStopsOnBacklog() async throws {
        try await SSHStub.with { ssh in
            let lines = try [WatchLine.snapshot()] + (1 ... 520).map(WatchLine.empty(cursor:))
            let events = ssh.directory.appending(path: "events")
            try (lines.joined(separator: "\n") + "\n").write(to: events, atomically: true, encoding: .utf8)
            try ssh.install("""
            cat events
            cat > /dev/null
            touch eof
            """, at: ".local/bin/callboard")
            let command = try ssh.command(RemoteHost(destination: "studio"))
            let watch = CallboardWatch(command: command)
            let stream = watch.events()
            try #require(await WatchStub.until(.seconds(3)) {
                FileManager.default.fileExists(atPath: ssh.directory.appending(path: "eof").path)
            })
            await #expect(throws: CallboardError.watchBacklog) {
                for try await _ in stream {}
            }
        }
    }
}
