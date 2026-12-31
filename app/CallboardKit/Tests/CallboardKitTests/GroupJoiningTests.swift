@testable import CallboardKit
import Testing

@Suite("Group joining")
struct GroupJoiningTests {
    @Test(arguments: [
        (GroupJoining(local: .open, pairedMachines: .closed), "Local joining: open, paired machines: closed"),
        (GroupJoining(local: .closed, pairedMachines: .open), "Local joining: closed, paired machines: open"),
        (GroupJoining(local: .unknown, pairedMachines: .unknown), "Local joining: unknown, paired machines: unknown")
    ])
    func labelNamesBothScopes(joining: GroupJoining, label: String) {
        #expect(joining.label == label)
    }

    @Test(arguments: [
        (GroupJoining(local: .open, pairedMachines: .unknown), .open),
        (GroupJoining(local: .closed, pairedMachines: .open), .open),
        (GroupJoining(local: .closed, pairedMachines: .closed), .closed),
        (GroupJoining(local: .closed, pairedMachines: .unknown), .unknown),
        (GroupJoining(local: .unknown, pairedMachines: .unknown), .unknown)
    ] as [(GroupJoining, GroupJoining.Access)])
    func overallIsClosedOnlyWhenBothScopesAre(joining: GroupJoining, overall: GroupJoining.Access) {
        #expect(joining.overall == overall)
    }
}
