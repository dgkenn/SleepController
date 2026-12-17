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
    func activate() {
        for r in manager.monitoredRegions where r.identifier == regionID {
            manager.requestState(for: r)
        }
        if !isSet { Store.shared.atHome = nil }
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

    func clearHome() {
        for r in manager.monitoredRegions where r.identifier == regionID {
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
        report(atHome: true)
    }

    func locationManager(_ m: CLLocationManager, didFailWithError error: Error) {}

    func locationManager(_ m: CLLocationManager, didEnterRegion region: CLRegion) {
        if region.identifier == regionID { report(atHome: true) }
    }

    func locationManager(_ m: CLLocationManager, didExitRegion region: CLRegion) {
        if region.identifier == regionID { report(atHome: false) }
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
        Task { try? await APIClient.shared.presence(atHome: atHome, source: "phone") }
    }
}
