import Foundation
import Synchronization

public protocol EventSource: Sendable {
    func events() -> AsyncThrowingStream<WatchEvent, Error>
}

public struct CallboardWatch: EventSource {
    static let maxLineBytes = 64 * 1024 * 1024
    fileprivate static let maxRemoteEvents = 512

    private let command: CallboardCommand
    private let interval: Double
    private let startupTimeout: Duration

    public init(command: CallboardCommand, interval: Double = 0.25, startupTimeout: Duration = .seconds(35)) {
        self.command = command
        self.interval = interval
        self.startupTimeout = startupTimeout
    }

    public func events() -> AsyncThrowingStream<WatchEvent, Error> {
        let (stream, continuation) = AsyncThrowingStream.makeStream(
            of: WatchEvent.self,
            throwing: Error.self,
            bufferingPolicy: command.host == nil ? .unbounded : .bufferingOldest(Self.maxRemoteEvents)
        )
        let run = WatchRun(
            command: command,
            interval: interval,
            startupDeadline: command.host == nil ? nil : ContinuousClock.now + startupTimeout,
            continuation: continuation
        )
        continuation.onTermination = { termination in
            Task {
                if case .cancelled = termination { run.end { $0.cancel() } } else { run.end { $0.stop() } }
            }
        }
        run.start(chatsOnly: true)
        return stream
    }
}

private final class WatchRun: Sendable {
    private struct State {
        var session: WatchSession?
        var ended = false
    }

    private static let chatsOnlyFlag = "--chats-only"

    private let state = Mutex(State())
    private let command: CallboardCommand
    private let interval: Double
    private let startupDeadline: ContinuousClock.Instant?
    private let continuation: AsyncThrowingStream<WatchEvent, Error>.Continuation

    init(
        command: CallboardCommand,
        interval: Double,
        startupDeadline: ContinuousClock.Instant?,
        continuation: AsyncThrowingStream<WatchEvent, Error>.Continuation
    ) {
        self.command = command
        self.interval = interval
        self.startupDeadline = startupDeadline
        self.continuation = continuation
    }

    func start(chatsOnly: Bool) {
        let arguments = ["admin", "watch", "--json", "--interval", String(interval)]
        let session = WatchSession(
            invocation: command.invocation(chatsOnly ? arguments + [Self.chatsOnlyFlag] : arguments),
            lineLimit: CallboardWatch.maxLineBytes,
            isRemote: command.host != nil,
            continuation: continuation,
            recover: { [weak self] error in
                guard chatsOnly, let self, Self.rejectsChatsOnly(error) else { return false }
                start(chatsOnly: false)
                return true
            }
        )
        let ended = state.withLock { state -> Bool in
            state.session = session
            return state.ended
        }
        if !ended { session.start(startupDeadline: startupDeadline) }
    }

    func end(_ stop: (WatchSession) -> Void) {
        let session = state.withLock { state -> WatchSession? in
            state.ended = true
            return state.session
        }
        if let session { stop(session) }
    }

    private static func rejectsChatsOnly(_ error: any Error) -> Bool {
        guard case let .commandFailed(_, _, code, message) = error as? CallboardError else { return false }
        return code == "usage" && message == "unrecognized arguments: \(chatsOnlyFlag)"
    }
}

private struct WireEvent: Decodable {
    let event: WatchEvent?

    init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: Key.self)
        let kind = try container.decode(String.self, forKey: .event)
        switch kind {
        case "snapshot":
            event = try .snapshot(Snapshot(from: decoder))
        case "messages":
            event = try .messages(MessageBatch(from: decoder))
        case "message_status":
            event = try .messageStatus(MessageStatusBatch(from: decoder))
        default:
            event = nil
        }
    }

    private enum Key: String, CodingKey {
        case event
    }
}

private final class WatchSession: Sendable {
    private static let name = "admin watch"
    private static let lifelineGrace = Duration.seconds(2)
    private static let killGrace = Duration.seconds(1)
    private static let quietPeriod = Duration.seconds(1)
    private static let drainCap = Duration.seconds(5)

    private enum Failure: Error {
        case thrown(any Error)
        case reported(code: String?, message: String)
    }

