import Foundation
import Observation
import Security

/// Direct control of the bed through Eight Sleep's cloud, used when the bed's computer can't be
/// reached. The Eight Sleep sign-in is typed in Settings once; only its tokens are kept, in this
/// phone's Keychain. Nothing here is synced, committed or sent anywhere but Eight Sleep.
@MainActor
@Observable
final class EightModel {
    static let shared = EightModel()

    var session: EightSession? = EightModel.load()
    var state: EightBedState?
    var busy = false
    var error: String?

    var signedIn: Bool { session != nil }
    private let api = EightDirect()

    // MARK: actions

    func signIn(email: String, password: String) async {
        busy = true
        defer { busy = false }
        do {
            let s = try await api.login(email: email.trimmingCharacters(in: .whitespaces), password: password)
            save(s)
            error = nil
            await reload()
        } catch { self.error = error.localizedDescription }
    }

    func signOut() {
        EightModel.delete()
        session = nil
        state = nil
    }

    func reload() async {
        await withSession { s in self.state = try await self.api.state(s) }
    }

    /// One Eight Sleep +/- step is ten device levels.
    func step(_ steps: Int) async {
        var base = state?.level
        if base == nil { base = try? await current() }
        let target = max(-100, min(100, (base ?? -40) + 10 * steps))
        await withSession { s in
            try await self.api.setLevel(s, level: target)
            self.state = EightBedState(level: target, isOn: true)
        }
    }

    func off() async {
        await withSession { s in
            try await self.api.turnOff(s)
            self.state = EightBedState(level: self.state?.level ?? 0, isOn: false)
        }
    }

    private func current() async throws -> Int {
        guard let s = try await fresh() else { throw EightError.signedOut }
        return try await api.state(s).level
    }

    // MARK: plumbing

    private func fresh() async throws -> EightSession? {
        guard var s = session else { return nil }
        if s.expiresAt.timeIntervalSinceNow < 300 {
            s = try await api.refresh(s)
            save(s)
        }
        return s
    }

    private func withSession(_ work: @escaping (EightSession) async throws -> Void) async {
        busy = true
        defer { busy = false }
        do {
            guard let s = try await fresh() else { throw EightError.signedOut }
            try await work(s)
            error = nil
        } catch EightError.signedOut {
            error = EightError.signedOut.errorDescription
        } catch EightError.badLogin {
            // the saved refresh token no longer works: ask for the sign-in again
            signOut()
            error = "Eight Sleep signed you out. Sign in again in Settings."
        } catch { self.error = error.localizedDescription }
    }

    // MARK: keychain (this device only)

    private static let service = "com.dgkenn.sleepctl.eight"
    private static let account = "session"

    private static func query() -> [String: Any] {
        [kSecClass as String: kSecClassGenericPassword,
         kSecAttrService as String: service,
         kSecAttrAccount as String: account]
    }

    private static func load() -> EightSession? {
        var q = query()
        q[kSecReturnData as String] = true
        q[kSecMatchLimit as String] = kSecMatchLimitOne
        var out: CFTypeRef?
        guard SecItemCopyMatching(q as CFDictionary, &out) == errSecSuccess,
              let data = out as? Data else { return nil }
        return try? JSONDecoder().decode(EightSession.self, from: data)
    }

    private func save(_ s: EightSession) {
        session = s
        guard let data = try? JSONEncoder().encode(s) else { return }
        let attrs: [String: Any] = [kSecValueData as String: data,
                                    kSecAttrAccessible as String: kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly]
        if SecItemUpdate(Self.query() as CFDictionary, attrs as CFDictionary) == errSecItemNotFound {
            var add = Self.query()
            add.merge(attrs) { _, b in b }
            SecItemAdd(add as CFDictionary, nil)
        }
    }

    private static func delete() { SecItemDelete(query() as CFDictionary) }
}
