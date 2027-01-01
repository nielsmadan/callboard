import CallboardKit
import CryptoKit
import Foundation
import Testing

@Suite("AttachmentCache")
struct AttachmentCacheTests {
    @Test(arguments: Machine.allCases)
    func openingMakesAReadOnlyQuarantinedCopy(on machine: Machine) async throws {
        try await CacheFixture.with(machine) { fixture in
            let copy = try await fixture.open()
            #expect(try fixture.contents(of: copy) == "release")
            #expect(try fixture.mode(of: copy) == 0o400)
            #expect(try fixture.isQuarantined(copy))
            #expect(copy.lastPathComponent == "notes.txt")
            #expect(try fixture.files().count == 1)
        }
    }

    @Test(arguments: Machine.allCases)
    func anUnchangedCopyIsReused(on machine: Machine) async throws {
        try await CacheFixture.with(machine) { fixture in
            let copy = try await fixture.open()
            try FileManager.default.removeItem(at: fixture.original)
            #expect(try await fixture.open() == copy)
            #expect(try fixture.files().count == 1)
        }
    }

    @Test(arguments: Machine.allCases)
    func aSameSizeEditIsKeptAndTheOriginalOpensElsewhere(on machine: Machine) async throws {
        try await CacheFixture.with(machine) { fixture in
            let edited = try await fixture.open()
            try fixture.replace(edited, with: "changed")
            let reopened = try await fixture.open()
            #expect(try fixture.contents(of: edited) == "changed")
            #expect(try fixture.contents(of: reopened) == "release")
            #expect(reopened.lastPathComponent == "notes.txt")
            try FileManager.default.removeItem(at: fixture.original)
            #expect(try await fixture.open() == reopened)
        }
    }

    @Test(arguments: Machine.allCases)
    func aCopyThatCannotBeVerifiedIsKept(on machine: Machine) async throws {
        try await CacheFixture.with(machine, storedName: "not-a-digest") { fixture in
            let first = try await fixture.open()
            let inode = try fixture.inode(of: first)
            let second = try await fixture.open()
            #expect(second != first)
            #expect(try fixture.inode(of: first) == inode)
            #expect(try fixture.contents(of: second) == "release")
        }
    }

    @Test(arguments: Machine.allCases)
    func aWritableCopyIsLeftAlone(on machine: Machine) async throws {
        try await CacheFixture.with(machine) { fixture in
            let copy = try await fixture.open()
            try fixture.replace(copy, with: "release")
            try FileManager.default.setAttributes([.posixPermissions: 0o644], ofItemAtPath: copy.path)
            try AttachmentQuarantine.mark(copy)
            let reopened = try await fixture.open()
            #expect(try fixture.mode(of: copy) == 0o644)
            #expect(try fixture.mode(of: reopened) == 0o400)
            #expect(try await fixture.open() == reopened)
        }
    }

    @Test(arguments: Machine.allCases)
    func aCopyWithoutQuarantineIsLeftAlone(on machine: Machine) async throws {
        try await CacheFixture.with(machine) { fixture in
            let copy = try await fixture.open()
            try fixture.replace(copy, with: "release")
            try FileManager.default.setAttributes([.posixPermissions: 0o400], ofItemAtPath: copy.path)
            let reopened = try await fixture.open()
            #expect(reopened != copy)
            #expect(try !fixture.isQuarantined(copy))
            #expect(try fixture.isQuarantined(reopened))
        }
    }

    @Test(arguments: Machine.allCases)
    func occupiedLocationsAreSkipped(on machine: Machine) async throws {
        try await CacheFixture.with(machine) { fixture in
            let first = try await fixture.open()
            try fixture.replace(first, with: "changed")
            let second = try await fixture.open()
            try FileManager.default.removeItem(at: second)
            try FileManager.default.createSymbolicLink(atPath: second.path, withDestinationPath: "missing")
            let third = try await fixture.open()
            #expect(Set([first, second, third]).count == 3)
            #expect(try fixture.contents(of: third) == "release")
            #expect(try FileManager.default.destinationOfSymbolicLink(atPath: second.path) == "missing")
        }
    }

    @Test(arguments: Machine.allCases)
    func concurrentOpensShareOneCopy(on machine: Machine) async throws {
        try await CacheFixture.with(machine) { fixture in
            let copies = try await fixture.openConcurrently(8)
            #expect(Set(copies).count == 1)
            #expect(try fixture.files().count == 1)
        }
    }

    @Test(arguments: Machine.allCases)
    func concurrentOpensThatCannotBeVerifiedGetTheirOwnCopies(on machine: Machine) async throws {
        try await CacheFixture.with(machine, storedName: "not-a-digest") { fixture in
            let copies = try await fixture.openConcurrently(8)
            #expect(Set(copies).count == 8)
            #expect(try copies.allSatisfy { try fixture.contents(of: $0) == "release" })
            #expect(try fixture.files().count == 8)
        }
    }

