import Foundation

/// The notification centre's rules for the notifications this phone schedules itself: the
/// switches (Shared/NotificationPrefs.swift: LocalNotify), quiet hours and the daily cap on
/// coaching (from the box's settings, cached), and the ledger of what was shown today.
enum LocalNudges {
    private static let ledgerKey = "notify.ledger"
    private static let prefsAtKey = "notify.prefs.at"
    private static var defaults: UserDefaults { Store.shared.defaults }

    struct Rules {
        let quiet: QuietHours
        let cap: Int
        /// Coaching pushes the box sent today, as of the last time the app asked it.
        let boxSent: Int
    }

    static func isOn(_ kind: LocalNotifyKind) -> Bool { kind.isOn(defaults) }

    static func set(_ kind: LocalNotifyKind, _ on: Bool) {
        defaults.set(on, forKey: kind.defaultsKey)
    }

    /// The settings as last fetched (defaults when the box has never answered).
    static func rules(now: Date = Date()) -> Rules {
        guard let p = NotificationPrefsCache.load(defaults) else {
            return Rules(quiet: QuietHours(), cap: 0, boxSent: 0)
        }
        var sent = 0
        if let at = defaults.object(forKey: prefsAtKey) as? Date,
           Calendar.current.isDate(at, inSameDayAs: now) {
            sent = p.today?.coachingSent ?? 0
        }
        return Rules(quiet: p.quietHours, cap: p.cap, boxSent: sent)
    }

    static func remember(_ prefs: NotificationPrefs) {
        NotificationPrefsCache.save(prefs, defaults)
        defaults.set(Date(), forKey: prefsAtKey)
    }

    /// Ask the box for the settings (at most every 30 minutes unless forced).
    @discardableResult
    static func refresh(force: Bool = false) async -> NotificationPrefs? {
        if !force, let at = defaults.object(forKey: prefsAtKey) as? Date,
           Date().timeIntervalSince(at) < 30 * 60 {
            return NotificationPrefsCache.load(defaults)
        }
        guard let p = try? await APIClient.shared.notificationPrefs() else {
            return NotificationPrefsCache.load(defaults)
        }
        remember(p)
        return p
    }

    static func ledger(now: Date = Date()) -> NudgeLedger {
        var stored = NudgeLedger()
        if let d = defaults.data(forKey: ledgerKey),
           let l = try? JSONDecoder().decode(NudgeLedger.self, from: d) {
            stored = l
        }
        return stored.rolled(to: now)
    }

    static func save(_ ledger: NudgeLedger) {
        if let d = try? JSONEncoder().encode(ledger) { defaults.set(d, forKey: ledgerKey) }
    }

    /// The times the phone may use for coaching notifications, after quiet hours and the cap.
    static func allowed(_ times: [Date], ledger: NudgeLedger, now: Date = Date()) -> [Date] {
        let r = rules(now: now)
        return NotifyRules.allowed(times, quiet: r.quiet, cap: r.cap,
                                   used: ledger.delivered(now: now) + r.boxSent)
    }
}
