import Foundation
import Observation

public enum FeedState: Equatable, Sendable {
    case starting
    case live
    case reconnecting(String)
    case partialFailure(String)
    case failed(String)
}

public struct ThreadState: Equatable, Sendable {
    public var messages: [ChatMessage]
    public var more: Bool
    public var loading: Bool
    public var refreshing = false
    public var error: String?
    public var olderError: String?

    static let empty = ThreadState(messages: [], more: false, loading: false, error: nil)
}

@MainActor @Observable public final class ChatStore {
    public nonisolated static func nextAttempt(_ attempt: Int, upFor: Duration?) -> Int {
        guard let upFor, upFor >= stableAfter else { return attempt }
        return 0
    }

    public nonisolated static let defaultBackoff: @Sendable (Int) -> Duration = { attempt in
        .seconds(min(30, 1 << min(attempt, 5)))
    }

    private static let pageSize = 50
    private static let legacyStatusPageSize = 500
    private nonisolated static let stableAfter = Duration.seconds(30)

    public private(set) var store: String?
    public private(set) var conversations: [ConversationSummary] = []
    public private(set) var state: FeedState = .starting
    public private(set) var selectedId: String?
    public private(set) var thread = ThreadState.empty
    public private(set) var tab = ConversationTab.chats
    public var isViewing = false {
        didSet {
            if isViewing, !oldValue { markSelectedViewed() }
        }
    }

    private var newCounts: [String: Int] = [:]

    @ObservationIgnored private var reader: any CallboardReading
    @ObservationIgnored private var source: any EventSource
    @ObservationIgnored private let tracker: any ViewTracker
    @ObservationIgnored private let backoff: @Sendable (Int) -> Duration
    @ObservationIgnored private let threadLimit: Int
    @ObservationIgnored private var generation = 0
    @ObservationIgnored private var pagingEpoch = 0
    @ObservationIgnored private var loadingSelection = false
    @ObservationIgnored private var loadedLimit: Int
    @ObservationIgnored private var reload: Task<Void, Never>?
    @ObservationIgnored private var reconcileOlder = false
    // Where the thread ended when an unmerged snapshot reported newer messages; Int64.min when it was empty.
    @ObservationIgnored private var reloadBoundary: Int64?
    @ObservationIgnored private var snapshotEnd = Int64.min
    @ObservationIgnored private var storeIdentity: String?
    @ObservationIgnored private var statusCursor: Int64?
    @ObservationIgnored private var snapshotStatusCursor: Int64?
    @ObservationIgnored private var historyRequests = 0
    @ObservationIgnored private var statusDuringHistory: [String: MessageStatusUpdate] = [:]

    public init(
        reader: any CallboardReading,
        source: any EventSource,
        tracker: any ViewTracker,
        backoff: @escaping @Sendable (Int) -> Duration = ChatStore.defaultBackoff,
        threadLimit: Int = 1000
    ) {
        self.reader = reader
        self.source = source
        self.tracker = tracker
        self.backoff = backoff
        self.threadLimit = threadLimit
        loadedLimit = threadLimit
    }

    public var allChats: [ConversationSummary] {
        conversations.filter(\.kind.isChat)
    }

    public var totalNew: Int {
        BadgeText.total(conversations.lazy.filter(ConversationTab.chats.includes).map { self.newCount(for: $0.id) })
    }

    public func newCount(for conversationId: String) -> Int {
        newCounts[conversationId] ?? 0
    }

    public func sections(mode: ListMode) -> [RowSection] {
        ListArrangement.sections(conversations, newCounts: newCounts, mode: mode, tab: tab)
    }

    func rows() -> [ConversationRow] {
        ListArrangement.rows(conversations, newCounts: newCounts, tab: tab)
    }

    public func show(_ tab: ConversationTab) {
        guard tab != self.tab else { return }
        self.tab = tab
        clearSelection()
    }

    public func run() async {
        if case .failed = state { state = .starting }
        let clock = ContinuousClock()
        var attempt = 0
        defer { cancelReload() }
        while !Task.isCancelled {
            var liveSince: ContinuousClock.Instant?
            let reason: String
            do {
                for try await event in source.events() {
                    if Task.isCancelled { return }
                    if case .snapshot = event, liveSince == nil { liveSince = clock.now }
                    apply(event)
                }
                reason = "callboard stopped watching"
            } catch let error as CallboardError where error.isTerminal {
                state = .failed(error.localizedDescription)
                return
            } catch {
                reason = error.localizedDescription
            }
            if Task.isCancelled { return }
            attempt = Self.nextAttempt(attempt, upFor: liveSince.map { clock.now - $0 })
            state = .reconnecting(reason)
            do {
                try await Task.sleep(for: backoff(attempt))
            } catch {
                return
            }
            attempt += 1
        }
    }

