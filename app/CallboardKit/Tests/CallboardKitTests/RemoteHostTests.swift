import CallboardKit
import Foundation
import Testing

@Suite("RemoteHost")
struct RemoteHostTests {
    @Test(arguments: [
        "",
        "-studio",
        "my studio",
        "studio\n",
        "studio\u{0000}",
        "studio|local",
        "@studio",
        "alex@",
        "alex@-studio"
    ])
    func rejectsInvalidSSHDestinations(_ destination: String) {
        #expect(throws: (any Error).self) { try RemoteHost(destination: destination) }
    }

    @Test func hostRoundTripsWithItsOverride() throws {
        let host = try RemoteHost(destination: "alex@studio", callboardPath: "~/local tools/callboard")
        let data = try JSONEncoder().encode(host)
        #expect(try JSONDecoder().decode(RemoteHost.self, from: data) == host)
    }

    @Test func storedHostsUseTheSameValidation() {
        let data = Data(#"{"destination":"-studio"}"#.utf8)
        #expect(throws: (any Error).self) { try JSONDecoder().decode(RemoteHost.self, from: data) }
    }

    @Test func acceptsSSHURIsWithAUserAndPort() throws {
        let destination = "ssh://alex@studio:2222/"
        let host = try RemoteHost(destination: destination)
        #expect(MachineChoice(rawValue: "host:" + host.destination) == .host(destination))
    }

    @Test(arguments: ["ssh://studio/work", "ssh://alex@studio:bad", "ssh://studio:0"])
    func rejectsUnsupportedSSHURIs(_ destination: String) {
        #expect(throws: (any Error).self) { try RemoteHost(destination: destination) }
    }

    @Test(arguments: [MachineChoice.local, .host("alex@studio"), .all])
    func machineChoicesRoundTrip(_ choice: MachineChoice) {
        #expect(MachineChoice(rawValue: choice.rawValue) == choice)
    }

    @Test func settingsSelectOnlyTheRequestedDestinationAndFallBackAfterRemoval() throws {
        let studio = try RemoteHost(destination: "studio")
        let laptop = try RemoteHost(destination: "laptop")
        let single = MachineSettings(hosts: [studio, laptop, studio], choice: .host("studio"))
        #expect(single.hosts == [studio, laptop])
        #expect(single.selectedHosts == [studio])
        let fallback = MachineSettings(hosts: [laptop], choice: single.choice)
        #expect(fallback.choice == .local)
        #expect(fallback.includesLocal)
    }

    @Test func loadingSettingsKeepsValidHostsWhenAnEntryIsInvalid() {
        let data = Data(#"[{"destination":"studio"},{"destination":"alex@"},{"destination":"laptop"}]"#.utf8)
        let restored = MachineSettings(savedHosts: data, savedChoice: "host:alex@")
        #expect(restored.hosts.map(\.destination) == ["studio", "laptop"])
        #expect(restored.choice == .local)
    }

    @Test func editingTheSelectedHostFollowsTheNewDestination() throws {
        let studio = try RemoteHost(destination: "studio")
        let laptop = try RemoteHost(destination: "laptop")
        let combined = MachineSettings(hosts: [studio], choice: .all)
        #expect(combined.includesLocal && combined.selectedHosts == [studio])
        let selected = MachineSettings(hosts: [studio], choice: .host("studio"))
        let updated = try selected.updating(laptop, replacing: studio.id)
        #expect(updated.choice == .host("laptop"))
        #expect(updated.hosts == [laptop])
        #expect(throws: (any Error).self) { try updated.updating(laptop, replacing: nil) }
    }
}
