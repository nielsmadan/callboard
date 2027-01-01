import CryptoKit
import Foundation

public struct AttachmentCache: Sendable {
    private let root: URL

    public init(root: URL) {
        self.root = root
    }

    public func copy(of attachment: AttachmentInfo, from source: AttachmentSource) async throws -> URL {
        let folder = machineFolder(for: attachment, from: source)
        let staged = folder.appending(path: ".\(UUID().uuidString).tmp")
        defer { try? FileManager.default.removeItem(at: staged) }
        var isStaged = false
        var number = 0
        while true {
            number += 1
            let copy = Self.location(number, of: attachment, in: folder)
            if Self.isOccupied(copy) {
                if Self.isReusable(copy, attachment, from: source) { return copy }
                continue
            }
            if !isStaged {
                try FileManager.default.createDirectory(at: folder, withIntermediateDirectories: true)
                try await Self.stage(attachment, from: source, at: staged)
                isStaged = true
            }
            if try Self.publish(staged, at: copy) || Self.isReusable(copy, attachment, from: source) { return copy }
        }
    }

    private func machineFolder(for attachment: AttachmentInfo, from source: AttachmentSource) -> URL {
        guard let destination = source.remoteDestination else { return root }
        let identity = "\(destination)\u{0000}\(attachment.path)"
        let digest = SHA256.hash(data: Data(identity.utf8)).map { String(format: "%02x", $0) }.joined()
        return root.appending(path: "ssh-\(digest)", directoryHint: .isDirectory)
    }

    private static func location(_ number: Int, of attachment: AttachmentInfo, in folder: URL) -> URL {
        let name = AttachmentNaming.safeFilename(attachment.id, fallback: "attachment")
        return folder
            .appending(path: number == 1 ? name : "\(name)-\(number)", directoryHint: .isDirectory)
            .appending(path: AttachmentNaming.filename(of: attachment), directoryHint: .notDirectory)
    }

    private static func isReusable(_ copy: URL, _ attachment: AttachmentInfo, from source: AttachmentSource) -> Bool {
        isReadOnly(copy)
            && AttachmentQuarantine.isMarked(copy)
            && source.matchesStoredContents(copy, path: attachment.path, size: attachment.size)
    }

    private static func isReadOnly(_ file: URL) -> Bool {
        let attributes = try? FileManager.default.attributesOfItem(atPath: file.path)
        return (attributes?[.posixPermissions] as? Int).map { $0 & 0o222 == 0 } ?? false
    }

    private static func isOccupied(_ file: URL) -> Bool {
        (try? FileManager.default.attributesOfItem(atPath: file.path)) != nil
    }

    private static func stage(
        _ attachment: AttachmentInfo, from source: AttachmentSource, at staged: URL
    ) async throws {
        let isLocal = source.remoteDestination == nil
        // Changing the mode of a copied symbolic link would change the original.
        let path = isLocal ? URL(filePath: attachment.path).resolvingSymlinksInPath().path : attachment.path
        try await source.copy(from: path, size: attachment.size, to: staged)
        let manager = FileManager.default
        try manager.setAttributes([.posixPermissions: 0o600], ofItemAtPath: staged.path)
        try AttachmentQuarantine.mark(staged)
        try manager.setAttributes([.posixPermissions: 0o400], ofItemAtPath: staged.path)
    }

    private static func publish(_ staged: URL, at copy: URL) throws -> Bool {
        try FileManager.default.createDirectory(
            at: copy.deletingLastPathComponent(), withIntermediateDirectories: true
        )
        if renamex_np(staged.path, copy.path, UInt32(RENAME_EXCL)) == 0 { return true }
        guard errno == EEXIST else { throw POSIXError(POSIXErrorCode(rawValue: errno) ?? .EIO) }
        return false
    }
}
