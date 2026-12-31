import CallboardKit
import Foundation
import Observation

private extension FeedConfiguration {
    init(defaults: UserDefaults) {
        self.init(
            callboardPath: defaults.string(forKey: AppStorageKeys.callboardPath),
            storeFolder: defaults.string(forKey: AppStorageKeys.storeFolder),
            home: FileManager.default.homeDirectoryForCurrentUser.path
        )
    }
}

@MainActor @Observable
final class AppModel {
    static let shared = AppModel()

    private struct Configuration: Equatable {
        let local: FeedConfiguration?
        let remote: [RemoteHost]
    }

    private(set) var fleet: Fleet?
    private(set) var machines = MachineSettings(hosts: [], choice: .local)
    private var executable: Resolution?
    private var localSettings: FeedConfiguration?
    var isViewing = false {
        didSet { fleet?.isViewing = isViewing }
    }

    @ObservationIgnored private let defaults: UserDefaults
    @ObservationIgnored private var configuration: Configuration?
    @ObservationIgnored private var localRecovery: Task<Void, Never>?
    @ObservationIgnored private var savingMachines = false

    private init(defaults: UserDefaults = .standard) {
        self.defaults = defaults
    }

    var feedState: FeedState {
        fleet?.state ?? .starting
    }

    var remoteHosts: [RemoteHost] { machines.hosts }
    var machineChoice: MachineChoice { machines.choice }

    var showsInstallHint: Bool {
        let localOnly = machineChoice == .local || (machineChoice == .all && remoteHosts.isEmpty)
        return localOnly && (localSettings?.problem?.pointsToExecutable ?? true)
    }

    var executablePath: String? {
        guard case let .found(url) = executable else { return nil }
        return url.path
    }

    func start() {
        _ = NotificationCenter.default.addObserver(
            forName: UserDefaults.didChangeNotification,
            object: defaults,
            queue: .main
        ) { _ in
            MainActor.assumeIsolated { AppModel.shared.applyConfiguration() }
        }
        applyConfiguration()
    }

    func showMachine(_ choice: MachineChoice) {
        defaults.set(choice.rawValue, forKey: AppStorageKeys.machineChoice)
        applyConfiguration()
        retryFeeds()
    }

    func retryFeeds() {
        fleet?.retryFailed(locatingLocal: locateLocal)
    }

    func retryHistory() {
        fleet?.retryHistory(locatingLocal: locateLocal)
    }

    func saveMachines(_ settings: MachineSettings) {
        guard let data = try? JSONEncoder().encode(settings.hosts) else { return }
        savingMachines = true
        defaults.set(data, forKey: AppStorageKeys.remoteHosts)
        defaults.set(settings.choice.rawValue, forKey: AppStorageKeys.machineChoice)
        savingMachines = false
        applyConfiguration()
    }

    private func applyConfiguration() {
        guard !savingMachines else { return }
        let machines = MachineSettings(
            savedHosts: defaults.data(forKey: AppStorageKeys.remoteHosts),
            savedChoice: defaults.string(forKey: AppStorageKeys.machineChoice)
        )
        if self.machines != machines { self.machines = machines }

        let settings = FeedConfiguration(defaults: defaults)
        let next = Configuration(local: machines.includesLocal ? settings : nil, remote: machines.selectedHosts)
        if localSettings != settings || (next != configuration && next.local != nil) {
            localSettings = settings
            executable = Self.resolve(settings)
        }
        guard next != configuration else { return }
        configuration = next
        startFleet(next)
    }

    private func startFleet(_ configuration: Configuration) {
        let local = configuration.local.flatMap { settings -> MachineFeed? in
            guard settings.problem == nil, case let .found(url) = executable else { return nil }
            return makeFeed(command: CallboardCommand(executable: url, environment: settings.environment))
        }
        let problem = configuration.local.flatMap { settings -> String? in
            if let error = settings.problem { return error.localizedDescription }
            if case let .notFound(searched) = executable {
                return CallboardError.executableNotFound(searched: searched).localizedDescription
            }
            return nil
        }
        let remotes = configuration.remote.map { makeFeed(command: CallboardCommand(ssh: $0)) }
        let next = fleet ?? Fleet()
        next.update(local.map { [$0] + remotes } ?? remotes, localFailure: problem)
        next.isViewing = isViewing
        next.start()
        fleet = next
        if let problem { LogManager.log(.error, .feed, problem) }
        localRecovery?.cancel()
        localRecovery = nil
        if local == nil, let settings = configuration.local, settings.problem == nil {
            localRecovery = Task { [weak self] in
                guard let recovered = await self?.recoverLocal(settings), !Task.isCancelled else { return }
                next.update([recovered] + remotes)
            }
        }
    }

    private func locateLocal() -> FeedConnection? {
        guard let settings = configuration?.local, settings.problem == nil else { return nil }
        executable = Self.resolve(settings)
        guard case let .found(url) = executable else { return nil }
        return Self.connection(CallboardCommand(executable: url, environment: settings.environment))
    }

    private static func connection(_ command: CallboardCommand) -> FeedConnection {
        FeedConnection(
            command: command,
            reader: CallboardClient(command: command),
            source: CallboardWatch(command: command)
        )
    }

    private static func resolve(_ configuration: FeedConfiguration) -> Resolution {
        let fileManager = FileManager.default
        return ExecutableLocator.resolve(
            override: configuration.callboardPath,
            home: fileManager.homeDirectoryForCurrentUser,
            isExecutable: fileManager.isExecutableFile(atPath:)
        )
    }

    private func recoverLocal(_ configuration: FeedConfiguration) async -> MachineFeed? {
        guard let url = await ExecutableLocator.awaitExecutable(
            every: .seconds(5),
            resolve: { Self.resolve(configuration) },
            report: { resolution in
                if self.executable != resolution { self.executable = resolution }
            }
        ) else { return nil }
        return makeFeed(command: CallboardCommand(executable: url, environment: configuration.environment))
    }

    private func makeFeed(command: CallboardCommand) -> MachineFeed {
        let tracker = LocalViewTracker(defaults: defaults, command: command)
        let connection = Self.connection(command)
        let store = ChatStore(reader: connection.reader, source: connection.source, tracker: tracker)
        return MachineFeed(store: store, command: command)
    }
}
