import CallboardKit
import Foundation

typealias JSONObject = [String: Any]

enum Make {
    static let store = "/stores/main/callboard.sqlite"
    static let createdAt = "2026-11-14T09:00:00Z"

    static func conversation(
        _ id: String,
        name: String? = nil,
        members: [String] = ["enki", "nanna"],
        seqs: [Int64] = [],
        firstSeq: Int64? = nil,
        sender: String = "enki",
        preview: String = "hello",
        archived: Bool = false,
        aliases: [String] = [],
        lastAt: String = createdAt,
        messages: Int? = nil,
        joining: JSONObject = [:]
    ) -> JSONObject {
        let last: Any = seqs.last.map { seq -> JSONObject in
            ["seq": seq, "id": "cb_\(seq)", "sender": sender, "created_at": lastAt, "preview": preview]
        } ?? NSNull()
        let summary: JSONObject = [
            "id": id, "kind": String(id.prefix { $0 != ":" }), "name": name ?? NSNull(), "subject": NSNull(),
            "project": NSNull(), "archived": archived, "created_by": "enki", "created_at": createdAt,
            "members": members, "aliases": aliases,
            "messages": messages ?? seqs.count, "first_seq": (firstSeq ?? seqs.first).map { $0 as Any } ?? NSNull(),
            "last": last
        ]
        return summary.merging(joining) { $1 }
    }

    static func message(_ seq: Int64, in conversationId: String, body: String = "body", parent: String? = nil)
        -> JSONObject {
        [
            "seq": seq, "id": "cb_\(seq)", "conversation_id": conversationId, "sender": "enki", "body": body,
            "body_truncated": false, "parent_id": parent ?? NSNull(), "created_at": createdAt, "attachments": []
        ]
    }

    static func summary(_ object: JSONObject) -> ConversationSummary {
        decode(object)
    }

    static func chatMessage(_ object: JSONObject) -> ChatMessage {
        decode(object)
    }

    static func snapshot(
        _ conversations: [JSONObject], store: String = Make.store, statusCursor: Int64? = nil,
        storeIdentity: String? = nil, otherConversations: Bool? = nil
    ) -> WatchEvent {
        var payload: JSONObject = ["store": store, "cursor": 0, "conversations": conversations]
        payload["status_cursor"] = statusCursor
        payload["store_identity"] = storeIdentity
        payload["other_conversations"] = otherConversations
        return .snapshot(decode(payload))
    }

    static func batch(_ messages: [JSONObject], touching conversations: [JSONObject]) -> WatchEvent {
        .messages(decode(["cursor": messages.last?["seq"] ?? 0, "messages": messages, "conversations": conversations]))
    }

    static func status(_ updates: [JSONObject], cursor: Int64) -> WatchEvent {
        .messageStatus(decode(["cursor": updates.last?["seq"] ?? 0, "status_cursor": cursor, "updates": updates]))
    }

    static func statusUpdates(_ updates: [JSONObject]) -> [MessageStatusUpdate] {
        updates.map { decode($0) }
    }

    static func page(_ conversation: JSONObject, _ messages: [JSONObject], more: Bool = false) -> HistoryPage {
        decode(["store": store, "conversation": conversation, "messages": messages, "more": more])
    }

    private static func decode<T: Decodable>(_ object: JSONObject) -> T {
        let decoder = JSONDecoder()
        decoder.keyDecodingStrategy = .convertFromSnakeCase
        decoder.dateDecodingStrategy = .iso8601
        return try! decoder.decode(T.self, from: JSONSerialization.data(withJSONObject: object))
    }
}
