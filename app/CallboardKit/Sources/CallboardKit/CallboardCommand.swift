import Foundation

public struct CallboardCommand: Sendable, Equatable {
    public let executable: URL
    public let environment: [String: String]
    let host: RemoteHost?

    public init(executable: URL, environment: [String: String] = [:]) {
        self.executable = executable
        self.environment = environment
        host = nil
    }

    public init(
        ssh host: RemoteHost,
        executable: URL = URL(filePath: "/usr/bin/ssh"),
        sshEnvironment: [String: String] = [:]
    ) {
        self.host = host
        self.executable = executable
        environment = sshEnvironment
    }

    func invocation(_ arguments: [String]) -> CommandInvocation {
        guard let host else {
            return CommandInvocation(executable: executable, arguments: arguments, environment: environment)
        }
        return ssh(host, remoteCommand: Self.callboard(on: host, arguments: arguments))
    }

    func attachmentInvocation(_ path: String) -> CommandInvocation? {
        host.map { ssh($0, remoteCommand: Self.shell(#"exec cat -- "$1""#, arguments: [path])) }
    }

    private func ssh(_ host: RemoteHost, remoteCommand: String) -> CommandInvocation {
        CommandInvocation(
            executable: executable,
            arguments: [
                "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
                "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=3",
                "-o", "StdinNull=no", "-o", "ForkAfterAuthentication=no", "-o", "RemoteCommand=none",
                "-o", "ClearAllForwardings=yes", "-o", "ForwardAgent=no", "-o", "ForwardX11=no",
                "-o", "PermitLocalCommand=no", "-o", "SessionType=default", "-o", "Tunnel=no",
                "--", host.destination, remoteCommand
            ],
            environment: environment
        )
    }

    private static func callboard(on host: RemoteHost, arguments: [String]) -> String {
        let execute = #"if [ -f "$candidate" ] && [ -x "$candidate" ]; then exec "$candidate" "$@"; fi;"#
        let locate = if let path = host.callboardPath {
            "candidate=\(remotePath(path)); \(execute)"
        } else {
            [
                #"for candidate in "$HOME/.local/bin/callboard" /opt/homebrew/bin/callboard /usr/local/bin/callboard; do"#,
                execute,
                #"done; if command -v callboard >/dev/null 2>&1; then exec callboard "$@"; fi;"#
            ].joined(separator: " ")
        }
        let missing = quoted("callboard not found on \(host.destination)")
        return shell("\(locate) printf '%s\\n' \(missing) >&2; exit 127", arguments: arguments)
    }

    private static func shell(_ source: String, arguments: [String]) -> String {
        (["exec", "/bin/sh", "-c", quoted(source), "sh"] + arguments.map(quoted)).joined(separator: " ")
    }

    private static func remotePath(_ path: String) -> String {
        if path.hasPrefix("~/") { return "\"$HOME\"\(quoted(String(path.dropFirst())))" }
        return quoted(path.hasPrefix("/") ? path : "./" + path)
    }

    private static func quoted(_ word: String) -> String {
        let escaped = word.unicodeScalars.map { scalar in
            switch scalar {
            case "'", "\\", "!": "'\\\(scalar)'"
            default: String(scalar)
            }
        }.joined()
        return "'" + escaped + "'"
    }
}

struct CommandInvocation: Sendable {
    let executable: URL
    let arguments: [String]
    let environment: [String: String]

    func configure(_ process: Process) {
        process.executableURL = executable
        process.arguments = arguments
        process.environment = ProcessInfo.processInfo.environment.merging(environment) { $1 }
    }
}

public enum Resolution: Sendable, Equatable {
    case found(URL)
    case notFound(searched: [String])
}

public enum ExecutableLocator {
    public static func candidates(home: URL) -> [URL] {
        [
            home.appending(path: ".local/bin/callboard"),
            URL(filePath: "/opt/homebrew/bin/callboard"),
            URL(filePath: "/usr/local/bin/callboard")
        ]
    }

    public static func resolve(override: String?, home: URL, isExecutable: (String) -> Bool) -> Resolution {
        if let override, !override.isEmpty {
            return isExecutable(override) ? .found(URL(filePath: override)) : .notFound(searched: [override])
        }
        let all = candidates(home: home)
        return all.first { isExecutable($0.path) }.map(Resolution.found)
            ?? .notFound(searched: all.map(\.path))
    }

    public static func awaitExecutable(
        every interval: Duration,
        isolation _: isolated (any Actor)? = #isolation,
        resolve: () -> Resolution,
        report: (Resolution) -> Void
    ) async -> URL? {
        while !Task.isCancelled {
            let resolution = resolve()
            report(resolution)
            if case let .found(url) = resolution { return url }
            try? await Task.sleep(for: interval)
        }
        return nil
    }
}