    public func select(_ conversationId: String?) async {
        guard !Task.isCancelled, conversationId.map(isEligible) ?? true else { return }
        cancelReload()
        reconcileOlder = false
        reloadBoundary = nil
        statusDuringHistory.removeAll()
        generation += 1
        let token = generation
        loadedLimit = threadLimit
        selectedId = conversationId
        loadingSelection = conversationId != nil
        guard let conversationId else {
            thread = .empty
            return
        }
        thread = ThreadState(messages: [], more: false, loading: true, error: nil)
        let epoch = pagingEpoch
        let revision = snapshotStatusCursor
        historyRequests += 1
        defer { finishPage(generation: token, epoch: epoch) }
        do {
            let page = try await readPage(conversationId, before: nil)
            guard token == generation, epoch == pagingEpoch, isEligible(conversationId) else { return }
            loadingSelection = false
            let gap = Self.skips(thread, to: page, after: reloadBoundary)
            thread = Self.trimmed(Self.merging(withCurrentStatus(page), into: thread, gap: gap), limit: loadedLimit)
            if reloadBoundary != nil, let last = page.messages.last?.seq {
                reloadBoundary = last < snapshotEnd ? last : nil
            }
            if isViewing { markSelectedViewed() }
            if revision != snapshotStatusCursor {
                _ = try await refreshStatuses(page.messages.map(\.id), in: conversationId, token: token)
                guard token == generation, epoch == pagingEpoch else { return }
            }
            if reloadBoundary == nil { thread.error = nil }
        } catch {
            guard token == generation, epoch == pagingEpoch else { return }
            loadingSelection = false
            thread.more = true
            thread.error = error.localizedDescription
        }
    }

    public func retryHistory() {
        guard let selectedId, thread.error != nil, !thread.refreshing else { return }
        startReload(selectedId)
    }

    func connect(reader: any CallboardReading, source: any EventSource) {
        self.reader = reader
        self.source = source
    }

    public func loadOlder() async {
        guard let selectedId, thread.more, !thread.loading, let first = thread.messages.first else { return }
        let token = generation
        let epoch = pagingEpoch
        let revision = snapshotStatusCursor
        thread.loading = true
        thread.olderError = nil
        historyRequests += 1
        defer { finishPage(generation: token, epoch: epoch) }
        do {
            let page = try await readPage(selectedId, before: first.seq)
            guard token == generation, epoch == pagingEpoch else { return }
            thread.messages = Self.union(withCurrentStatus(page).messages, thread.messages)
            thread.more = page.more
            loadedLimit = max(loadedLimit, thread.messages.count)
            if revision != snapshotStatusCursor {
                let ids = page.messages.map(\.id)
                if try await !refreshStatuses(ids, in: selectedId, token: token) {
                    let current = try await readPage(selectedId, before: first.seq)
                    guard token == generation, epoch == pagingEpoch else { return }
                    applyHistoryStatus(current, to: Set(ids))
                }
            }
        } catch {
            guard token == generation, epoch == pagingEpoch else { return }
            thread.olderError = error.localizedDescription
        }
    }

    private func apply(_ event: WatchEvent) {
        switch event {
        case let .snapshot(snapshot):
            apply(snapshot)
        case let .messages(batch):
            apply(batch)
        case let .messageStatus(batch):
            apply(batch)
        }
    }

    private func apply(_ snapshot: Snapshot) {
        let previousSummary = conversations.first { $0.id == selectedId }
        let previousStatus = statusCursor
        let pathChanged = store != snapshot.store
        let storeChanged = pathChanged || storeIdentity != snapshot.storeIdentity
            || (snapshot.statusCursor ?? 0) < (previousStatus ?? 0)
        let refreshOlder = snapshot.statusCursor != nil && (state != .live || previousStatus != snapshot.statusCursor)
        store = snapshot.store
        storeIdentity = snapshot.storeIdentity
        statusCursor = snapshot.statusCursor
        snapshotStatusCursor = snapshot.statusCursor
        conversations = snapshot.conversations
        tracker.begin(
            store: snapshot.store,
            snapshot: snapshot.conversations,
            otherConversations: snapshot.otherConversations ?? false
        )
        state = .live
        refreshCounts()
        followRename()
        guard let selectedId else { return }
        guard let summary = selectedInTab else {
            clearSelection()
            return
        }
        let historyShrank = previousSummary.map { summary.messages < $0.messages } ?? false
        if storeChanged || historyShrank {
            generation += 1
            loadingSelection = false
            thread = .empty
            reconcileOlder = false
            reloadBoundary = nil
            statusDuringHistory.removeAll()
        } else if refreshOlder {
            reconcileOlder = true
        }
        let countChanged = summary.firstSeq != previousSummary?.firstSeq || summary.messages != previousSummary?
            .messages
        if isViewing, pathChanged || countChanged {
            markSelectedViewed()
        }
        let threadEnd = thread.messages.last?.seq ?? .min
        if let end = summary.last?.seq, end > threadEnd {
            snapshotEnd = end
            if (reloadBoundary ?? .min) == .min { reloadBoundary = threadEnd }
        }
        startReload(selectedId)
    }

