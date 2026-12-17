import AVFoundation
import Foundation
import Observation
import WatchConnectivity

/// Settings > "Your data": how each data source stands on this phone (allowed, off, blocked),
/// joined with what the bed's computer actually received in the last 7 days (`GET /coverage`).
/// Looking never asks for anything; each row's button asks at that moment
/// (Views/YourDataView.swift).
@MainActor
@Observable
final class DataSourcesModel {
    static let shared = DataSourcesModel()

    var sources: [DataSource] = []
    var report: CoverageReport?
    /// Essential sources still off: "Finish setup (n left)". Remembered between launches so
    /// the Bed tab's row doesn't flicker in.
    var left: Int = Store.shared.defaults.integer(forKey: "setup.left")
    private var reportAt: Date?

    func refresh(force: Bool = false) async {
        var out: [DataSource] = []
        out.append(await health())
        out.append(watch())
        out.append(await notifications())
        out.append(eight())
        out.append(microphone())
        out.append(bedroom())
        out.append(home())
        sources = out
        left = CoverageMath.left(out)
        Store.shared.defaults.set(left, forKey: "setup.left")
        var stale = true
        if let at = reportAt, Date().timeIntervalSince(at) < 300 { stale = false }
        if force || stale {
            reportAt = Date()
            if let r = try? await APIClient.shared.coverage() { report = r }
        }
    }

    func source(_ id: String) -> DataSource? {
        sources.first { $0.id == id }
    }

    // MARK: each source

    private func health() async -> DataSource {
        var state = SourceState.on
        if !HealthSync.shared.available {
            state = .unavailable
        } else if await HealthSync.shared.needsAuthorization() {
            state = .off
        }
        return DataSource(
            id: "health", title: "Apple Health", symbol: "heart.text.square.fill",
            unlocks: "Sleep stages, heart rate, breathing and daylight: what your bed learns from every night, and today's readiness.",
            state: state, essential: true, feedSource: "health")
    }

    private func watch() -> DataSource {
        var state = SourceState.unavailable
        if WCSession.isSupported(), WCSession.default.isPaired {
            state = WCSession.default.isWatchAppInstalled ? .on : .off
        }
        return DataSource(
            id: "watch", title: "Apple Watch", symbol: "applewatch",
            unlocks: "Sleep tracking and wrist temperature: unlocks your nightly temperature trend and warmer starts on cold nights, and lets the bed follow your heart rate while you sleep.",
            state: state, essential: true, feedSource: "watch")
    }

    private func notifications() async -> DataSource {
        let state = await PermissionAsk.notificationState()
        return DataSource(
            id: "notifications", title: "Notifications", symbol: "bell.badge.fill",
            unlocks: "Your alarm with Snooze on the lock screen, and the ten-second check-ins you answer without opening the app.",
            state: state, essential: true, feedSource: nil)
    }

    private func eight() -> DataSource {
        DataSource(
            id: "eight", title: "Eight Sleep sign-in", symbol: "bed.double.fill",
            unlocks: "Lets this phone change the bed itself when your bed's computer is off.",
            state: EightModel.shared.signedIn ? .on : .off, essential: true, feedSource: nil)
    }

    private func microphone() -> DataSource {
        var state = SourceState.off
        switch AVAudioApplication.shared.recordPermission {
        case .granted: state = .on
        case .denied: state = .blocked
        default: state = .off
        }
        return DataSource(
            id: "microphone", title: "Microphone on the nightstand", symbol: "mic.fill",
            unlocks: "Hears snoring, coughing and sudden noises overnight, so a noise that woke you isn't blamed on the bed. Only labels leave the phone, never sound.",
            state: state, essential: false, feedSource: "microphone")
    }

    private func bedroom() -> DataSource {
        #if canImport(HomeKit)
        let state: SourceState = RoomSensors.shared.roomName == nil ? .off : .on
        #else
        let state: SourceState = .unavailable
        #endif
        return DataSource(
            id: "homekit", title: "Bedroom sensor (HomeKit)", symbol: "thermometer.medium",
            unlocks: "The room's temperature and humidity, so the bed knows what it is working against.",
            state: state, essential: false, feedSource: "homekit")
    }

    private func home() -> DataSource {
        DataSource(
            id: "home", title: "Home or away", symbol: "house.fill",
            unlocks: "Lights dim for bed when you're home, and the bed rests on nights away. Works without your location: you're home when your bed's computer answers on your Wi-Fi.",
            state: .on, essential: false, feedSource: "home")
    }

    // MARK: asking (only ever from a button)

    func askHealth() async {
        try? await HealthSync.shared.requestAuthorization()
        HealthSync.shared.enableBackgroundDelivery()
        _ = await HealthSync.shared.sync()
        await refresh(force: true)
    }

    func askNotifications() async {
        _ = await PermissionAsk.notifications()
        await CheckinNotifications.shared.plan(force: true)
        await refresh()
    }

    func askMicrophone() async {
        if PermissionAsk.canAsk {
            _ = await AVAudioApplication.requestRecordPermission()
        }
        await refresh()
    }

    func sendToWatch() async {
        WatchBridge.shared.pushConfig()
        await refresh()
    }
}
