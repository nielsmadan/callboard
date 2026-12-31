import Observation

public struct MachineFeed: Sendable {
    let choice: MachineChoice
    let store: ChatStore
    let command: CallboardCommand

    public init(store: ChatStore, command: CallboardCommand) {
        choice = command.host.map { .host($0.destination) } ?? .local
        self.store = store
        self.command = command
    }

    var attachments: AttachmentSource { AttachmentSource(command: command) }

    func rowId(_ conversationId: String) -> String {
        "\(choice.rawValue)|\(conversationId)"
    }
}

public struct FeedConnection: Sendable {
    let command: CallboardCommand
    public let reader: any CallboardReading
    public let source: any EventSource

    public init(command: CallboardCommand, reader: any CallboardReading, source: any EventSource) {
        self.command = command
        self.reader = reader
        self.source = source
    }
}

public struct FleetSelection: Sendable {
    public let id: String
    public let machine: String?
    public let conversation: ConversationSummary
    public let thread: ThreadState
    public let attachments: AttachmentSource
}

@MainActor @Observable public final class Fleet {
    private struct HistoryRequest {
        let store: ChatStore
        let task: Task<Void, Never>
    }

    private var feeds: [MachineFeed] = []
    private var localFailure: String?
    @ObservationIgnored private var watches: [MachineChoice: Task<Void, Never>] = [:]
    @ObservationIgnored private var running = false
    @ObservationIgnored private var reading: HistoryRequest?
    @ObservationIgnored private var readGeneration = 0

    public private(set) var tab = ConversationTab.chats
    public var isViewing = false {
        didSet { feeds.forEach { $0.store.isViewing = isViewing } }
    }

    public init(feeds: [MachineFeed] = [], localFailure: String? = nil) {
        update(feeds, localFailure: localFailure)
    }

    isolated deinit {
        watches.values.forEach { $0.cancel() }
        reading?.task.cancel()
    }

    public func update(_ desired: [MachineFeed], localFailure: String? = nil) {
        let previous = Dictionary(uniqueKeysWithValues: feeds.map { ($0.choice, $0) })
        var seen = Set<MachineChoice>()
        let next = desired.filter { seen.insert($0.choice).inserted }.map { feed in
            if let current = previous[feed.choice], current.command == feed.command { return current }
            return feed
        }
        let retained = Set(next.map { ObjectIdentifier($0.store) })
        for feed in feeds where !retained.contains(ObjectIdentifier(feed.store)) {
            watches.removeValue(forKey: feed.choice)?.cancel()
            if reading?.store === feed.store { cancelHistory() }
            feed.store.isViewing = false
            feed.store.clearSelection()
        }
        feeds = next
        self.localFailure = next.contains { $0.choice == .local } ? nil : localFailure
        for feed in next {
            feed.store.show(tab)
            feed.store.isViewing = isViewing
        }
        if running { start() }
    }

    public func start() {
        running = true
        for feed in feeds where watches[feed.choice] == nil {
            watches[feed.choice] = Task { await feed.store.run() }
        }
    }

    public func stop() {
        running = false
        watches.values.forEach { $0.cancel() }
        watches.removeAll()
        cancelHistory()
    }

    public var canRetry: Bool {
        !failedFeeds.isEmpty
    }

    public func retryHistory(locatingLocal locate: () -> FeedConnection?) {
        guard let feed = selectedFeed else { return }
        if feed.choice == .local { moveLocal(to: locate()) }
        feed.store.retryHistory()
    }

    public func retryFailed(locatingLocal locate: () -> FeedConnection?) {
        let failed = failedFeeds
        if failed.contains(where: { $0.choice == .local }) { moveLocal(to: locate()) }
        for feed in failed {
            watches.removeValue(forKey: feed.choice)?.cancel()
        }
        if running { start() }
    }

    private func moveLocal(to connection: FeedConnection?) {
        guard let connection,
              let index = feeds.firstIndex(where: { $0.choice == .local && $0.command != connection.command })
        else { return }
        let store = feeds[index].store
        store.connect(reader: connection.reader, source: connection.source)
        feeds[index] = MachineFeed(store: store, command: connection.command)
    }

    private var failedFeeds: [MachineFeed] {
        feeds.filter {
            if case .failed = $0.store.state { return true }
            return false
        }
    }

    private var combinesMachines: Bool {
        feeds.count + (localFailure == nil ? 0 : 1) > 1
    }

    public var totalNew: Int {
        BadgeText.total(feeds.lazy.map(\.store.totalNew))
    }