    private struct State {
        var splitter: LineSplitter
        var standardError = Data()
        var launched = false
        var exited = false
        var exitCode: Int32 = 0
        var stdoutOpen = true
        var stderrOpen = true
        var reads = 0
        var failure: Failure?
        var stopping = false
        var cancelled = false
        var concluded = false
        var receivedSnapshot = false
        var queuedSizes: [Int] = []

        var accepting: Bool {
            !concluded && !cancelled && failure == nil
        }
    }

    private let state: Mutex<State>
    private let process = Process()
    private let stdinPipe = Pipe()
    private let stdoutPipe = Pipe()
    private let stderrPipe = Pipe()
    private let continuation: AsyncThrowingStream<WatchEvent, Error>.Continuation
    private let isRemote: Bool
    private let recover: @Sendable (any Error) -> Bool

    init(
        invocation: CommandInvocation,
        lineLimit: Int,
        isRemote: Bool,
        continuation: AsyncThrowingStream<WatchEvent, Error>.Continuation,
        recover: @escaping @Sendable (any Error) -> Bool
    ) {
        state = Mutex(State(splitter: LineSplitter(limit: lineLimit)))
        self.isRemote = isRemote
        self.continuation = continuation
        self.recover = recover
        invocation.configure(process)
        process.standardInput = stdinPipe
        process.standardOutput = stdoutPipe
        process.standardError = stderrPipe
    }

    func start(startupDeadline: ContinuousClock.Instant?) {
        process.terminationHandler = { [self] finished in
            exited(finished.terminationStatus)
        }
        stdoutPipe.fileHandleForReading.readabilityHandler = { [self] handle in
            receiveOutput(handle.availableData)
        }
        stderrPipe.fileHandleForReading.readabilityHandler = { [self] handle in
            receiveError(handle.availableData)
        }
        do {
            try process.run()
        } catch {
            let failure = CallboardError.launching(process.executableURL, failedWith: error)
            state.withLock {
                $0.failure = .thrown(failure)
                $0.exited = true
                $0.stdoutOpen = false
                $0.stderrOpen = false
            }
            concludeIfDone()
            return
        }
        try? stdinPipe.fileHandleForReading.close()
        let stoppedWhileLaunching = state.withLock { state -> Bool in
            state.launched = true
            return state.stopping && !state.exited
        }
        if stoppedWhileLaunching {
            escalate()
        } else if let startupDeadline {
            Task { [weak self] in
                guard await (try? Task.sleep(until: startupDeadline, clock: .continuous)) != nil else { return }
                self?.checkStartupDeadline()
            }
        }
    }

    private func checkStartupDeadline() {
        let stalled = state.withLock { state -> Bool in
            guard !state.receivedSnapshot, !state.exited, !state.stopping, state.accepting else { return false }
            state.failure = .thrown(CallboardError.timedOut(command: Self.name))
            return true
        }
        if stalled { stop() }
    }

    func cancel() {
        state.withLock { $0.cancelled = true }
        stop()
    }

    func stop() {
        let (first, running) = state.withLock { state -> (Bool, Bool) in
            defer { state.stopping = true }
            return (!state.stopping, state.launched && !state.exited)
        }
        guard first else { return }
        try? stdinPipe.fileHandleForWriting.close()
        if running { escalate() }
    }

    private func escalate() {
        let pid = process.processIdentifier
        Task {
            try? await Task.sleep(for: Self.lifelineGrace)
            guard isRunning else { return }
            kill(pid, SIGTERM)
            try? await Task.sleep(for: Self.killGrace)
            guard isRunning else { return }
            kill(pid, SIGKILL)
        }
    }

    private var isRunning: Bool {
        state.withLock { !$0.exited }
    }

    private func receiveOutput(_ data: Data) {
        if data.isEmpty { stdoutPipe.fileHandleForReading.readabilityHandler = nil }
        let failed = state.withLock { state -> Bool in
            state.reads += 1
            guard !data.isEmpty else {
                state.stdoutOpen = false
                return false
            }
            guard state.accepting else { return false }
            return deliver(state.splitter.feed(data), into: &state)
        }
        if failed { stop() }
        concludeIfDone()
    }

