import CallboardKit
import Foundation
import Synchronization

final class Gate: Sendable {
    private typealias Waiter = AsyncStream<Void>.Continuation
    private let state = Mutex<(open: Bool, waiters: [Waiter])>((false, []))

    func open() {
        let waiters = state.withLock { state in
            state.open = true
            defer { state.waiters = [] }
            return state.waiters
        }
        waiters.forEach { $0.finish() }
    }

    func wait() async {
        let (stream, continuation) = AsyncStream<Void>.makeStream()
        let open = state.withLock { state in
            if !state.open { state.waiters.append(continuation) }
            return state.open
        }
        if open { return }
        var iterator = stream.makeAsyncIterator()
        _ = await iterator.next()
    }

    func wait(releasing release: Gate, within limit: Duration = .seconds(5)) async -> Bool {
        await withTaskGroup(of: Bool.self) { group in
            group.addTask {
                await self.wait()
                return !Task.isCancelled
            }
            group.addTask {
                try? await Task.sleep(for: limit)
                return false
            }
            let arrived = await group.next() ?? false
            group.cancelAll()
            if !arrived { release.open() }
            return arrived
        }
    }
}

struct HistoryRequest: Sendable, Equatable {
    let conversationId: String
    let before: Int64?
    let limit: Int
}

struct StatusRequest: Sendable {
    let conversationId: String
    let ids: [String]
}

actor FakeReader: CallboardReading {
    typealias Handler = @Sendable (HistoryRequest) async throws -> HistoryPage
    typealias StatusHandler = @Sendable (StatusRequest) async throws -> [MessageStatusUpdate]

    private let handler: Handler
    private let statusHandler: StatusHandler?
    private(set) var requests: [HistoryRequest] = []
    private(set) var statusRequests: [StatusRequest] = []

    init(statuses: StatusHandler? = nil, _ handler: @escaping Handler) {
        self.handler = handler
        statusHandler = statuses
    }

    init(pages: [String: HistoryPage]) {
        self.init { request in
            guard let page = pages[request.conversationId] else {
                throw CallboardError.commandFailed(
                    command: "admin history", exitCode: 3, code: "conversation_not_found",
                    message: request.conversationId
                )
            }
            return page
        }
    }

    func history(conversationId: String, before: Int64?, limit: Int) async throws -> HistoryPage {
        let request = HistoryRequest(conversationId: conversationId, before: before, limit: limit)
        requests.append(request)
        return try await handler(request)
    }

    func messageStatuses(conversationId: String, ids: [String]) async throws -> [MessageStatusUpdate]? {
        let request = StatusRequest(conversationId: conversationId, ids: ids)
        statusRequests.append(request)
        return try await statusHandler?(request)
    }
}

final class FakeSource: EventSource {
    typealias Feed = AsyncThrowingStream<WatchEvent, Error>.Continuation

    private let feeds = Mutex<[Feed]>([])

    var calls: Int {
        feeds.withLock(\.count)
    }

    func events() -> AsyncThrowingStream<WatchEvent, Error> {
        let (stream, continuation) = AsyncThrowingStream.makeStream(of: WatchEvent.self, throwing: Error.self)
        feeds.withLock { $0.append(continuation) }
        return stream
    }

    @MainActor func feed(_ index: Int) async -> Feed? {
        let opened = await eventually { self.calls > index }
        return opened ? feeds.withLock { $0[index] } : nil
    }
}

@MainActor func eventually(within limit: Duration = .seconds(5), _ condition: () -> Bool) async -> Bool {
    let deadline = ContinuousClock.now + limit
    while !condition() {
        guard ContinuousClock.now < deadline else { return false }
        await Task.yield()
    }
    return true
}

@MainActor final class RecordingTracker: ViewTracker {
    private let inner: any ViewTracker
    private(set) var marked: [String] = []

    init(_ inner: any ViewTracker) {
        self.inner = inner
    }

    func begin(store: String, snapshot: [ConversationSummary], otherConversations: Bool) {
        inner.begin(store: store, snapshot: snapshot, otherConversations: otherConversations)
    }

    func newCount(for conversation: ConversationSummary) -> Int {
        inner.newCount(for: conversation)
    }

    func markViewed(_ conversation: ConversationSummary) {
        marked.append(conversation.id)
        inner.markViewed(conversation)
    }
}
