import CallboardKit
import Foundation

struct SSHStub {
    let directory: URL

    var destinations: [String] {
        let log = directory.appending(path: "destinations")
        let text = (try? String(contentsOf: log, encoding: .utf8)) ?? ""
        return text.split(separator: "\n").map(String.init)
    }

    func command(_ host: RemoteHost, environment: [String: String] = [:]) -> CallboardCommand {
        CallboardCommand(
            ssh: host,
            executable: directory.appending(path: "ssh"),
            sshEnvironment: environment.merging(["STUB_HOME": directory.path]) { _, new in new }
        )
    }

    func install(_ script: String, at path: String) throws {
        let executable = directory.appending(path: path)
        try FileManager.default.createDirectory(
            at: executable.deletingLastPathComponent(),
            withIntermediateDirectories: true
        )
        try ("#!/bin/sh\n" + script + "\n").write(to: executable, atomically: true, encoding: .utf8)
        try FileManager.default.setAttributes([.posixPermissions: 0o755], ofItemAtPath: executable.path)
    }

    static func with<Result>(shell: String = "/bin/sh", _ body: (SSHStub) async throws -> Result) async throws
        -> Result {
        let directory = FileManager.default.temporaryDirectory.appending(path: "callboard-ssh-\(UUID().uuidString)")
        let stub = SSHStub(directory: directory)
        defer { try? FileManager.default.removeItem(at: directory) }
        try stub.install("""
        while [ "$#" -gt 0 ] && [ "$1" != "--" ]; do shift; done
        [ "$#" = 3 ] || exit 99
        export HOME="$STUB_HOME"
        export PATH="$HOME/bin:/usr/bin:/bin"
        cd "$HOME" || exit 99
        printf '%s\\n' "$2" >> destinations
        exec \(shell) -f -c "$3"
        """, at: "ssh")
        return try await body(stub)
    }
}