    private func startReload(_ conversationId: String) {
        cancelReload()
        thread.refreshing = true
        let token = generation
        reload = Task {
            await reloadThread(conversationId, token: token)
            if !Task.isCancelled { thread.refreshing = false }
        }
    }

    private func cancelReload() {
        reload?.cancel()
        thread.refreshing = false
    }

    private func apply(_ batch: MessageBatch) {
        conversations = Self.upserting(batch.conversations, into: conversations)
        if let selectedId, !isEligible(selectedId) { clearSelection() }
        if let selectedId {
            let lastSeq = thread.messages.last?.seq ?? Int64.min
            let posted = batch.messages.filter { $0.conversationId == selectedId }
            let appended = posted.filter { $0.seq > lastSeq }
            let existing = Set(thread.messages.map(\.id))
            let changed = posted.filter { $0.seq <= lastSeq && existing.contains($0.id) }
            if !changed.isEmpty {
                thread.messages = Self.union(thread.messages, changed)
            }
            if !appended.isEmpty {
                if thread.messages.isEmpty, let summary = selectedInTab, summary.messages > appended.count {
                    thread.more = true
                }
                thread.messages += appended
                if !thread.loading { thread = Self.trimmed(thread, limit: loadedLimit) }
            }
            if isViewing, batch.conversations.contains(where: { $0.id == selectedId }) { markSelectedViewed() }
        }
        refreshCounts()
    }

    private func apply(_ batch: MessageStatusBatch) {
        statusCursor = max(statusCursor ?? 0, batch.statusCursor)
        let updates = Dictionary(
            batch.updates.lazy.filter { $0.conversationId == self.selectedId }.map { ($0.id, $0) },
            uniquingKeysWith: { $1 }
        )
        guard !updates.isEmpty else { return }
        if historyRequests > 0 {
            statusDuringHistory.merge(updates) { $0.statusRevision > $1.statusRevision ? $0 : $1 }
        }
        thread.messages = thread.messages.map { $0.applying(updates[$0.id]) }
    }

    private func withCurrentStatus(_ page: MessagePage) -> MessagePage {
        guard !statusDuringHistory.isEmpty else { return page }
        return MessagePage(
            messages: page.messages.map { $0.applying(statusDuringHistory[$0.id]) },
            more: page.more
        )
    }

    private func finishHistory() {
        historyRequests -= 1
        if historyRequests == 0 { statusDuringHistory.removeAll() }
    }

    private func finishPage(generation: Int, epoch: Int) {
        finishHistory()
        if generation == self.generation, epoch == pagingEpoch { thread.loading = false }
    }

    private func readPage(_ conversationId: String, before: Int64?) async throws -> MessagePage {
        try Task.checkCancellation()
        return try await reader.messages(conversationId: conversationId, before: before, limit: Self.pageSize)
    }

    private func refreshStatuses(_ ids: [String], in conversationId: String, token: Int) async throws -> Bool {
        guard token == generation, !ids.isEmpty else { return true }
        try Task.checkCancellation()
        let updates = try await reader.messageStatuses(conversationId: conversationId, ids: ids)
        guard token == generation, !Task.isCancelled else { return true }
        guard let updates else { return false }
        guard !updates.isEmpty else { return true }
        let byId = Dictionary(updates.map { ($0.id, $0) }, uniquingKeysWith: { $1 })
        thread.messages = thread.messages.map { $0.applying(byId[$0.id]) }
        return true
    }

    private func applyHistoryStatus(_ page: MessagePage, to ids: Set<String>) {
        let refreshed = withCurrentStatus(page).messages.filter { ids.contains($0.id) }
        thread.messages = Self.union(thread.messages, refreshed)
    }

    private func refreshByPaging(_ conversationId: String, after latest: MessagePage, token: Int) async throws {
        guard let earliest = thread.messages.first?.seq else { return }
        var page = latest
        while page.more, let before = page.messages.first?.seq, before > earliest {
            try Task.checkCancellation()
            let history = try await reader.history(
                conversationId: conversationId, before: before, limit: Self.legacyStatusPageSize
            )
            guard token == generation, !Task.isCancelled else { return }
            page = MessagePage(messages: history.messages, more: history.more)
            applyHistoryStatus(page, to: Set(thread.messages.map(\.id)))
        }
    }

