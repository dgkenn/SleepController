import SwiftUI

/// Settings: where home is (for arriving / leaving) and which HomeKit room is the bedroom.
struct HomeAndBedroomSection: View {
    @State private var homeSet = HomePresence.shared.isSet
    @State private var rooms: [String] = []
    @State private var room = RoomSensors.shared.roomName ?? ""
    @State private var roomResult: String?

    var body: some View {
        let _ = PerfProbe.render("HomeAndBedroomSection")
        Section {
            if homeSet {
                LabeledContent("Home", value: "set")
                Button("Clear home", role: .destructive) {
                    HomePresence.shared.clearHome()
                    homeSet = false
                }
            } else {
                Button("This is home") {
                    guard PermissionAsk.canAsk else { return }   // asks for your location
                    HomePresence.shared.setHomeHere()
                    Task {
                        try? await Task.sleep(nanoseconds: 4_000_000_000)
                        homeSet = HomePresence.shared.isSet
                    }
                }
            }
            if rooms.isEmpty {
                Text("No HomeKit room with a temperature or humidity sensor found.")
                    .font(.footnote).foregroundStyle(.secondary)
            } else {
                Picker("Bedroom sensor", selection: $room) {
                    Text("None").tag("")
                    ForEach(rooms, id: \.self) { Text($0).tag($0) }
                }
                .onChange(of: room) { _, new in
                    RoomSensors.shared.roomName = new.isEmpty ? nil : new
                    Task { roomResult = await RoomSensors.shared.sync() }
                }
                if let r = roomResult { Text(r).font(.footnote) }
            }
        } header: {
            Text("Home and bedroom")
        } footer: {
            Text("“This is home” lets the phone notice you arriving or leaving with the app closed: lights dim for bed when it's time, and the bed rests on nights away. Only “home” or “away” is sent, never where you are. The bedroom sensor tells the bed how warm and humid the room is.")
        }
        .task { rooms = await RoomSensors.shared.rooms() }
    }
}
