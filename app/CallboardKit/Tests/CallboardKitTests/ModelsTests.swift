@testable import CallboardKit
import Foundation
import Testing

@Suite("Models")
struct ModelsTests {
    private let decoder = Envelope.makeDecoder()

    private func isoDate(_ text: String) throws -> Date {
        try #require(ISO8601DateFormatter().date(from: text))
    }

    @Test func conversationsFixtureDecodes() throws {
        let snapshot = try decoder.decode(Snapshot.self, from: Fixture.data("admin-conversations"))
        #expect(snapshot.store == "/home/u/.local/share/callboard/callboard.sqlite")
        #expect(snapshot.cursor == 3)
        #expect(snapshot.statusCursor == 0)
        #expect(snapshot.conversations.map(\.id) == ["group:ops", "dm:enki:nanna"])
        let ops = snapshot.conversations[0]
        #expect(ops.kind == .group)
        #expect(ops.name == "ops")
        #expect(ops.subject == nil)
        #expect(ops.project == "bellhop")
        #expect(ops.createdBy == "enki")
        #expect(try ops.createdAt == isoDate("2026-11-14T09:00:00Z"))
        #expect(ops.members == ["enki", "nanna", "niels"])
        #expect(ops.messages == 2)
        #expect(ops.firstSeq == 2)
        #expect(ops.last?.seq == 3)
        #expect(ops.last?.id == "cb_000000000003")
        #expect(ops.last?.sender == "niels")
        #expect(ops.last?.preview == "on it")
        #expect(try ops.last?.createdAt == isoDate("2026-11-14T09:00:00Z"))
        #expect(snapshot.conversations.map(\.isArchived) == [false, false])
        #expect(snapshot.conversations.map(\.description) == [nil, nil])
        #expect(snapshot.conversations.map(\.formerIds) == [[], []])
        #expect(snapshot.conversations.map(\.joining) == [GroupJoining(local: .closed, pairedMachines: .closed), nil])
    }

