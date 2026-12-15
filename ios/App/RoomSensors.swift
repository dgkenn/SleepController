import Foundation
#if canImport(HomeKit)
import HomeKit
#endif

/// The bedroom's temperature, humidity and CO2 from HomeKit (a thermostat, an Eve / Aqara
/// sensor, a HomePod's sensor, an air-quality monitor), sent to the box (POST /room/climate)
/// whenever the app runs or refreshes in the background, and every 10 minutes overnight while
/// the nightstand phone listens. The room is picked once in Settings. Needs the HomeKit capability, which
/// only the TestFlight build carries; a sideloaded build finds no homes and does nothing.
final class RoomSensors: NSObject, @unchecked Sendable {
    static let shared = RoomSensors()
    private let roomKey = "homekit.room"

    var roomName: String? {
        get { UserDefaults.standard.string(forKey: roomKey) }
        set { UserDefaults.standard.set(newValue, forKey: roomKey) }
    }

    #if canImport(HomeKit)
    private var manager: HMHomeManager?
    private var loaded = false

    @MainActor
    func homes() async -> [HMHome] {      // also the work room's (WorkRoomAir.swift)
        if manager == nil {
            manager = HMHomeManager()
            manager?.delegate = self
        }
        // Without the HomeKit capability the homes never load: give up after 5 s.
        for _ in 0..<25 where !loaded {
            try? await Task.sleep(nanoseconds: 200_000_000)
        }
        return manager?.homes ?? []
    }

    /// Room names that have a temperature, humidity or CO2 sensor.
    @MainActor
    func rooms() async -> [String] {
        var out: [String] = []
        for h in await homes() {
            for r in h.rooms where !sensors(in: r).isEmpty { out.append(r.name) }
        }
        return out
    }

    func sensors(in room: HMRoom) -> [HMCharacteristic] {
        let types: Set<String> = [HMCharacteristicTypeCurrentTemperature,
                                  HMCharacteristicTypeCurrentRelativeHumidity,
                                  HMCharacteristicTypeCarbonDioxideLevel]
        return room.accessories.flatMap { $0.services }.flatMap { $0.characteristics }
            .filter { types.contains($0.characteristicType) }
    }

    /// Read the chosen room and send it to the box. Returns a one-line result.
    @MainActor
    @discardableResult
    func sync() async -> String {
        guard let name = roomName else { return "No room chosen" }
        guard let room = await homes().flatMap({ $0.rooms }).first(where: { $0.name == name })
        else { return "Room not found" }
        var tempC: Double?
        var rh: Double?
        var co2: Double?
        for c in sensors(in: room) {
            try? await c.readValue()
            guard let v = (c.value as? NSNumber)?.doubleValue else { continue }
            if c.characteristicType == HMCharacteristicTypeCurrentTemperature { tempC = tempC ?? v }
            if c.characteristicType == HMCharacteristicTypeCurrentRelativeHumidity { rh = rh ?? v }
            if c.characteristicType == HMCharacteristicTypeCarbonDioxideLevel { co2 = co2 ?? v }
        }
        guard tempC != nil || rh != nil || co2 != nil else { return "No reading" }
        let f = tempC.map { $0 * 9 / 5 + 32 }
        do {
            try await APIClient.shared.roomClimate(tempF: f, humidity: rh, co2: co2)
            return "Sent " + [f.map { String(format: "%.1f°F", $0) }, rh.map { String(format: "%.0f%%", $0) },
                              co2.map { String(format: "%.0f ppm CO2", $0) }]
                .compactMap { $0 }.joined(separator: ", ")
        } catch {
            return error.localizedDescription
        }
    }
    #else
    func rooms() async -> [String] { [] }
    @discardableResult func sync() async -> String { "HomeKit is not available" }
    #endif
}

#if canImport(HomeKit)
extension RoomSensors: HMHomeManagerDelegate {
    func homeManagerDidUpdateHomes(_ manager: HMHomeManager) {
        loaded = true
    }
}
#endif
