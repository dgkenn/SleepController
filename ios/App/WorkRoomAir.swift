import Foundation
import UserNotifications
#if canImport(HomeKit)
import HomeKit
#endif

/// The air where you work: a second HomeKit room (picked in Settings, `WorkRoomSection`), read
/// like the bedroom (RoomSensors.swift) and sent to the box as `POST /room/climate` with
/// `room: "work"` -- stored apart, so it never becomes the bed's room temperature. The box
/// answers with how the air is and, at most every 90 minutes and four times a day, an
/// "open a window" prompt above ~1000 ppm CO2, which this shows as a notification.
/// Needs the HomeKit capability (TestFlight build); a sideloaded build does nothing.
final class WorkRoomAir: @unchecked Sendable {
    static let shared = WorkRoomAir()
    static let boxRoom = "work"
    private let roomKey = "homekit.workRoom"

    var roomName: String? {
        get { UserDefaults.standard.string(forKey: roomKey) }
        set { UserDefaults.standard.set(newValue, forKey: roomKey) }
    }

    /// Read the work room and send it. Returns a one-line result for Settings.
    @MainActor
    @discardableResult
    func sync() async -> String {
        #if canImport(HomeKit)
        guard let name = roomName else { return "No room chosen" }
        let sensors = RoomSensors.shared
        guard let room = await sensors.homes().flatMap({ $0.rooms }).first(where: { $0.name == name })
        else { return "Room not found" }
        var tempC: Double?
        var rh: Double?
        var co2: Double?
        for c in sensors.sensors(in: room) {
            try? await c.readValue()
            guard let v = (c.value as? NSNumber)?.doubleValue else { continue }
            if c.characteristicType == HMCharacteristicTypeCurrentTemperature { tempC = tempC ?? v }
            if c.characteristicType == HMCharacteristicTypeCurrentRelativeHumidity { rh = rh ?? v }
            if c.characteristicType == HMCharacteristicTypeCarbonDioxideLevel { co2 = co2 ?? v }
        }
        guard tempC != nil || rh != nil || co2 != nil else { return "No reading" }
        let f = tempC.map { $0 * 9 / 5 + 32 }
        do {
            let air = try await APIClient.shared.roomAir(room: Self.boxRoom, tempF: f, humidity: rh,
                                                         co2: co2)
            // Settings > Notifications: its switch, and quiet hours
            if let p = air.prompt, LocalNudges.isOn(LocalNotify.workAir),
               !LocalNudges.rules().quiet.contains(Date()) {
                notify(p)
            }
            return air.text ?? "Sent"
        } catch {
            return error.localizedDescription
        }
        #else
        return "HomeKit is not available"
        #endif
    }

    private func notify(_ p: AirPrompt) {
        let c = UNMutableNotificationContent()
        c.title = p.title ?? "Open a window?"
        c.body = p.body ?? "The air where you work is stale."
        c.sound = .default
        // replaces the last one instead of stacking up
        let req = UNNotificationRequest(identifier: "work-air", content: c, trigger: nil)
        UNUserNotificationCenter.current().add(req) { _ in }
    }
}
