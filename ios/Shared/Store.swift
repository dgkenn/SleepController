import Foundation
#if canImport(Security)
import Security
#endif

/// Settings shared by the app, its widget and (via WatchConnectivity) the Watch.
///
/// The box's addresses and the last status live in the App Group's UserDefaults, so the widget
/// can draw without the app running. The login token lives in the Keychain; a copy goes in the
/// App Group for the widget (a sideloaded build may not get a shared Keychain group, but always
/// gets its App Group). Nothing here is ever sent anywhere but the owner's own box.
public final class Store: @unchecked Sendable {
    public static let shared = Store()

    /// LAN through the web server's /api proxy (works on home Wi-Fi).
    public static let defaultLocalURL = "http://192.168.1.163:3000/api"

    /// The simulated box the UI tests run (ios/scripts/fake_box.py, CI only), from the launch
    /// environment. Debug builds only: a TestFlight or sideloaded build never reads it.
    public static let testBox: String? = {
        #if DEBUG
        let v = ProcessInfo.processInfo.environment["SLEEPCTL_UITEST_BOX"] ?? ""
        return v.isEmpty ? nil : v
        #else
        return nil
        #endif
    }()

    public let defaults: UserDefaults
    private let groupID: String?

    public init(groupID: String? = Store.appGroupID()) {
        self.groupID = groupID
        if let g = groupID, let d = UserDefaults(suiteName: g) {
            defaults = d
        } else {
            defaults = .standard
        }
    }

    /// The App Group from Info.plist (`SleepCtlAppGroup`), so a re-signed build that renames the
    /// group only needs its Info.plist changed.
    public static func appGroupID() -> String? {
        Bundle.main.object(forInfoDictionaryKey: "SleepCtlAppGroup") as? String
    }

    // MARK: addresses

    /// Tried in order: home network first, then the remote (Tailscale funnel) address.
    public var localURL: String {
        get { Store.testBox ?? defaults.string(forKey: "localURL") ?? Store.defaultLocalURL }
        set { defaults.set(newValue.trimmingCharacters(in: .whitespacesAndNewlines),
                           forKey: "localURL") }
    }

    public var remoteURL: String {
        get { Store.testBox != nil ? "" : defaults.string(forKey: "remoteURL") ?? "" }
        set { defaults.set(newValue.trimmingCharacters(in: .whitespacesAndNewlines),
                           forKey: "remoteURL") }
    }

    public var baseURLs: [URL] {
        [localURL, remoteURL].compactMap { s in
            let t = s.trimmingCharacters(in: CharacterSet(charactersIn: " /"))
            return t.isEmpty ? nil : URL(string: t)
        }
    }

    /// Home or away, from the "This is home" geofence (HomePresence); nil when no home is set
    /// or it is not known yet. Picks which address the app tries (APIClient.order).
    public var atHome: Bool? {
        get { defaults.object(forKey: "atHome") as? Bool }
        set {
            if let v = newValue { defaults.set(v, forKey: "atHome") } else { defaults.removeObject(forKey: "atHome") }
        }
    }

    /// The address that answered last (tried first next time).
    public var lastGoodURL: String? {
        get { defaults.string(forKey: "lastGoodURL") }
        set { defaults.set(newValue, forKey: "lastGoodURL") }
    }

    // MARK: token

    private let keychainService = "com.dgkenn.sleepctl"
    private let keychainAccount = "dashboard-token"

    public var token: String? {
        get {
            if let t = keychainRead(), !t.isEmpty { return t }
            return defaults.string(forKey: "token")
        }
        set {
            if let t = newValue, !t.isEmpty {
                keychainWrite(t)
                defaults.set(t, forKey: "token")
            } else {
                keychainDelete()
                defaults.removeObject(forKey: "token")
            }
        }
    }

    public var username: String? {
        get { defaults.string(forKey: "username") }
        set { defaults.set(newValue, forKey: "username") }
    }

    // MARK: last status (widget, Watch, offline)

    public var lastStatus: BedStatus? {
        get {
            guard let d = defaults.data(forKey: "lastStatus") else { return nil }
            return try? JSON.decoder.decode(BedStatus.self, from: d)
        }
        set {
            if let s = newValue, let d = try? JSON.encoder.encode(s) {
                defaults.set(d, forKey: "lastStatus")
                defaults.set(Date(), forKey: "lastStatusAt")
            }
        }
    }

    public var lastStatusAt: Date? { defaults.object(forKey: "lastStatusAt") as? Date }

    // MARK: keychain

    #if canImport(Security)
    private func baseQuery() -> [String: Any] {
        [kSecClass as String: kSecClassGenericPassword,
         kSecAttrService as String: keychainService,
         kSecAttrAccount as String: keychainAccount]
    }

    private func keychainRead() -> String? {
        var q = baseQuery()
        q[kSecReturnData as String] = true
        q[kSecMatchLimit as String] = kSecMatchLimitOne
        var out: CFTypeRef?
        guard SecItemCopyMatching(q as CFDictionary, &out) == errSecSuccess,
              let data = out as? Data else { return nil }
        return String(data: data, encoding: .utf8)
    }

    private func keychainWrite(_ value: String) {
        let data = Data(value.utf8)
        let q = baseQuery()
        let attrs: [String: Any] = [kSecValueData as String: data,
                                    kSecAttrAccessible as String:
                                        kSecAttrAccessibleAfterFirstUnlock]
        if SecItemUpdate(q as CFDictionary, attrs as CFDictionary) == errSecItemNotFound {
            var add = q
            add.merge(attrs) { _, b in b }
            SecItemAdd(add as CFDictionary, nil)
        }
    }

    private func keychainDelete() {
        SecItemDelete(baseQuery() as CFDictionary)
    }
    #else
    // Linux (the API contract check, ios/scripts/contract_check.sh): no Keychain, so the token
    // only lives in memory. Never used by the app.
    nonisolated(unsafe) private static var memoryToken: String?
    private func keychainRead() -> String? { Self.memoryToken }
    private func keychainWrite(_ value: String) { Self.memoryToken = value }
    private func keychainDelete() { Self.memoryToken = nil }
    #endif
}
