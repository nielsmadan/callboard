import Foundation

public struct RemoteHost: Codable, Equatable, Identifiable, Sendable {
    public let destination: String
    public let callboardPath: String?

    public var id: String { destination }

    public init(destination: String, callboardPath: String? = nil) throws {
        guard Self.valid(destination) else { throw Invalid.destination }
        if let callboardPath, callboardPath.unicodeScalars.contains(where: CharacterSet.controlCharacters.contains) {
            throw Invalid.path
        }
        self.destination = destination
        self.callboardPath = callboardPath.flatMap { $0.isEmpty ? nil : $0 }
    }

    public init(from decoder: any Decoder) throws {
        let fields = try decoder.container(keyedBy: CodingKeys.self)
        try self.init(
            destination: fields.decode(String.self, forKey: .destination),
            callboardPath: fields.decodeIfPresent(String.self, forKey: .callboardPath)
        )
    }

    fileprivate static func valid(_ destination: String) -> Bool {
        let separators = CharacterSet.whitespacesAndNewlines.union(.controlCharacters)
        guard !destination.hasPrefix("-"), !destination.contains("|"),
              !destination.unicodeScalars.contains(where: separators.contains)
        else { return false }
        if destination.hasPrefix("ssh://") {
            guard let uri = URLComponents(string: destination), let host = uri.host else { return false }
            return !host.isEmpty && !host.hasPrefix("-") && uri.user?.isEmpty != true && uri.password == nil
                && (uri.path.isEmpty || uri.path == "/") && uri.query == nil && uri.fragment == nil
                && (uri.port.map { (1 ... 65535).contains($0) } ?? true)
        }
        let parts = destination.split(separator: "@", omittingEmptySubsequences: false)
        return !parts.contains(where: \.isEmpty) && parts.last?.hasPrefix("-") == false
    }

    private enum CodingKeys: String, CodingKey {
        case destination, callboardPath
    }

    private enum Invalid: LocalizedError {
        case destination, path

        var errorDescription: String? {
            switch self {
            case .destination: "Enter an SSH host or alias, such as studio or alex@studio."
            case .path: "The callboard path contains a control character."
            }
        }
    }
}

public enum MachineChoice: RawRepresentable, Hashable, Sendable {
    case local
    case host(String)
    case all

    public init?(rawValue: String) {
        switch rawValue {
        case "local": self = .local
        case "all": self = .all
        default:
            let destination = String(rawValue.dropFirst("host:".count))
            guard rawValue.hasPrefix("host:"), RemoteHost.valid(destination) else { return nil }
            self = .host(destination)
        }
    }

    public var rawValue: String {
        switch self {
        case .local: "local"
        case let .host(destination): "host:\(destination)"
        case .all: "all"
        }
    }

    public var title: String {
        switch self {
        case .local: "This Mac"
        case let .host(destination): destination
        case .all: "All machines"
        }
    }
}

public struct MachineSettings: Equatable, Sendable {
    public let hosts: [RemoteHost]
    public let choice: MachineChoice

    public init(hosts: [RemoteHost], choice: MachineChoice) {
        var seen = Set<String>()
        self.hosts = hosts.filter { seen.insert($0.id).inserted }
        if case let .host(destination) = choice, !seen.contains(destination) {
            self.choice = .local
        } else {
            self.choice = choice
        }
    }

    public init(savedHosts: Data?, savedChoice: String?) {
        let entries = savedHosts.flatMap { try? JSONDecoder().decode([SavedHost].self, from: $0) }
        self.init(
            hosts: entries?.compactMap(\.host) ?? [],
            choice: savedChoice.flatMap(MachineChoice.init(rawValue:)) ?? .local
        )
    }

    public var includesLocal: Bool {
        switch choice {
        case .local, .all: true
        case .host: false
        }
    }

    public var selectedHosts: [RemoteHost] {
        switch choice {
        case .local: []
        case let .host(destination): hosts.filter { $0.id == destination }
        case .all: hosts
        }
    }

    public func updating(_ host: RemoteHost, replacing previous: String?) throws -> MachineSettings {
        guard !hosts.contains(where: { $0.id == host.id && $0.id != previous }) else { throw DuplicateHost() }
        var next = hosts
        if let index = hosts.firstIndex(where: { $0.id == previous }) {
            next[index] = host
        } else {
            next.append(host)
        }
        let selection = previous.map { choice == .host($0) } == true ? .host(host.id) : choice
        return MachineSettings(hosts: next, choice: selection)
    }

    private struct DuplicateHost: LocalizedError {
        var errorDescription: String? { "That SSH destination is already listed." }
    }

    private struct SavedHost: Decodable {
        let host: RemoteHost?

        init(from decoder: any Decoder) {
            host = try? RemoteHost(from: decoder)
        }
    }
}