    @Test func aDeletionUpdateReplacesTheLoadedBody() throws {
        let message = try decoder.decode(ChatMessage.self, from: Data("""
        {"seq":3,"id":"cb_000000000003","conversation_id":"group:ops","sender":"enki","body":"original",
         "body_truncated":true,"parent_id":null,"created_at":"2026-11-14T09:00:00Z","attachments":[],
         "status_revision":1}
        """.utf8))
        func update(_ extra: String) throws -> MessageStatusUpdate {
            try decoder.decode(MessageStatusUpdate.self, from: Data("""
            {"seq":3,"id":"cb_000000000003","conversation_id":"group:ops","status_revision":2\(extra)}
            """.utf8))
        }
        let deleted = try message.applying(update(#","deleted":true,"body":"[deleted]""#))
        #expect(deleted.body == "[deleted]")
        #expect(deleted.bodyTruncated == false)
        let delivered = try message.applying(update(""))
        #expect(delivered.body == "original")
        #expect(delivered.bodyTruncated)
    }

    @Test func archiveOnlyWatchLineDecodesAsAMetadataBatch() throws {
        let batch = try decoder.decode(MessageBatch.self, from: Fixture.data("admin-watch-archive"))
        #expect(batch.cursor == 3)
        #expect(batch.messages.isEmpty)
        #expect(batch.conversations.map(\.id) == ["group:ops"])
        #expect(batch.conversations.map(\.isArchived) == [true])
        #expect(batch.conversations.first?.messages == 2)
    }

    @Test func archivedDecodesWhenPresentAndCountsAsActiveWhenMissing() throws {
        let missing = try decoder.decode(ConversationSummary.self, from: Data(summaryJSON(kind: "group").utf8))
        let archived = try decoder.decode(
            ConversationSummary.self,
            from: Data(summaryJSON(kind: "group", archived: "true").utf8)
        )
        let active = try decoder.decode(
            ConversationSummary.self,
            from: Data(summaryJSON(kind: "group", archived: "false").utf8)
        )
        #expect([missing, archived, active].map(\.isArchived) == [false, true, false])
    }

    @Test func descriptionAndFormerIdsDecodeWhenPresent() throws {
        let json = """
        {"id": "group:standup", "kind": "group", "name": "standup", "subject": null,
         "description": "release train", "project": null, "created_by": "a",
         "created_at": "2026-11-14T09:00:00Z", "members": ["a"], "aliases": ["group:ops"],
         "messages": 0, "first_seq": null, "last": null}
        """
        let summary = try decoder.decode(ConversationSummary.self, from: Data(json.utf8))
        #expect(summary.description == "release train")
        #expect(summary.formerIds == ["group:ops"])
    }

    @Test func olderSummariesDecodeWithoutDescriptionOrFormerIds() throws {
        let summary = try decoder.decode(ConversationSummary.self, from: Data(summaryJSON(kind: "group").utf8))
        #expect(summary.description == nil)
        #expect(summary.formerIds == [])
    }

    @Test(arguments: [
        (#""open": true, "remote_open": true,"#, GroupJoining(local: .open, pairedMachines: .open)),
        (#""open": true, "remote_open": false,"#, GroupJoining(local: .open, pairedMachines: .closed)),
        (#""open": false, "remote_open": true,"#, GroupJoining(local: .closed, pairedMachines: .open)),
        (#""open": false, "remote_open": false,"#, GroupJoining(local: .closed, pairedMachines: .closed)),
        (#""open": false, "remote_open": null,"#, GroupJoining(local: .closed, pairedMachines: .unknown)),
        (#""open": null, "remote_open": null,"#, GroupJoining(local: .unknown, pairedMachines: .unknown)),
        ("", GroupJoining(local: .unknown, pairedMachines: .unknown))
    ])
    func groupJoiningDecodesEachScopeAndKeepsMissingValuesUnknown(fields: String, joining: GroupJoining) throws {
        let json = summaryJSON(kind: "group", fields: fields)
        let summary = try decoder.decode(ConversationSummary.self, from: Data(json.utf8))
        #expect(summary.joining == joining)
    }

    @Test(arguments: ["dm", "mail", "topic", "carrier-pigeon"])
    func onlyGroupsHaveJoining(kind: String) throws {
        let summary = try decoder.decode(ConversationSummary.self, from: Data(summaryJSON(kind: kind).utf8))
        #expect(summary.joining == nil)
    }

    @Test func historyFixtureDecodes() throws {
        let page = try decoder.decode(HistoryPage.self, from: Fixture.data("admin-history"))
        #expect(page.conversation.id == "group:ops")
        #expect(page.more == false)
        #expect(page.messages.map(\.seq) == [2, 3])
        let reply = page.messages[1]
        #expect(reply.conversationId == "group:ops")
        #expect(reply.sender == "niels")
        #expect(reply.body == "on it")
        #expect(reply.bodyTruncated == false)
        #expect(try reply.createdAt == isoDate("2026-11-14T09:00:00Z"))
        #expect(reply.parentId == "cb_000000000002")
        #expect(page.messages[0].parentId == nil)
        #expect(page.messages[0].attachments.isEmpty)
        #expect(reply.deliveries == nil)
        #expect(reply.submission == nil)
    }

    @Test func federatedHistoryDecodesWithQualifiedAuthorsAndNamedDestinations() throws {
        let page = try decoder.decode(HistoryPage.self, from: Fixture.data("admin-federated-history"))
        #expect(ListArrangement.title(of: page.conversation) == "enki ↔ studio/alex")
        let incoming = page.messages[0]
        let reply = page.messages[1]
        #expect(incoming.sender == "studio/alex")
        #expect(incoming.deliveries?.map(\.recipient) == ["enki"])
        #expect(reply.deliveries?.map(\.recipient) == ["studio/alex"])
        #expect(reply.deliveries?.map(\.delivery.label) == ["Received"])
        #expect(reply.statusRevision == 2)
        #expect(Formatting.replyQuote(for: reply, in: page.messages) == .parent(
            sender: "studio/alex", line: "I can reproduce it here"
        ))
    }

    @Test(arguments: [
        (#"{"state":"queued","error":null}"#, "Queued", nil),
        (#"{"state":"failed","error":"membership_ended_unconfirmed"}"#, "Unconfirmed", "membership ended unconfirmed"),
        (#"{"state":"failed","error":"message_deleted_unconfirmed"}"#, "Unconfirmed", "message deleted unconfirmed"),
        (#"{"state":"failed","error":"membership_ended"}"#, "Failed", "membership ended"),
        (#"{"state":"recalled","future":true}"#, "Unknown delivery status", nil)
    ] as [(String, String, String?)])
    func deliveryLabelsKeepUnknownStatesAndFailureReasonsReadable(
        json: String, label: String, detail: String?
    ) throws {
        let status = try decoder.decode(DeliveryStatus.self, from: Data(json.utf8))
        #expect(status.label == label)
        #expect(status.detail == detail)
    }

    @Test func snapshotLineDecodesWithItsEventKey() throws {
        let snapshot = try decoder.decode(Snapshot.self, from: Fixture.data("admin-watch-snapshot"))
        #expect(snapshot.cursor == 3)
        #expect(snapshot.conversations.count == 2)
        #expect(snapshot.storeIdentity == "1:2")
    }

    @Test func messagesLineDecodesWithItsEventKey() throws {
        let history = try JSONSerialization.jsonObject(with: Fixture.data("admin-history")) as? [String: Any] ?? [:]
        let object: [String: Any] = [
            "event": "messages",
            "cursor": 3,
            "messages": history["messages"] ?? [],
            "conversations": [history["conversation"] ?? [:]]
        ]
        let batch = try decoder.decode(MessageBatch.self, from: JSONSerialization.data(withJSONObject: object))
        #expect(batch.cursor == 3)
        #expect(batch.messages.map(\.id) == ["cb_000000000002", "cb_000000000003"])
        #expect(batch.conversations.map(\.id) == ["group:ops"])
    }

    @Test func emptyConversationHasNoFirstSeqOrLast() throws {
        let summary = try decoder.decode(ConversationSummary.self, from: Data(summaryJSON(kind: "mail").utf8))
        #expect(summary.firstSeq == nil)
        #expect(summary.last == nil)
        #expect(summary.messages == 0)
    }

    @Test func unknownKindDecodesAsUnknown() throws {
        let summary = try decoder.decode(ConversationSummary.self, from: Data(summaryJSON(kind: "carrier-pigeon").utf8))
        #expect(summary.kind == .unknown)
    }

    @Test func knownKindsDecodeToTheirCases() throws {
        let kinds = try ["dm", "group", "mail", "topic"].map {
            try decoder.decode(ConversationSummary.self, from: Data(summaryJSON(kind: $0).utf8)).kind
        }
        #expect(kinds == [.dm, .group, .mail, .topic])
    }

    @Test func messageDecodesAttachmentsAndTruncation() throws {
        let json = """
        {"seq": 9, "id": "cb_9", "conversation_id": "dm:a:b", "sender": "a", "body": "long",
         "body_truncated": true, "parent_id": null, "created_at": "2026-11-14T09:00:00Z",
         "attachments": [{"id": "att_1", "filename": "log.txt", "media_type": "text/plain",
                          "size": 12, "path": "/tmp/log.txt"}]}
        """
        let message = try decoder.decode(ChatMessage.self, from: Data(json.utf8))
        #expect(message.bodyTruncated)
        let attachment = try #require(message.attachments.first)
        #expect(message.attachments.count == 1)
        #expect(attachment.id == "att_1")
        #expect(attachment.filename == "log.txt")
        #expect(attachment.mediaType == "text/plain")
        #expect(attachment.size == 12)
        #expect(attachment.path == "/tmp/log.txt")
    }

    private func summaryJSON(kind: String, archived: String? = nil, fields: String = "") -> String {
        let archivedField = archived.map { #""archived": \#($0), "# } ?? ""
        return """
        {"id": "x", "kind": "\(kind)", "name": null, "subject": null, "project": null, \(archivedField)\(fields)
         "created_by": "a", "created_at": "2026-11-14T09:00:00Z", "members": ["a"],
         "messages": 0, "first_seq": null, "last": null}
        """
    }
}
