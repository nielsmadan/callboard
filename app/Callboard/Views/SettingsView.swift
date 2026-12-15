import AppKit
import CallboardKit
import ShortcutKit
import ShortcutKitUI
import SwiftUI

struct SettingsView: View {
    var body: some View {
        TabView {
            GeneralSettingsView()
                .tabItem { Label("General", systemImage: "gear") }
            MachinesSettingsView()
                .tabItem { Label("Other Machines", systemImage: "desktopcomputer") }
            ShortcutsSettingsView()
                .tabItem { Label("Shortcuts", systemImage: "keyboard") }
        }
        .frame(width: 560, height: 420)
    }
}

struct GeneralSettingsView: View {
    @Environment(AppModel.self) private var model
    @AppStorage(AppStorageKeys.listMode) private var listMode: ListMode = .grouped
    @AppStorage(AppStorageKeys.callboardPath) private var callboardPath = ""
    @AppStorage(AppStorageKeys.storeFolder) private var storeFolder = ""
    @State private var pathDraft = ""
    @State private var folderDraft = ""
    @FocusState private var focus: Field?

    private enum Field { case path, folder }

    var body: some View {
        Form {
            Picker("List mode", selection: $listMode) {
                Text("Groups and direct messages").tag(ListMode.grouped)
                Text("Most recent first").tag(ListMode.recent)
            }
            Section("callboard executable") {
                HStack {
                    TextField("Path", text: $pathDraft, prompt: Text("Automatic"))
                        .focused($focus, equals: .path)
                        .onSubmit { callboardPath = pathDraft }
                    Button("Choose…") { chooseExecutable() }
                }
                Text(verbatim: resolvedText)
                    .font(.callout)
                    .foregroundStyle(.secondary)
                    .textSelection(.enabled)
            }
            Section("Store folder (XDG_DATA_HOME)") {
                HStack {
                    TextField("Folder", text: $folderDraft, prompt: Text("Default"))
                        .focused($focus, equals: .folder)
                        .onSubmit { storeFolder = folderDraft }
                    Button("Choose…") { chooseFolder() }
                    Button("Use default") {
                        storeFolder = ""
                        folderDraft = ""
                    }
                    .disabled(storeFolder.isEmpty)
                }
            }
        }
        .formStyle(.grouped)
        .onAppear {
            pathDraft = callboardPath
            folderDraft = storeFolder
        }
        .onDisappear {
            callboardPath = pathDraft
            storeFolder = folderDraft
        }
        .onChange(of: focus) { previous, _ in
            switch previous {
            case .path: callboardPath = pathDraft
            case .folder: storeFolder = folderDraft
            case nil: break
            }
        }
    }

    private var resolvedText: String {
        model.executablePath.map { "Using \($0)" } ?? "callboard not found"
    }

    private func chooseExecutable() {
        let panel = NSOpenPanel()
        panel.canChooseFiles = true
        panel.canChooseDirectories = false
        panel.allowsMultipleSelection = false
        panel.treatsFilePackagesAsDirectories = true
        panel.showsHiddenFiles = true
        if panel.runModal() == .OK, let url = panel.url {
            callboardPath = url.path
            pathDraft = url.path
        }
    }

    private func chooseFolder() {
        let panel = NSOpenPanel()
        panel.canChooseFiles = false
        panel.canChooseDirectories = true
        panel.canCreateDirectories = true
        panel.allowsMultipleSelection = false
        if panel.runModal() == .OK, let url = panel.url {
            storeFolder = url.path
            folderDraft = url.path
        }
    }
}

private struct MachinesSettingsView: View {
    @Environment(AppModel.self) private var model
    @State private var edit: HostEdit?

    private struct HostEdit: Identifiable {
        let host: RemoteHost?
        var id: String { host?.id ?? "" }
    }

    var body: some View {
        Form {
            Section("SSH hosts") {
                ForEach(model.remoteHosts) { host in
                    HStack {
                        VStack(alignment: .leading) {
                            Text(verbatim: host.destination)
                            if let path = host.callboardPath {
                                Text(verbatim: path)
                                    .font(.caption)
                                    .foregroundStyle(.secondary)
                            }
                        }
                        Spacer()
                        Button("Edit…") { edit = HostEdit(host: host) }
                            .accessibilityLabel("Edit \(host.destination)")
                        Button("Remove", role: .destructive) {
                            let remaining = model.remoteHosts.filter { $0.id != host.id }
                            model.saveMachines(MachineSettings(hosts: remaining, choice: model.machineChoice))
                        }
                        .accessibilityLabel("Remove \(host.destination)")
                    }
                }
                Button("Add Machine…", systemImage: "plus") { edit = HostEdit(host: nil) }
            }
        }
        .formStyle(.grouped)
        .sheet(item: $edit) { entry in
            HostEditor(host: entry.host) { host in
                let updated = try model.machines.updating(host, replacing: entry.host?.id)
                model.saveMachines(updated)
                edit = nil
            } cancel: {
                edit = nil
            }
        }
    }
}

private struct HostEditor: View {
    let host: RemoteHost?
    let save: (RemoteHost) throws -> Void
    let cancel: () -> Void
    @State private var destination: String
    @State private var path: String
    @State private var failure: String?

    init(host: RemoteHost?, save: @escaping (RemoteHost) throws -> Void, cancel: @escaping () -> Void) {
        self.host = host
        self.save = save
        self.cancel = cancel
        _destination = State(initialValue: host?.destination ?? "")
        _path = State(initialValue: host?.callboardPath ?? "")
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 16) {
            Text(host == nil ? "Add Machine" : "Edit Machine").font(.headline)
            Form {
                TextField("SSH destination", text: $destination, prompt: Text("studio or alex@studio"))
                TextField("callboard path", text: $path, prompt: Text("Automatic"))
            }
            if let failure {
                Text(verbatim: failure)
                    .font(.callout)
                    .foregroundStyle(.red)
            }
            HStack {
                Spacer()
                Button("Cancel", action: cancel).keyboardShortcut(.cancelAction)
                Button("Save", action: submit).keyboardShortcut(.defaultAction)
            }
        }
        .padding(20)
        .frame(width: 420)
    }

    private func submit() {
        do {
            let updated = try RemoteHost(destination: destination, callboardPath: path)
            try save(updated)
        } catch {
            failure = error.localizedDescription
        }
    }
}

struct ShortcutsSettingsView: View {
    var body: some View {
        Form {
            Section("Display") {
                HintPreferencesView(registry: ShortcutCenter.shared.registry)
            }
            KeyBindingsView(
                registry: ShortcutCenter.shared.registry,
                style: .regular,
                presentation: .embedded,
                showsDescriptions: true
            )
        }
        .formStyle(.grouped)
    }
}