    @Test(arguments: Machine.allCases)
    func aFailedCopyLeavesTheEditedFileAndNothingElse(on machine: Machine) async throws {
        try await CacheFixture.with(machine) { fixture in
            let edited = try await fixture.open()
            try fixture.replace(edited, with: "changed")
            try FileManager.default.removeItem(at: fixture.original)
            await #expect(throws: (any Error).self) { try await fixture.open() }
            #expect(try fixture.contents(of: edited) == "changed")
            #expect(try fixture.files().count == 1)
        }
    }

    @Test func eachHostHasItsOwnCopy() async throws {
        try await CacheFixture.with(.remote) { fixture in
            let studio = try await fixture.open()
            let laptop = try await fixture.open(from: fixture.source(.remote, host: "laptop"))
            let local = try await fixture.open(from: fixture.source(.local))
            #expect(Set([studio, laptop, local]).count == 3)
        }
    }

    @Test func aLinkedOriginalKeepsItsPermissions() async throws {
        try await CacheFixture.with(.local) { fixture in
            let target = fixture.original.deletingLastPathComponent().appending(path: "target")
            try FileManager.default.moveItem(at: fixture.original, to: target)
            try FileManager.default.setAttributes([.posixPermissions: 0o640], ofItemAtPath: target.path)
            try FileManager.default.createSymbolicLink(at: fixture.original, withDestinationURL: target)
            let copy = try await fixture.open()
            #expect(try fixture.mode(of: target) == 0o640)
            #expect(try fixture.mode(of: copy) == 0o400)
        }
    }
}

enum Machine: CaseIterable {
    case local, remote
}

private struct CacheFixture {
    let ssh: SSHStub
    let machine: Machine
    let original: URL

    static func with(
        _ machine: Machine,
        storedName: String? = nil,
        _ body: (CacheFixture) async throws -> Void
    ) async throws {
        try await SSHStub.with { ssh in
            let data = Data("release".utf8)
            let digest = SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined()
            let original = ssh.directory.appending(path: storedName ?? digest)
            try data.write(to: original)
            try FileManager.default.setAttributes([.posixPermissions: 0o400], ofItemAtPath: original.path)
            try await body(CacheFixture(ssh: ssh, machine: machine, original: original))
        }
    }

    private var root: URL { ssh.directory.appending(path: "cache", directoryHint: .isDirectory) }

    func source(_ machine: Machine, host: String = "studio") throws -> AttachmentSource {
        switch machine {
        case .local: AttachmentSource(command: CallboardCommand(executable: URL(filePath: "/unused")))
        case .remote: try AttachmentSource(command: ssh.command(RemoteHost(destination: host)))
        }
    }

    func open(from source: AttachmentSource? = nil) async throws -> URL {
        let json = try JSONSerialization.data(withJSONObject: [
            "id": "at_1", "filename": "notes.txt", "mediaType": "text/plain", "size": 7, "path": original.path
        ])
        let attachment = try JSONDecoder().decode(AttachmentInfo.self, from: json)
        return try await AttachmentCache(root: root).copy(of: attachment, from: source ?? self.source(machine))
    }

    func openConcurrently(_ count: Int) async throws -> [URL] {
        try await withThrowingTaskGroup(of: URL.self) { group in
            for _ in 0 ..< count { group.addTask { try await open() } }
            return try await group.reduce(into: []) { $0.append($1) }
        }
    }

    func replace(_ copy: URL, with text: String) throws {
        try Data(text.utf8).write(to: copy, options: .atomic)
    }

    func contents(of file: URL) throws -> String {
        try String(contentsOf: file, encoding: .utf8)
    }

    func mode(of file: URL) throws -> Int? {
        try FileManager.default.attributesOfItem(atPath: file.path)[.posixPermissions] as? Int
    }

    func isQuarantined(_ file: URL) throws -> Bool {
        try URL(filePath: file.path).resourceValues(forKeys: [.quarantinePropertiesKey]).quarantineProperties != nil
    }

    func inode(of file: URL) throws -> Int? {
        try FileManager.default.attributesOfItem(atPath: file.path)[.systemFileNumber] as? Int
    }

    func files() throws -> [String] {
        try FileManager.default.subpathsOfDirectory(atPath: root.path).filter { path in
            var isDirectory: ObjCBool = false
            FileManager.default.fileExists(atPath: root.appending(path: path).path, isDirectory: &isDirectory)
            return !isDirectory.boolValue
        }
    }
}