    public var isEmpty: Bool {
        feeds.allSatisfy(\.store.allChats.isEmpty)
    }

    public var storeDescription: String? {
        let descriptions = feeds.compactMap { feed in
            feed.store.store.map { feed.choice == .local && !combinesMachines ? $0 : "\(feed.choice.title) · \($0)" }
        }
        return descriptions.isEmpty ? nil : descriptions.joined(separator: "\n")
    }

    public var state: FeedState {
        var states = feeds.map { ($0.choice, $0.store.state) }
        if let localFailure { states.insert((.local, .failed(localFailure)), at: 0) }
        let failures = states.compactMap { choice, state -> String? in
            if case let .failed(message) = state { return named(message, for: choice) }
            return nil
        }
        let reconnecting = states.compactMap { choice, state -> String? in
            if case let .reconnecting(message) = state {
                let reason = failures.isEmpty ? message : "reconnecting: \(message)"
                return named(reason, for: choice)
            }
            return nil
        }
        let details = (failures + reconnecting).joined(separator: "\n")
        if !failures.isEmpty { return failures.count == states.count ? .failed(details) : .partialFailure(details) }
        if !reconnecting.isEmpty { return .reconnecting(details) }
        return !states.isEmpty && states.allSatisfy { $0.1 == .live } ? .live : .starting
    }

    private func named(_ message: String, for machine: MachineChoice) -> String {
        machine == .local && !combinesMachines ? message : "\(machine.title): \(message)"
    }

    private var selectedFeed: MachineFeed? {
        feeds.first { $0.store.selectedId != nil }
    }

    public var selectedId: String? {
        guard let feed = selectedFeed, let id = feed.store.selectedId else { return nil }
        return feed.rowId(id)
    }

    public var selected: FleetSelection? {
        guard let feed = selectedFeed,
              let id = feed.store.selectedId,
              let conversation = feed.store.conversations.first(where: { $0.id == id })
        else { return nil }
        return FleetSelection(
            id: feed.rowId(id),
            machine: combinesMachines ? feed.choice.title : nil,
            conversation: conversation,
            thread: feed.store.thread,
            attachments: feed.attachments
        )
    }

    public func sections(mode: ListMode) -> [RowSection] {
        let combined = combinesMachines
        let sections = feeds.flatMap { feed -> [RowSection] in
            if combined {
                let rows = mode == .recent ? feed.store.rows() : feed.store.sections(mode: .grouped).flatMap(\.rows)
                guard !rows.isEmpty else { return [] }
                let label = feed.choice.title
                return [RowSection(id: feed.choice.rawValue, title: label, rows: rows.map {
                    $0.scoped(id: feed.rowId($0.id), machine: label)
                })]
            }
            return feed.store.sections(mode: mode).map { section in
                RowSection(id: section.id, title: section.title, rows: section.rows.map {
                    $0.scoped(id: feed.rowId($0.id), machine: nil)
                })
            }
        }
        return combined ? ListArrangement.acrossMachines(sections, mode: mode) : sections
    }

    public func show(_ tab: ConversationTab) {
        guard tab != self.tab else { return }
        cancelHistory()
        self.tab = tab
        feeds.forEach { $0.store.show(tab) }
    }

    public func select(_ rowId: String?) async {
        guard !Task.isCancelled else { return }
        guard let rowId else {
            cancelHistory()
            selectedFeed?.store.clearSelection()
            return
        }
        let parts = rowId.split(separator: "|", maxSplits: 1)
        guard parts.count == 2, let target = feeds.first(where: { $0.choice.rawValue == parts[0] }) else { return }
        let id = String(parts[1])
        guard target.store.conversations.contains(where: { $0.id == id && tab.includes($0) }) else { return }
        cancelHistory()
        if let previous = selectedFeed, previous.choice != target.choice { previous.store.clearSelection() }
        await read(from: target.store) { await target.store.select(id) }
    }

    public func loadOlder() async {
        guard !Task.isCancelled, reading == nil, let store = selectedFeed?.store else { return }
        await read(from: store) { await store.loadOlder() }
    }

    private func cancelHistory() {
        readGeneration &+= 1
        reading?.task.cancel()
        reading = nil
    }

    private func read(from store: ChatStore, action: @escaping @MainActor @Sendable () async -> Void) async {
        let generation = readGeneration
        let task = Task { await action() }
        reading = HistoryRequest(store: store, task: task)
        await withTaskCancellationHandler {
            await task.value
        } onCancel: {
            task.cancel()
        }
        if readGeneration == generation { reading = nil }
    }
}
