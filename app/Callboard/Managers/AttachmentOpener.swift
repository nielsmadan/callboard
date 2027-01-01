import AppKit
import CallboardKit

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
        panel.nameFieldStringValue = AttachmentNaming.filename(of: attachment)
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
        return try await AttachmentCache(root: root).copy(of: attachment, from: source)
    }

    private nonisolated static func replace(
        _ destination: URL, withCopyOf attachment: AttachmentInfo, from source: AttachmentSource
    ) async throws {
        let manager = FileManager.default
        let staged = destination.deletingLastPathComponent().appending(path: ".\(UUID().uuidString).tmp")
        do {
            try await source.copy(from: attachment.path, size: attachment.size, to: staged)
            if source.remoteDestination != nil {
                try AttachmentQuarantine.mark(staged)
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
