import Foundation

public enum ConversationKind: String, Sendable, Equatable, Decodable {
    case dm
    case group
    case mail
    case topic
    case unknown

    public init(from decoder: any Decoder) throws {
        let raw = try decoder.singleValueContainer().decode(String.self)
        self = Self(rawValue: raw) ?? .unknown
    }
}

public struct LastMessage: Decodable, Sendable, Equatable {
    public let seq: Int64
    public let id: String
    public let sender: String
    public let createdAt: Date
    public let preview: String
    public let flagged: Bool?
}

public struct ConversationSummary: Decodable, Sendable, Equatable, Identifiable {
    public let id: String
    public let kind: ConversationKind
    public let name: String?
    public let subject: String?
    public let subjectFlagged: Bool?
    public let project: String?
    public let createdBy: String
    public let createdAt: Date
    public let members: [String]
    public let messages: Int
    public let firstSeq: Int64?
    public let last: LastMessage?
    public let description: String?
    private let archived: Bool?
    private let aliases: [String]?
    private let open: Bool?
    private let remoteOpen: Bool?

    public var isArchived: Bool {
        archived ?? false
    }

    public var formerIds: [String] {
        aliases ?? []
    }

    public var joining: GroupJoining? {
        guard kind == .group else { return nil }
        return GroupJoining(local: .init(open), pairedMachines: .init(remoteOpen))
    }
}

public struct AttachmentInfo: Decodable, Sendable, Equatable, Identifiable {
    public let id: String
    public let filename: String
    public let mediaType: String
    public let size: Int64
    public let path: String
}

public struct DeliveryStatus: Decodable, Sendable, Equatable {
    private let state: String
    private let error: String?

    public var label: String {
        switch state {
        case "queued": "Queued"
        case "received": "Received"
        case "failed" where error == "membership_ended_unconfirmed" || error == "message_deleted_unconfirmed":
            "Unconfirmed"
        case "failed": "Failed"
        default: "Unknown delivery status"
        }
    }

    public var detail: String? {
        error?.replacingOccurrences(of: "_", with: " ")
    }
}

public struct DestinationDelivery: Decodable, Sendable, Equatable, Identifiable {
    public let recipient: String
    public let delivery: DeliveryStatus
    public var id: String { recipient }
}

public struct ChatMessage: Decodable, Sendable, Equatable, Identifiable {
    public let seq: Int64
    public let id: String
    public let conversationId: String
    public let sender: String
    public private(set) var body: String
    public let flagged: Bool?
    public private(set) var bodyTruncated: Bool
    public private(set) var parentId: String?
    public let createdAt: Date
    public let attachments: [AttachmentInfo]
    public private(set) var submission: DeliveryStatus?
    public private(set) var deliveries: [DestinationDelivery]?
    public private(set) var deliveriesTruncated: Bool?
    public private(set) var statusRevision: Int64?

    func applying(_ update: MessageStatusUpdate?) -> ChatMessage {
        guard let update, update.seq == seq, update.statusRevision > (statusRevision ?? 0) else { return self }
        var message = self
        message.parentId = update.parentId
        message.submission = update.submission
        message.deliveries = update.deliveries
        message.deliveriesTruncated = update.deliveriesTruncated
        message.statusRevision = update.statusRevision
        if update.deleted == true, let tombstone = update.body {
            message.body = tombstone
            message.bodyTruncated = false
        }
        return message
    }
}

public struct MessageStatusUpdate: Decodable, Sendable, Equatable {
    public let id: String
    public let conversationId: String
    public let seq: Int64
    public let parentId: String?
    public let submission: DeliveryStatus?
    public let deliveries: [DestinationDelivery]?
    public let deliveriesTruncated: Bool?
    public let statusRevision: Int64
    public let deleted: Bool?
    public let body: String?
}

public struct MessageStatusBatch: Decodable, Sendable, Equatable {
    public let cursor: Int64
    public let statusCursor: Int64
    public let updates: [MessageStatusUpdate]
}

public struct Snapshot: Decodable, Sendable, Equatable {
    public let store: String
    public let storeIdentity: String?
    public let cursor: Int64
    public let conversations: [ConversationSummary]
    public let statusCursor: Int64?
    public let otherConversations: Bool?
}

public struct MessageBatch: Decodable, Sendable, Equatable {
    public let cursor: Int64
    public let messages: [ChatMessage]
    public let conversations: [ConversationSummary]
}

public struct HistoryPage: Decodable, Sendable, Equatable {
    public let store: String
    public let conversation: ConversationSummary
    public let messages: [ChatMessage]
    public let more: Bool
}

public struct MessagePage: Decodable, Sendable, Equatable {
    public let messages: [ChatMessage]
    public let more: Bool
}

public enum WatchEvent: Sendable, Equatable {
    case snapshot(Snapshot)
    case messages(MessageBatch)
    case messageStatus(MessageStatusBatch)
}
