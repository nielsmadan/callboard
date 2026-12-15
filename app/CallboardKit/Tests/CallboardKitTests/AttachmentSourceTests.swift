import CallboardKit
import CryptoKit
import Foundation
import Testing

@Suite("AttachmentSource")
struct AttachmentSourceTests {
    @Test func copiesLocalFilesAndFetchesRemoteFilesAsBytes() async throws {
        try await SSHStub.with { ssh in
            let data = Data([0, 0xFF, 0x10, 0x0A])
            let path = ssh.directory.appending(path: "Mara's $ notes")
            try data.write(to: path)
            let local = AttachmentSource(command: CallboardCommand(executable: URL(filePath: "/unused")))
            let localCopy = ssh.directory.appending(path: "local")
            try await local.copy(from: path.path, size: Int64(data.count), to: localCopy)
            #expect(try Data(contentsOf: localCopy) == data)

            let remote = try AttachmentSource(command: ssh.command(RemoteHost(destination: "studio")))
            let remoteCopy = ssh.directory.appending(path: "remote")
            try await remote.copy(from: path.path, size: Int64(data.count), to: remoteCopy)
            #expect(try Data(contentsOf: remoteCopy) == data)
            let permissions = try FileManager.default
                .attributesOfItem(atPath: remoteCopy.path)[.posixPermissions] as? Int
            #expect(permissions == 0o600)
            #expect(ssh.destinations == ["studio"])
        }
    }

    @Test func anExistingDestinationSurvivesAFailedCopy() async throws {
        try await SSHStub.with { ssh in
            let remote = try AttachmentSource(command: ssh.command(RemoteHost(destination: "studio")))
            let destination = ssh.directory.appending(path: "existing")
            let data = Data("keep this file".utf8)
            try data.write(to: destination)
            let absent = ssh.directory.appending(path: "missing")
            await #expect(throws: POSIXError.self) {
                try await remote.copy(from: absent.path, size: 1, to: destination)
            }
            #expect(try Data(contentsOf: destination) == data)
        }
    }

    @Test func aShortTransferRemovesThePartialFile() async throws {
        try await SSHStub.with { ssh in
            let remote = try AttachmentSource(command: ssh.command(RemoteHost(destination: "studio")))
            let source = ssh.directory.appending(path: "short")
            try Data([0x16]).write(to: source)
            let destination = ssh.directory.appending(path: "download")
            await #expect(throws: CallboardError.attachmentSizeMismatch) {
                try await remote.copy(from: source.path, size: 2, to: destination)
            }
            #expect(!FileManager.default.fileExists(atPath: destination.path))
        }
    }

    @Test func attachmentBytesCanExceedTheJSONResponseLimit() async throws {
        try await SSHStub.with { ssh in
            let remote = try AttachmentSource(command: ssh.command(RemoteHost(destination: "studio")))
            let source = ssh.directory.appending(path: "large")
            let size: Int64 = 65 * 1024 * 1024
            try Data().write(to: source)
            let original = try FileHandle(forWritingTo: source)
            try original.seek(toOffset: UInt64(size - 1))
            try original.write(contentsOf: Data([0x61]))
            try original.close()
            let destination = ssh.directory.appending(path: "download")
            try await remote.copy(from: source.path, size: size, to: destination)
            let copy = try FileHandle(forReadingFrom: destination)
            defer { try? copy.close() }
            #expect(try copy.seekToEnd() == UInt64(size))
            try copy.seek(toOffset: UInt64(size - 1))
            #expect(try copy.read(upToCount: 1) == Data([0x61]))
        }
    }

    @Test func aSameSizeEditIsNotTheOriginalAttachment() async throws {
        try await SSHStub.with { ssh in
            let attachment = Data("release".utf8)
            let digest = SHA256.hash(data: attachment).map { String(format: "%02x", $0) }.joined()
            let originalPath = "/studio/callboard/attachments/" + digest
            let cached = ssh.directory.appending(path: "notes.txt")
            try attachment.write(to: cached)
            let remote = try AttachmentSource(command: ssh.command(RemoteHost(destination: "studio")))
            #expect(remote.matchesStoredContents(cached, path: originalPath, size: Int64(attachment.count)))
            try Data("changed".utf8).write(to: cached)
            #expect(!remote.matchesStoredContents(cached, path: originalPath, size: Int64(attachment.count)))
        }
    }
}
