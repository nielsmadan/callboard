import CallboardKit
import Foundation
import Testing

@Suite("ListArrangement")
struct ListArrangementTests {
    private let conversations = [
        Make.conversation("group:ops", name: "ops", seqs: [1, 4]),
        Make.conversation("dm:nanna:niels", members: ["nanna", "niels"], seqs: [2]),
        Make.conversation("group:Alpha", name: "Alpha", seqs: [5]),
        Make.conversation("dm:enki:nanna", members: ["enki", "nanna"]),
        Make.conversation("group:build", name: "build"),
        Make.conversation("mail:7", seqs: [6])
    ].map(Make.summary)

    @Test func groupedListsGroupsThenDirectMessagesAlphabetically() {
        let sections = ListArrangement.sections(conversations, newCounts: ["group:ops": 2], mode: .grouped, tab: .chats)
        #expect(sections.map(\.title) == ["Groups", "Direct messages"])
        #expect(sections[0].rows.map(\.title) == ["#Alpha", "#build", "#ops"])
        #expect(sections[1].rows.map(\.title) == ["enki ↔ nanna", "nanna ↔ niels"])
        #expect(sections[0].rows.map(\.newCount) == [0, 0, 2])
    }

    @Test func groupedOmitsEmptySections() {
        let sections = ListArrangement.sections(
            Array(conversations.prefix(1)),
            newCounts: [:],
            mode: .grouped,
            tab: .chats
        )
        #expect(sections.map(\.id) == ["groups"])
    }

    @Test func recentOrdersByLatestMessageWithSilentConversationsLast() {
        let sections = ListArrangement.sections(conversations, newCounts: [:], mode: .recent, tab: .chats)
        #expect(sections.count == 1)
        #expect(sections[0].title == nil)
        #expect(sections[0].rows.map(\.id) == [
            "group:Alpha",
            "group:ops",
            "dm:nanna:niels",
            "group:build",
            "dm:enki:nanna"
        ])
        let latest = sections[0].rows[0]
        #expect(latest.sender == "enki")
        #expect(latest.preview == "hello")
        #expect(latest.lastAt == ISO8601DateFormatter().date(from: Make.createdAt))
    }

    @Test func everyModeListsOnlyTheChats() {
        let chats: Set = ["group:ops", "dm:nanna:niels", "group:Alpha", "dm:enki:nanna", "group:build"]
        for mode in ListMode.allCases {
            let ids = ListArrangement.sections(conversations, newCounts: [:], mode: mode, tab: .chats).flatMap(\.rows)
                .map(\.id)
            #expect(Set(ids) == chats)
            #expect(ids.count == chats.count)
        }
    }

    @Test func eachTabListsItsOwnChatsInEveryMode() {
        let mixed = [
            Make.conversation("group:ops", name: "ops", seqs: [1, 4]),
            Make.conversation("group:old", name: "old", seqs: [2], archived: true),
            Make.conversation("dm:enki:nanna", members: ["enki", "nanna"], seqs: [3], archived: true),
            Make.conversation("mail:7", seqs: [6], archived: true)
        ].map(Make.summary)
        let counts = ["group:old": 1, "dm:enki:nanna": 2]
        let grouped = ListArrangement.sections(mixed, newCounts: counts, mode: .grouped, tab: .archive)
        #expect(grouped.map(\.title) == ["Groups", "Direct messages"])
        #expect(grouped.flatMap(\.rows).map(\.id) == ["group:old", "dm:enki:nanna"])
        #expect(grouped.flatMap(\.rows).map(\.newCount) == [1, 2])
        let recent = ListArrangement.sections(mixed, newCounts: counts, mode: .recent, tab: .archive)
        #expect(recent.flatMap(\.rows).map(\.id) == ["dm:enki:nanna", "group:old"])
        for mode in ListMode.allCases {
            let active = ListArrangement.sections(mixed, newCounts: counts, mode: mode, tab: .chats)
            #expect(active.flatMap(\.rows).map(\.id) == ["group:ops"])
        }
    }

    @Test func otherKindsAreTitledBySubjectOrId() {
        #expect(ListArrangement.title(of: conversations[5]) == "mail:7")
    }

    @Test func flaggedMessagesHaveASafePreviewInEveryMode() {
        var conversation = Make.conversation("group:ops", name: "ops", seqs: [1], preview: "private first line")
        var last = conversation["last"] as? JSONObject
        last?["flagged"] = true
        conversation["last"] = last
        for mode in ListMode.allCases {
            let rows = ListArrangement.sections([Make.summary(conversation)], newCounts: [:], mode: mode, tab: .chats)
                .flatMap(\.rows)
            #expect(rows.map(\.flagged) == [true])
            #expect(rows.map(\.preview) == [Formatting.screeningWarning])
        }
    }

    @Test func flaggedMailTitlesShowAWarning() {
        var conversation = Make.conversation("mail:7")
        conversation["subject"] = "private subject"
        conversation["subject_flagged"] = true
        #expect(ListArrangement.title(of: Make.summary(conversation)) == "Mail subject flagged by screening")
    }
}
