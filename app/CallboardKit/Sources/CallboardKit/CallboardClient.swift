import Foundation

public protocol CallboardReading: Sendable {
    func history(conversationId: String, before: Int64?, limit: Int) async throws -> HistoryPage
    func messages(conversationId: String, before: Int64?, limit: Int) async throws -> MessagePage
    func messageStatuses(conversationId: String, ids: [String]) async throws -> [MessageStatusUpdate]?
}

public extension CallboardReading {
    func messages(conversationId: String, before: Int64?, limit: Int) async throws -> MessagePage {
        let page = try await history(conversationId: conversationId, before: before, limit: limit)
        return MessagePage(messages: page.messages, more: page.more)
    }

    func messageStatuses(conversationId _: String, ids _: [String]) async throws -> [MessageStatusUpdate]? {
        nil
    }
}

public struct CallboardClient: CallboardReading {
    private static let statusLimit = 200
    private let command: CallboardCommand
    private let timeout: Duration

    public init(command: CallboardCommand, timeout: Duration = .seconds(35)) {
        self.command = command
        self.timeout = timeout
    }

    public func history(conversationId: String, before: Int64?, limit: Int) async throws -> HistoryPage {
        let output = try await readHistory(conversationId: conversationId, before: before, limit: limit, options: [])
        return try Envelope.decode(HistoryPage.self, from: output, command: "admin history")
    }

    public func messages(conversationId: String, before: Int64?, limit: Int) async throws -> MessagePage {
        do {
            let output = try await readHistory(
                conversationId: conversationId, before: before, limit: limit, options: ["--messages-only"]
            )
            return try Envelope.decode(MessagePage.self, from: output, command: "admin history")
        } catch CallboardError.commandFailed(_, _, "usage", _) {
            let page = try await history(conversationId: conversationId, before: before, limit: limit)
            return MessagePage(messages: page.messages, more: page.more)
        }
    }

    public func messageStatuses(conversationId: String, ids: [String]) async throws -> [MessageStatusUpdate]? {
        var updates: [MessageStatusUpdate] = []
        for start in stride(from: 0, to: ids.count, by: Self.statusLimit) {
            try Task.checkCancellation()
            let end = min(start + Self.statusLimit, ids.count)
            do {
                let arguments = ["admin", "message-status", conversationId] + ids[start ..< end] + ["--json"]
                let output = try await ProcessRunner.run(
                    command.invocation(arguments),
                    name: "admin message-status",
                    timeout: timeout
                )
                updates += try Envelope.decode(StatusResponse.self, from: output, command: "admin message-status")
                    .updates
            } catch CallboardError.commandFailed(_, _, "usage", _) {
                return nil
            }
        }
        return updates
    }

    private func readHistory(conversationId: String, before: Int64?, limit: Int, options: [String]) async throws
        -> ProcessOutput {
        let before = before.map { ["--before", String($0)] } ?? []
        let arguments = ["admin", "history", conversationId, "--limit", String(limit)] + before + options + ["--json"]
        return try await ProcessRunner.run(
            command.invocation(arguments),
            name: "admin history",
            timeout: timeout
        )
    }
}

private struct StatusResponse: Decodable {
    let updates: [MessageStatusUpdate]
}
