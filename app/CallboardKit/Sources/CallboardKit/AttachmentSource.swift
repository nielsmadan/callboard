import CryptoKit
import Foundation

public struct AttachmentSource: Sendable {
    private let command: CallboardCommand

    public init(command: CallboardCommand) {
        self.command = command
    }

    public var remoteDestination: String? { command.host?.destination }

    public func matchesStoredContents(_ cached: URL, path: String, size: Int64) -> Bool {
        let hex = CharacterSet(charactersIn: "0123456789abcdef")
        let expected = URL(filePath: path).lastPathComponent
        guard expected.utf8.count == 64, expected.unicodeScalars.allSatisfy(hex.contains),
              let attributes = try? cached.resourceValues(forKeys: [
                  .fileSizeKey,
                  .isRegularFileKey,
                  .isSymbolicLinkKey
              ]),
              attributes.fileSize == Int(exactly: size),
              attributes.isRegularFile == true, attributes.isSymbolicLink == false,
              let file = try? FileHandle(forReadingFrom: cached)
        else { return false }
        defer { try? file.close() }
        do {
            var digest = SHA256()
            while let data = try file.read(upToCount: 64 * 1024), !data.isEmpty {
                digest.update(data: data)
            }
            return digest.finalize().map { String(format: "%02x", $0) }.joined() == expected
        } catch {
            return false
        }
    }

    public func copy(from path: String, size: Int64, to destination: URL) async throws {
        try Task.checkCancellation()
        guard let invocation = command.attachmentInvocation(path) else {
            try FileManager.default.copyItem(at: URL(filePath: path), to: destination)
            return
        }
        guard path.hasPrefix("/"), !path.utf8.contains(0) else {
            throw CocoaError(.fileReadInvalidFileName, userInfo: [NSFilePathErrorKey: path])
        }
        guard size >= 0 else { throw CallboardError.attachmentSizeMismatch }
        let descriptor = open(destination.path, O_WRONLY | O_CREAT | O_EXCL, 0o600)
        guard descriptor >= 0 else { throw POSIXError(POSIXErrorCode(rawValue: errno) ?? .EIO) }
        let file = FileHandle(fileDescriptor: descriptor, closeOnDealloc: true)
        do {
            try await download(invocation, to: file, size: size)
            try file.close()
        } catch {
            try? file.close()
            try? FileManager.default.removeItem(at: destination)
            throw error
        }
    }

    private func download(_ invocation: CommandInvocation, to file: FileHandle, size: Int64) async throws {
        let name = "fetch attachment"
        let output = try await ProcessRunner.run(
            invocation,
            name: name,
            timeout: .seconds(35),
            output: .file(file, size: size)
        )
        guard output.exitCode == 0 else {
            throw CallboardError.commandFailed(
                command: name, exitCode: output.exitCode, code: nil, message: output.standardErrorTail
            )
        }
        guard output.bytesWritten == size else { throw CallboardError.attachmentSizeMismatch }
        try Task.checkCancellation()
    }
}
