public struct GroupJoining: Equatable, Sendable {
    public enum Access: String, Sendable {
        case open
        case closed
        case unknown

        init(_ isOpen: Bool?) {
            self = isOpen.map { $0 ? .open : .closed } ?? .unknown
        }
    }

    public let local: Access
    public let pairedMachines: Access

    public var overall: Access {
        let scopes = [local, pairedMachines]
        if scopes.contains(.open) { return .open }
        return scopes.contains(.unknown) ? .unknown : .closed
    }

    public var label: String {
        "Local joining: \(local.rawValue), paired machines: \(pairedMachines.rawValue)"
    }
}
