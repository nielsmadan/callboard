import Foundation

public struct ViewMark: Codable, Sendable, Equatable {
    public let firstSeq: Int64?
    public let messages: Int
}

@MainActor public protocol ViewTracker: AnyObject {
    func begin(store: String, snapshot: [ConversationSummary], otherConversations: Bool)
    func newCount(for conversation: ConversationSummary) -> Int
    func markViewed(_ conversation: ConversationSummary)
}

@MainActor public final class LocalViewTracker: ViewTracker {
    private struct Saved: Codable {
        var marks: [String: [String: ViewMark]] = [:]
        var baselines: Set<String> = []
    }

    private let defaults: UserDefaults
    private let key: String
    private var saved: Saved
    private var store: String?

    public init(defaults: UserDefaults, key: String = "viewMarks") {
        self.defaults = defaults
        self.key = key
        saved = defaults.data(forKey: key).flatMap { try? JSONDecoder().decode(Saved.self, from: $0) } ?? Saved()
    }

    public convenience init(defaults: UserDefaults, command: CallboardCommand) {
        let key = command.host.map { "viewMarks.host.\($0.destination)" } ?? "viewMarks"
        self.init(defaults: defaults, key: key)
    }

    public func begin(store: String, snapshot: [ConversationSummary], otherConversations: Bool = false) {
        self.store = store
        guard !saved.baselines.contains(store), otherConversations || !snapshot.isEmpty else { return }
        saved.baselines.insert(store)
        saved.marks[store, default: [:]].merge(snapshot.map { ($0.id, Self.mark(of: $0)) }) { $1 }
        persist()
    }

    public func newCount(for conversation: ConversationSummary) -> Int {
        guard let store else { return 0 }
        return Self.newCount(
            for: conversation,
            mark: Self.mark(for: conversation, in: saved.marks[store] ?? [:]),
            hasBaseline: saved.baselines.contains(store)
        )
    }

    public func markViewed(_ conversation: ConversationSummary) {
        guard let store else { return }
        var marks = saved.marks[store] ?? [:]
        conversation.formerIds.forEach { marks[$0] = nil }
        marks[conversation.id] = Self.mark(of: conversation)
        saved.marks[store] = marks
        persist()
    }

    private static func mark(for conversation: ConversationSummary, in marks: [String: ViewMark]) -> ViewMark? {
        let candidates = ([conversation.id] + conversation.formerIds).compactMap { marks[$0] }
        let matching = candidates.filter { $0.firstSeq == conversation.firstSeq }
        return matching.max { $0.messages < $1.messages } ?? candidates.first
    }

    static func newCount(for conversation: ConversationSummary, mark: ViewMark?, hasBaseline: Bool) -> Int {
        let messages = max(0, conversation.messages)
        guard let mark else { return hasBaseline ? messages : 0 }
        guard mark.firstSeq == conversation.firstSeq else { return messages }
        return max(0, messages - max(0, mark.messages))
    }

    private static func mark(of conversation: ConversationSummary) -> ViewMark {
        ViewMark(firstSeq: conversation.firstSeq, messages: max(0, conversation.messages))
    }

    private func persist() {
        guard let data = try? JSONEncoder().encode(saved) else { return }
        defaults.set(data, forKey: key)
    }
}
