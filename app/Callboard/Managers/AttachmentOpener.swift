import AppKit
import CallboardKit
import CoreServices
import CryptoKit

enum AttachmentOpener {
    private nonisolated static let cacheFolder = "com.nielsmadan.Callboard/attachments"

    static func open(_ attachment: AttachmentInfo, from source: AttachmentSource) {
        Task {
            do {
                let copy = try await Task.detached { try await cachedCopy(of: attachment, from: source) }.value
                if OpenPolicy.isSafeToOpen(filename: copy.lastPathComponent) {
                    NSWorkspace.shared.open(copy)
                } else {
                    NSWorkspace.shared.activateFileViewerSelecting([copy])
                }
            } catch {
                report(error, for: attachment)
            }
        }
    }

    static func saveAs(_ attachment: AttachmentInfo, from source: AttachmentSource) {
        let panel = NSSavePanel()
        panel.nameFieldStringValue = filename(of: attachment)
        panel.begin { response in
            guard response == .OK, let destination = panel.url else { return }
            Task {
                do {
                    try await Task.detached {
                        try await replace(destination, withCopyOf: attachment, from: source)
                    }.value
                } catch {
                    report(error, for: attachment)
                }
            }
        }
    }

    nonisolated static func filename(of attachment: AttachmentInfo) -> String {
        let fallback = AttachmentNaming.safeFilename(attachment.id, fallback: "attachment")
        return AttachmentNaming.safeFilename(attachment.filename, fallback: fallback)
    }

    private nonisolated static func cachedCopy(
        of attachment: AttachmentInfo,
        from source: AttachmentSource
    ) async throws
        -> URL {
        let caches = try FileManager.default.url(
            for: .cachesDirectory,
            in: .userDomainMask,
            appropriateFor: nil,
            create: true
        )
        let root = caches.appending(path: cacheFolder, directoryHint: .isDirectory)
        let machineFolder = source.remoteDestination.map { destination in
            let identity = "\(destination)\u{0000}\(attachment.path)"
            let digest = SHA256.hash(data: Data(identity.utf8)).map { String(format: "%02x", $0) }.joined()
            return root.appending(path: "ssh-\(digest)", directoryHint: .isDirectory)
        } ?? root
        let folder = machineFolder.appending(
            path: AttachmentNaming.safeFilename(attachment.id, fallback: "attachment"), directoryHint: .isDirectory
        )
        try FileManager.default.createDirectory(at: folder, withIntermediateDirectories: true)
        let destination = folder.appending(path: filename(of: attachment), directoryHint: .notDirectory)
        if source.remoteDestination != nil,
           source.matchesStoredContents(destination, path: attachment.path, size: attachment.size) {
            try quarantine(destination)
            return destination
        }
        try await replace(destination, withCopyOf: attachment, from: source)
        if source.remoteDestination == nil { try quarantine(destination) }
        return destination
    }

    private nonisolated static func quarantine(_ file: URL) throws {
        var values = URLResourceValues()
        values.quarantineProperties = [kLSQuarantineTypeKey as String: kLSQuarantineTypeOtherDownload as String]
        var quarantined = file
        try quarantined.setResourceValues(values)
    }

    private nonisolated static func replace(
        _ destination: URL, withCopyOf attachment: AttachmentInfo, from source: AttachmentSource
    ) async throws {
        let manager = FileManager.default
        let staged = destination.deletingLastPathComponent().appending(path: ".\(UUID().uuidString).tmp")
        do {
            try await source.copy(from: attachment.path, size: attachment.size, to: staged)
            if source.remoteDestination != nil {
                try quarantine(staged)
                guard rename(staged.path, destination.path) == 0 else {
                    throw POSIXError(POSIXErrorCode(rawValue: errno) ?? .EIO)
                }
                return
            }
            try manager.setAttributes([.posixPermissions: 0o644], ofItemAtPath: staged.path)
            if manager.fileExists(atPath: destination.path) {
                _ = try manager.replaceItemAt(destination, withItemAt: staged)
            } else {
                try manager.moveItem(at: staged, to: destination)
            }
        } catch {
            try? manager.removeItem(at: staged)
            throw error
        }
    }

    private static func report(_ error: any Error, for attachment: AttachmentInfo) {
        LogManager.log(.error, .ui, "attachment \(attachment.id) could not be copied: \(error.localizedDescription)")
        NSAlert(error: error).runModal()
    }
}
