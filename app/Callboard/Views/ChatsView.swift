import AppKit
import CallboardKit
import SwiftUI

extension ConversationTab {
    var title: String {
        switch self {
        case .chats: "Chats"
        case .archive: "Archive"
        }
    }

    var emptyTitle: String {
        switch self {
        case .chats: "No active chats"
        case .archive: "No archived chats"
        }
    }

    var symbol: String {
        switch self {
        case .chats: "bubble.left.and.bubble.right"
        case .archive: "archivebox"
        }
    }
}

struct ChatsView: View {
    @Environment(AppModel.self) private var model
    @Environment(\.controlActiveState) private var controlActiveState
    @Environment(\.scenePhase) private var scenePhase
    @AppStorage(AppStorageKeys.listMode) private var listMode: ListMode = .grouped

    private var isKey: Bool {
        controlActiveState == .key
    }

    @State private var isWindowVisible = true
    @State private var isScreenAsleep = false
    @State private var isScreenLocked = false

    private var isViewing: Bool {
        ViewingConditions(
            isKeyWindow: isKey,
            isActive: scenePhase == .active,
            isWindowVisible: isWindowVisible,
            isScreenAsleep: isScreenAsleep,
            isScreenLocked: isScreenLocked
        ).isViewing
    }

    private static func keyWindowIsVisible() -> Bool {
        NSApp.keyWindow?.occlusionState.contains(.visible) ?? true
    }

    var body: some View {
        FeedStatusView(
            state: model.feedState,
            store: model.fleet?.storeDescription,
            isEmpty: model.fleet?.isEmpty ?? true,
            executablePath: model.executablePath,
            showsInstallHint: model.showsInstallHint,
            canRetry: model.fleet?.canRetry ?? false,
            retry: { model.fleet?.retryFailed() },
            content: {
                if let fleet = model.fleet {
                    split(fleet)
                }
            }
        )
        .frame(minWidth: 640, minHeight: 400)
        .toolbar {
            ToolbarItem(placement: .primaryAction) { MachinePicker() }
        }
        .keyWindowShortcutContext(ShortcutCenter.shared.chatsContext, isActive: isKey) { action, _ in
            perform(action)
        }
        .onChange(of: isViewing, initial: true) { _, viewing in
            model.isViewing = viewing
        }
        .onDisappear {
            model.isViewing = false
        }
        .onReceive(NotificationCenter.default.publisher(for: NSWindow.didChangeOcclusionStateNotification)) { _ in
            isWindowVisible = Self.keyWindowIsVisible()
        }
        .onReceive(NSWorkspace.shared.notificationCenter.publisher(for: NSWorkspace.screensDidSleepNotification)) { _ in
            isScreenAsleep = true
        }
        .onReceive(NSWorkspace.shared.notificationCenter.publisher(for: NSWorkspace.screensDidWakeNotification)) { _ in
            isScreenAsleep = false
        }
        .onReceive(DistributedNotificationCenter.default().publisher(for: .init("com.apple.screenIsLocked"))) { _ in
            isScreenLocked = true
        }
        .onReceive(DistributedNotificationCenter.default().publisher(for: .init("com.apple.screenIsUnlocked"))) { _ in
            isScreenLocked = false
            isWindowVisible = Self.keyWindowIsVisible()
        }
    }

    private func split(_ fleet: Fleet) -> some View {
        let sections = fleet.sections(mode: listMode)
        return NavigationSplitView {
            ConversationListView(
                sections: sections,
                mode: listMode,
                selection: Binding(get: { fleet.selectedId }, set: { select($0, in: fleet) })
            )
            .overlay {
                if sections.isEmpty {
                    ContentUnavailableView(fleet.tab.emptyTitle, systemImage: fleet.tab.symbol)
                }
            }
            .safeAreaInset(edge: .top, spacing: 0) {
                tabPicker(fleet)
            }
            .navigationSplitViewColumnWidth(min: 220, ideal: 280, max: 420)
        } detail: {
            if let selected = fleet.selected {
                ConversationDetailView(
                    conversation: selected.conversation,
                    thread: selected.thread,
                    machine: selected.machine,
                    attachmentSource: selected.attachments,
                    loadOlder: { Task { await fleet.loadOlder() } },
                    retry: { select(selected.id, in: fleet, retry: true) }
                )
                .id(selected.id)
            } else {
                ContentUnavailableView("Select a conversation", systemImage: "bubble.left.and.bubble.right")
            }
        }
    }

    private func tabPicker(_ fleet: Fleet) -> some View {
        Picker("Conversations", selection: Binding(get: { fleet.tab }, set: { show($0, in: fleet) })) {
            ForEach(ConversationTab.allCases, id: \.self) { tab in
                Text(tab.title).tag(tab)
            }
        }
        .pickerStyle(.segmented)
        .labelsHidden()
        .padding(.horizontal, 10)
        .padding(.vertical, 6)
    }

    private func show(_ tab: ConversationTab, in fleet: Fleet) {
        guard tab != fleet.tab else { return }
        fleet.show(tab)
    }

    private func select(_ conversationId: String?, in fleet: Fleet, retry: Bool = false) {
        guard retry || conversationId != fleet.selectedId else { return }
        Task { await fleet.select(conversationId) }
    }

    private func perform(_ action: ChatsAction) {
        switch action {
        case .showGrouped:
            listMode = .grouped
        case .showRecent:
            listMode = .recent
        case .toggleListMode:
            listMode = listMode == .grouped ? .recent : .grouped
        case .nextConversation:
            move(by: 1)
        case .previousConversation:
            move(by: -1)
        case .nextWithNew:
            selectNextWithNew()
        case .loadOlder:
            if let fleet = model.fleet {
                Task { await fleet.loadOlder() }
            }
        }
    }

    private func move(by offset: Int) {
        guard let fleet = model.fleet,
              let target = ListNavigation.step(from: fleet.selectedId, by: offset, in: fleet.sections(mode: listMode))
        else { return }
        select(target, in: fleet)
    }

    private func selectNextWithNew() {
        guard let fleet = model.fleet,
              let next = ListNavigation.nextWithNew(after: fleet.selectedId, in: fleet.sections(mode: listMode))
        else { return }
        select(next, in: fleet)
    }
}

struct MachinePicker: View {
    @Environment(AppModel.self) private var model

    var body: some View {
        Picker("Machine", selection: Binding(get: { model.machineChoice }, set: model.showMachine)) {
            Text(MachineChoice.local.title).tag(MachineChoice.local)
            ForEach(model.remoteHosts) { host in
                Text(verbatim: host.destination).tag(MachineChoice.host(host.destination))
            }
            Text(MachineChoice.all.title).tag(MachineChoice.all)
        }
        .pickerStyle(.menu)
    }
}
