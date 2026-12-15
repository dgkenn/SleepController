import SwiftUI

/// Settings: which HomeKit room is where you work (WorkRoomAir.swift). Its air is checked in the
/// day; stale air (CO2 over ~1000 ppm) brings an "open a window" notification, a few a day at most.
struct WorkRoomSection: View {
    @State private var rooms: [String] = []
    @State private var room = WorkRoomAir.shared.roomName ?? ""
    @State private var result: String?

    var body: some View {
        let _ = PerfProbe.render("WorkRoomSection")
        Section {
            if rooms.isEmpty {
                Text("No HomeKit room with a temperature, humidity or CO2 sensor found.")
                    .font(.footnote).foregroundStyle(.secondary)
            } else {
                Picker("Work room sensor", selection: $room) {
                    Text("None").tag("")
                    ForEach(rooms, id: \.self) { Text($0).tag($0) }
                }
                .accessibilityIdentifier("settings.workRoom")
                .onChange(of: room) { _, new in
                    WorkRoomAir.shared.roomName = new.isEmpty ? nil : new
                    guard !new.isEmpty else {
                        result = nil
                        return
                    }
                    Task { result = await WorkRoomAir.shared.sync() }
                }
                if let r = result { Text(r).font(.footnote) }
            }
        } header: {
            Text("Where you work")
        } footer: {
            Text("Its CO2, temperature and humidity show in Today. Above ~1000 ppm CO2 you get an “open a window” nudge (at most every 90 minutes, four a day, 8:00–20:00). It never changes the bed.")
        }
        .task { rooms = await RoomSensors.shared.rooms() }
    }
}
