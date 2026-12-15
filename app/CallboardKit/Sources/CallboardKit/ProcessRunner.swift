import Foundation
import Synchronization

struct ProcessOutput: Sendable, Equatable {
    let stdout: Data
    let bytesWritten: Int64
    let stderr: Data
    let exitCode: Int32
    let diedBySignal: Bool
}

enum ProcessRunner {
    static let maxStdoutBytes = 64 * 1024 * 1024
    static let killGrace = Duration.seconds(1)

    enum Output: Sendable {
        case capture
        case file(FileHandle, size: Int64)
    }

    static func run(
        _ invocation: CommandInvocation,
        name: String,
        timeout: Duration,
        output: Output = .capture
    ) async throws -> ProcessOutput {
        let execution = Execution(invocation: invocation, name: name, output: output)
        let watchdog = Task {
            var deadline = ContinuousClock.now + timeout
            while !Task.isCancelled {
                try await Task.sleep(until: deadline, clock: .continuous)
                guard let activity = execution.lastWrite, activity + timeout > .now else {
                    execution.fail(CallboardError.timedOut(command: name))
                    return
                }
                deadline = activity + timeout
            }
        }
        defer { watchdog.cancel() }
        return try await withTaskCancellationHandler {
            try await withCheckedThrowingContinuation { continuation in
                execution.start(continuation)
            }
        } onCancel: {
            execution.fail(CancellationError())
        }
    }
}

private final class Execution: Sendable {
    private struct State {
        var stdout = Data()
        var bytesWritten: Int64 = 0
        var lastWrite: ContinuousClock.Instant?
        var stderr = Data()
        var stdoutOpen = true
        var stderrOpen = true
        var running = true
        var exitCode: Int32 = 0
        var diedBySignal = false
        var failure: (any Error)?
        var continuation: CheckedContinuation<ProcessOutput, any Error>?
        var launched = false
    }

    private let state = Mutex(State())
    private let process = Process()
    private let stdoutPipe = Pipe()
    private let stderrPipe = Pipe()
    private let name: String
    private let output: ProcessRunner.Output

    init(invocation: CommandInvocation, name: String, output: ProcessRunner.Output) {
        self.name = name
        self.output = output
        invocation.configure(process)
        process.standardInput = FileHandle.nullDevice
        process.standardOutput = stdoutPipe
        process.standardError = stderrPipe
    }

    var lastWrite: ContinuousClock.Instant? {
        state.withLock(\.lastWrite)
    }

    func start(_ continuation: CheckedContinuation<ProcessOutput, any Error>) {
        let pending = state.withLock { state -> (any Error)? in
            state.continuation = continuation
            return state.failure
        }
        if let pending {
            conclude(.failure(pending))
            return
        }
        process.terminationHandler = { [self] finished in
            terminated(finished.terminationStatus, bySignal: finished.terminationReason == .uncaughtSignal)
        }
        stdoutPipe.fileHandleForReading.readabilityHandler = { [self] handle in
            receive(handle.availableData, isStdout: true)
        }
        stderrPipe.fileHandleForReading.readabilityHandler = { [self] handle in
            receive(handle.availableData, isStdout: false)
        }
        do {
            try process.run()
        } catch {
            stopReading()
            conclude(.failure(CallboardError.launching(process.executableURL, failedWith: error)))
            return
        }
        let failedWhileLaunching = state.withLock { state -> Bool in
            state.launched = true
            return state.failure != nil
        }
        if failedWhileLaunching { stopProcess() }
    }

    func fail(_ error: any Error) {
        let shouldStop = state.withLock { state -> Bool in
            guard state.failure == nil else { return false }
            state.failure = error
            return state.launched && state.running
        }
        stopReading()
        if shouldStop {
            stopProcess()
        } else {
            finishIfDone()
        }
    }

    private func stopProcess() {
        process.terminate()
        let pid = process.processIdentifier
        Task {
            try? await Task.sleep(for: ProcessRunner.killGrace)
            if state.withLock({ $0.running }) { kill(pid, SIGKILL) }
        }
    }

    private func receive(_ data: Data, isStdout: Bool) {
        let failure = state.withLock { state -> (any Error)? in
            guard state.failure == nil else { return nil }
            if data.isEmpty {
                if isStdout { state.stdoutOpen = false } else { state.stderrOpen = false }
                return nil
            }
            if isStdout { return receiveStdout(data, into: &state) }
            StandardError.append(data, to: &state.stderr)
            return nil
        }
        if data.isEmpty { (isStdout ? stdoutPipe : stderrPipe).fileHandleForReading.readabilityHandler = nil }
        if let failure { fail(failure) }
        finishIfDone()
    }

    private func receiveStdout(_ data: Data, into state: inout State) -> (any Error)? {
        switch output {
        case .capture:
            guard data.count <= ProcessRunner.maxStdoutBytes - state.stdout.count else {
                return CallboardError.malformedOutput(
                    command: name, detail: "stdout is larger than \(ProcessRunner.maxStdoutBytes >> 20) MB"
                )
            }
            state.stdout.append(data)
        case let .file(file, size):
            guard Int64(data.count) <= size - state.bytesWritten else { return CallboardError.attachmentSizeMismatch }
            do {
                try file.write(contentsOf: data)
            } catch {
                return error
            }
            state.bytesWritten += Int64(data.count)
            state.lastWrite = .now
        }
        return nil
    }

    private func terminated(_ status: Int32, bySignal: Bool) {
        state.withLock {
            $0.running = false
            $0.exitCode = status
            $0.diedBySignal = bySignal
        }
        finishIfDone()
    }

    private func finishIfDone() {
        let outcome = state.withLock { state -> Result<ProcessOutput, any Error>? in
            guard !state.running, state.failure != nil || (!state.stdoutOpen && !state.stderrOpen) else {
                return nil
            }
            if let failure = state.failure { return .failure(failure) }
            return .success(ProcessOutput(
                stdout: state.stdout,
                bytesWritten: state.bytesWritten,
                stderr: state.stderr,
                exitCode: state.exitCode,
                diedBySignal: state.diedBySignal
            ))
        }
        guard let outcome else { return }
        stopReading()
        conclude(outcome)
    }

    private func conclude(_ outcome: Result<ProcessOutput, any Error>) {
        let continuation = state.withLock { state -> CheckedContinuation<ProcessOutput, any Error>? in
            defer { state.continuation = nil }
            return state.continuation
        }
        continuation?.resume(with: outcome)
    }

    private func stopReading() {
        for pipe in [stdoutPipe, stderrPipe] {
            pipe.fileHandleForReading.readabilityHandler = nil
        }
    }
}

enum StandardError {
    static let maxBytes = 64 * 1024

    static func append(_ data: Data, to buffer: inout Data) {
        buffer.append(data)
        if buffer.count > maxBytes { buffer = Data(buffer.suffix(maxBytes)) }
    }

    static func tail(of buffer: Data) -> String {
        // swiftlint:disable:next optional_data_string_conversion
        let text = String(decoding: buffer, as: UTF8.self).trimmingCharacters(in: .whitespacesAndNewlines)
        return String(text.suffix(500))
    }
}

extension CallboardError {
    static func launching(_ executable: URL?, failedWith error: any Error) -> CallboardError {
        let path = executable?.path ?? ""
        let code = (error as NSError).code
        if code == NSFileNoSuchFileError || code == NSFileReadNoSuchFileError {
            return .executableNotFound(searched: [path])
        }
        return .launchFailed(path: path, reason: error.localizedDescription)
    }
}