    private func receiveError(_ data: Data) {
        if data.isEmpty { stderrPipe.fileHandleForReading.readabilityHandler = nil }
        state.withLock { state in
            state.reads += 1
            if data.isEmpty {
                state.stderrOpen = false
            } else {
                StandardError.append(data, to: &state.standardError)
            }
        }
        concludeIfDone()
    }

    private func deliver(_ pieces: [LineSplitter.Piece], into state: inout State) -> Bool {
        guard state.accepting else { return false }
        for piece in pieces {
            switch event(from: piece) {
            case let .success(event):
                if let event, case let .line(line) = piece {
                    if case .snapshot = event { state.receivedSnapshot = true }
                    if exceedsQueueBudget(continuation.yield(event), bytes: line.count, state: &state) {
                        state.failure = .thrown(CallboardError.watchBacklog)
                        return true
                    }
                }
            case let .failure(failure):
                state.failure = failure
                return true
            }
        }
        return false
    }

    private func exceedsQueueBudget(
        _ result: AsyncThrowingStream<WatchEvent, Error>.Continuation.YieldResult,
        bytes: Int,
        state: inout State
    ) -> Bool {
        guard isRemote else { return false }
        switch result {
        case .dropped:
            return true
        case .terminated:
            return false
        case let .enqueued(remainingCapacity):
            state.queuedSizes.append(bytes)
            let consumed = state.queuedSizes.count - (CallboardWatch.maxRemoteEvents - remainingCapacity)
            if consumed > 0 { state.queuedSizes.removeFirst(consumed) }
            return state.queuedSizes.reduce(0, +) > CallboardWatch.maxLineBytes
        @unknown default:
            return false
        }
    }

    private func event(from piece: LineSplitter.Piece) -> Result<WatchEvent?, Failure> {
        guard case let .line(line) = piece else {
            return .failure(.thrown(CallboardError.malformedOutput(
                command: Self.name,
                detail: "a line is longer than \(CallboardWatch.maxLineBytes >> 20) MB"
            )))
        }
        do {
            switch try Envelope.reply(WireEvent.self, from: line, command: Self.name) {
            case let .ok(wire):
                return .success(wire.event)
            case let .failed(code, message):
                return .failure(.reported(code: code, message: message))
            case nil:
                return .failure(.thrown(CallboardError.malformedOutput(
                    command: Self.name,
                    detail: "a line is not a callboard envelope"
                )))
            }
        } catch {
            return .failure(.thrown(error))
        }
    }

    private func exited(_ status: Int32) {
        state.withLock {
            $0.exited = true
            $0.exitCode = status
        }
        concludeIfDone()
        Task { await concludeOnceQuiet() }
    }

    private func concludeOnceQuiet() async {
        var reads = state.withLock { $0.reads }
        let deadline = ContinuousClock.now + Self.drainCap
        while ContinuousClock.now < deadline {
            try? await Task.sleep(for: Self.quietPeriod)
            let (concluded, now) = state.withLock { ($0.concluded, $0.reads) }
            if concluded { return }
            if now == reads { break }
            reads = now
        }
        concludeIfDone(force: true)
    }

    private func concludeIfDone(force: Bool = false) {
        let ending = state.withLock { state -> (any Error)? in
            guard !state.concluded, state.exited, force || (!state.stdoutOpen && !state.stderrOpen) else {
                return nil
            }
            _ = deliver(state.splitter.flush(), into: &state)
            state.concluded = true
            return ending(of: state)
        }
        guard let ending else { return }
        stopReading()
        if !recover(ending) { continuation.finish(throwing: ending) }
    }

    private func ending(of state: State) -> any Error {
        switch state.failure {
        case let .thrown(error):
            error
        case let .reported(code, message):
            CallboardError.commandFailed(command: Self.name, exitCode: state.exitCode, code: code, message: message)
        case nil:
            CallboardError.streamEnded(
                exitCode: state.exitCode,
                standardError: StandardError.tail(of: state.standardError)
            )
        }
    }

    private func stopReading() {
        stdoutPipe.fileHandleForReading.readabilityHandler = nil
        stderrPipe.fileHandleForReading.readabilityHandler = nil
        process.terminationHandler = nil
    }
}
