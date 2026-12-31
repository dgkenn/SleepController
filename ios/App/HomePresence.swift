import CoreLocation
import Foundation

/// Arriving home / leaving, for the box (POST /presence): a geofence around home, so it works
/// with the app closed (iOS relaunches it for region events). Home is set once with
/// "This is home" in Settings; nothing else about your location is kept or sent, only
/// "home" / "away". docs/HOME_BASE.md.
final class HomePresence: NSObject, CLLocationManagerDelegate, @unchecked Sendable {
    static let shared = HomePresence()
    private let manager = CLLocationManager()
    private let regionID = "sleepctl.home"
    /// A wider ring around the same place: "nearly home" (Shared/HeadingHome.swift).
    private let nearID = "sleepctl.near"
    private let radius: CLLocationDistance = 150
    private var pendingSetHome = false

    var isSet: Bool { manager.monitoredRegions.contains { $0.identifier == regionID } }
    var authorization: CLAuthorizationStatus { manager.authorizationStatus }

    override init() {
        super.init()
        manager.delegate = self
    }

    /// Call at launch: re-attaches the delegate so region events reach us, and asks iOS
    /// whether we are inside home now (the app's address choice follows it: Store.atHome).
    /// `monitoredRegions` is a synchronous trip to locationd: read off the main thread, or a
    /// cold launch stalls (2026-12-17 CI: a 14 s main-thread stall, cold open 10 s -> 30 s).
    func activate() {
        _ = manager
        DispatchQueue.global(qos: .utility).async {
            let home = self.manager.monitoredRegions.first { $0.identifier == self.regionID }
            DispatchQueue.main.async {
                if let home {
                    self.manager.requestState(for: home)
                    self.watchNear(home)      // homes set before the ring existed
                } else if Store.shared.atHome != nil {
                    Store.shared.atHome = nil
                }
            }
        }
    }

    /// "This is home": ask for Always, then put a 150 m geofence here.
    func setHomeHere() {
        pendingSetHome = true
        if manager.authorizationStatus == .notDetermined {
            manager.requestWhenInUseAuthorization()
        } else if manager.authorizationStatus == .authorizedWhenInUse {
            manager.requestAlwaysAuthorization()
            manager.requestLocation()
        } else {
            manager.requestLocation()
        }
    }

    private func watchNear(_ home: CLRegion) {
        guard let c = home as? CLCircularRegion,
              !manager.monitoredRegions.contains(where: { $0.identifier == nearID }) else { return }
        let ring = CLCircularRegion(center: c.center, radius: HeadingHome.ringMeters, identifier: nearID)
        ring.notifyOnEntry = true
        ring.notifyOnExit = false
        manager.startMonitoring(for: ring)
    }

    func clearHome() {
        for r in manager.monitoredRegions where r.identifier == regionID || r.identifier == nearID {
            manager.stopMonitoring(for: r)
        }
        Store.shared.atHome = nil
    }

    // MARK: delegate

    func locationManagerDidChangeAuthorization(_ m: CLLocationManager) {
        guard pendingSetHome else { return }
        if m.authorizationStatus == .authorizedWhenInUse { m.requestAlwaysAuthorization() }
        if m.authorizationStatus == .authorizedWhenInUse || m.authorizationStatus == .authorizedAlways {
            m.requestLocation()
        }
    }

    func locationManager(_ m: CLLocationManager, didUpdateLocations locations: [CLLocation]) {
        guard pendingSetHome, let loc = locations.last else { return }
        pendingSetHome = false
        clearHome()
        let region = CLCircularRegion(center: loc.coordinate, radius: radius, identifier: regionID)
        region.notifyOnEntry = true
        region.notifyOnExit = true
        m.startMonitoring(for: region)
        watchNear(region)
        report(atHome: true)
    }

    func locationManager(_ m: CLLocationManager, didFailWithError error: Error) {}

    func locationManager(_ m: CLLocationManager, didEnterRegion region: CLRegion) {
        if region.identifier == regionID { report(atHome: true) }
        if region.identifier == regionID || region.identifier == nearID {
            Task { await HeadingHomeOffer.comingHome() }
        }
    }

    func locationManager(_ m: CLLocationManager, didExitRegion region: CLRegion) {
        if region.identifier == regionID {
            HeadingHomeOffer.leftHome()
            report(atHome: false)
        }
    }

    /// The answer to `requestState` at launch: kept for the address choice, not sent to the box
    /// (entering and leaving are).
    func locationManager(_ m: CLLocationManager, didDetermineState state: CLRegionState,
                         for region: CLRegion) {
        guard region.identifier == regionID else { return }
        switch state {
        case .inside: Store.shared.atHome = true
        case .outside: Store.shared.atHome = false
        default: break
        }
    }

    private func report(atHome: Bool) {
        Store.shared.atHome = atHome
        if !atHome {
            Task { @MainActor in LiveNight.endNow() }
        }
        Task { try? await APIClient.shared.presence(atHome: atHome, source: "phone") }
    }
}