    private func reloadThread(_ conversationId: String, token: Int) async {
        guard isCurrent(conversationId, token: token) else { return }
        historyRequests += 1
        defer { finishHistory() }
        do {
            let page = try await readPage(conversationId, before: nil)
            guard isCurrent(conversationId, token: token) else { return }
            let gap = Self.skips(thread, to: page, after: reloadBoundary)
            reloadBoundary = nil
            let finishesSelection = loadingSelection
            let recovers = thread.error != nil
            if gap || finishesSelection {
                pagingEpoch += 1
                loadingSelection = false
                thread.loading = false
            }
            thread = Self.merging(withCurrentStatus(page), into: thread, gap: gap)
            if !thread.loading { thread = Self.trimmed(thread, limit: loadedLimit) }
            thread.olderError = nil
            if finishesSelection || recovers, isViewing { markSelectedViewed() }
            if !gap, reconcileOlder {
                let latestIds = Set(page.messages.map(\.id))
                let older = thread.messages.map(\.id).filter { !latestIds.contains($0) }
                if try await !refreshStatuses(older, in: conversationId, token: token) {
                    try await refreshByPaging(conversationId, after: page, token: token)
                }
            }
            guard token == generation, !Task.isCancelled else { return }
            reconcileOlder = false
            thread.error = nil
        } catch {
            guard isCurrent(conversationId, token: token) else { return }
            thread.error = error.localizedDescription
        }
    }

    private func followRename() {
        guard let selectedId, !conversations.contains(where: { $0.id == selectedId }),
              let renamed = conversations.first(where: { $0.formerIds.contains(selectedId) })
        else { return }
        self.selectedId = renamed.id
    }

    private func isCurrent(_ conversationId: String, token: Int) -> Bool {
        token == generation && !Task.isCancelled && selectedId == conversationId && isEligible(conversationId)
    }

    private func isEligible(_ conversationId: String) -> Bool {
        conversations.first { $0.id == conversationId }.map(tab.includes) ?? true
    }

    func clearSelection() {
        generation += 1
        cancelReload()
        loadingSelection = false
        reconcileOlder = false
        reloadBoundary = nil
        statusDuringHistory.removeAll()
        selectedId = nil
        thread = .empty
    }

    private var selectedInTab: ConversationSummary? {
        guard let selectedId else { return nil }
        return conversations.first { $0.id == selectedId && tab.includes($0) }
    }

    private func markSelectedViewed() {
        guard let summary = selectedInTab else { return }
        tracker.markViewed(summary)
        refreshCounts()
    }

    private func refreshCounts() {
        newCounts = Dictionary(conversations.map { ($0.id, tracker.newCount(for: $0)) }, uniquingKeysWith: { $1 })
    }

    static func upserting(
        _ updates: [ConversationSummary],
        into current: [ConversationSummary]
    ) -> [ConversationSummary] {
        let updated = Dictionary(updates.map { ($0.id, $0) }, uniquingKeysWith: { $1 })
        let known = Set(current.map(\.id))
        let added = updated.values.filter { !known.contains($0.id) }.sorted { $0.id < $1.id }
        return current.map { updated[$0.id] ?? $0 } + added
    }

    static func union(_ older: [ChatMessage], _ newer: [ChatMessage]) -> [ChatMessage] {
        Dictionary((older + newer).map { ($0.seq, $0) }) { previous, next in
            if previous.id == next.id, (previous.statusRevision ?? 0) > (next.statusRevision ?? 0) {
                return previous
            }
            return next
        }.values.sorted { $0.seq < $1.seq }
    }

    private static func merging(_ page: MessagePage, into thread: ThreadState, gap: Bool) -> ThreadState {
        var merged = thread
        if gap, let first = page.messages.first {
            merged.messages = thread.messages.filter { $0.seq >= first.seq }
        }
        merged.more = reachesFurther(merged, than: page) ? thread.more : page.more
        merged.messages = union(merged.messages, page.messages)
        return merged
    }

    private static func skips(_ thread: ThreadState, to page: MessagePage, after boundary: Int64?) -> Bool {
        let known = boundary == .min ? nil : boundary
        guard page.more, let first = page.messages.first, let last = known ?? thread.messages.last?.seq else {
            return false
        }
        return first.seq > last
    }

    private static func reachesFurther(_ thread: ThreadState, than page: MessagePage) -> Bool {
        thread.messages.first.map { $0.seq < (page.messages.first?.seq ?? Int64.max) } ?? false
    }

    static func trimmed(_ thread: ThreadState, limit: Int) -> ThreadState {
        guard thread.messages.count > limit else { return thread }
        var trimmed = thread
        trimmed.messages = Array(thread.messages.suffix(limit))
        trimmed.more = true
        return trimmed
    }
}
