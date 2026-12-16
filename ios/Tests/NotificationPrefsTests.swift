import XCTest

/// The notification centre (Shared/NotificationPrefs.swift): the box's settings and catalog,
/// the phone's own notifications and switches, quiet hours and the daily cap on coaching.
final class NotificationPrefsTests: XCTestCase {
    private var cal: Calendar = {
        var c = Calendar(identifier: .gregorian)
        c.timeZone = TimeZone(identifier: "America/New_York")!
        return c
    }()

    private func at(_ h: Int, _ m: Int = 0, day: Int = 16) -> Date {
        cal.date(from: DateComponents(year: 2026, month: 12, day: day, hour: h, minute: m))!
    }

    private func scratch() -> UserDefaults {
        let name = "notify-tests-" + UUID().uuidString
        let d = UserDefaults(suiteName: name)!
        d.removePersistentDomain(forName: name)
        return d
    }

    /// What `GET /notifications/prefs` sends (dashboard/api/app/notification_prefs.py).
    private let boxJSON = """
    {"quiet": {"enabled": true, "start": "22:30", "end": "06:45"},
     "coaching_cap": 3,
     "digest": {"enabled": false, "morning": "08:00", "evening": "18:30"},
     "kinds": {"wake": true, "night_failure": true, "air": false},
     "groups": [{"key": "bed", "title": "Bed & alarm"}, {"key": "coaching", "title": "Coaching"},
                {"key": "health", "title": "Health warnings"},
                {"key": "reports", "title": "Check-ins & reports"}],
     "catalog": [
       {"key": "wake", "group": "bed", "title": "Wake-up on your phone", "why": "Sent when the bed starts waking you.", "urgent": true, "on": true},
       {"key": "night_failure", "group": "bed", "title": "Trouble during the night", "why": "The bed went offline.", "urgent": true, "on": true},
       {"key": "air", "group": "coaching", "title": "Stale bedroom air", "why": "In the evening.", "urgent": false, "on": false},
       {"key": "morning_report", "group": "reports", "title": "Last night's report", "why": "Once each morning.", "urgent": false, "on": true}],
     "today": {"coaching_sent": 2, "waiting": 1, "quiet_now": false}}
    """

    func testTheBoxsSettingsDecode() throws {
        let p = try JSON.decoder.decode(NotificationPrefs.self, from: Data(boxJSON.utf8))
        XCTAssertEqual(p.quietHours, QuietHours(enabled: true, start: "22:30", end: "06:45"))
        XCTAssertEqual(p.cap, 3)
        XCTAssertEqual(p.digest?.enabled, false)
        XCTAssertEqual(p.groups?.map(\.id), ["bed", "coaching", "health", "reports"])
        XCTAssertEqual(p.kinds(in: "bed").map(\.id), ["wake", "night_failure"])   // keys kept as sent
        XCTAssertEqual(p.kinds(in: "coaching").first?.on, false)
        XCTAssertEqual(p.kinds(in: "bed").first?.urgent, true)
        XCTAssertEqual(p.today?.coachingSent, 2)
        XCTAssertEqual(p.today?.waiting, 1)
        XCTAssertTrue(p.kinds(in: "health").isEmpty)
    }

    func testAnEmptyReplyIsTheDefaults() throws {
        let p = try JSON.decoder.decode(NotificationPrefs.self, from: Data("{}".utf8))
        XCTAssertEqual(p.quietHours, QuietHours())
        XCTAssertFalse(p.quietHours.enabled)
        XCTAssertEqual(p.cap, 0)
        XCTAssertNil(p.digest)
        let d = try JSON.decoder.decode(DigestPrefs.self, from: Data(#"{"enabled": true}"#.utf8))
        XCTAssertEqual(d, DigestPrefs(enabled: true, morning: "08:00", evening: "18:30"))
    }

    func testTheSettingsSurviveTheCache() throws {
        let p = try JSON.decoder.decode(NotificationPrefs.self, from: Data(boxJSON.utf8))
        let d = scratch()
        XCTAssertNil(NotificationPrefsCache.load(d))
        NotificationPrefsCache.save(p, d)
        XCTAssertEqual(NotificationPrefsCache.load(d), p)
    }

    func testThePhonesOwnNotifications() {
        let keys = LocalNotify.all.map(\.key)
        XCTAssertEqual(Set(keys).count, keys.count)
        XCTAssertEqual(Set(LocalNotify.all.map(\.defaultsKey)).count, keys.count)
        let groups = Set(LocalNotify.groups.map(\.id))
        for k in LocalNotify.all {
            XCTAssertTrue(groups.contains(k.group), k.key)
            XCTAssertFalse(k.why.isEmpty)
        }
        XCTAssertEqual(LocalNotify.kinds(in: "reports"), [LocalNotify.morningCheckin, LocalNotify.eveningCheckin])
        // the same switches the Today tab's movement card flips
        XCTAssertEqual(LocalNotify.moveBreaks.defaultsKey, "move.breaks")
        XCTAssertEqual(LocalNotify.mealWalk.defaultsKey, "move.mealWalks")
    }

    func testSwitchDefaults() {
        let d = scratch()
        XCTAssertTrue(LocalNotify.alarm.isOn(d))
        XCTAssertTrue(LocalNotify.morningCheckin.isOn(d))
        XCTAssertTrue(LocalNotify.eveningCheckin.isOn(d))
        XCTAssertTrue(LocalNotify.mealWalk.isOn(d))
        XCTAssertFalse(LocalNotify.moveBreaks.isOn(d))        // you turn breaks on
        XCTAssertFalse(LocalNotify.coffeeCheck.isOn(d))
        d.set(true, forKey: LocalNotify.coffeeCheck.defaultsKey)
        d.set(false, forKey: LocalNotify.alarm.defaultsKey)
        XCTAssertTrue(LocalNotify.coffeeCheck.isOn(d))
        XCTAssertFalse(LocalNotify.alarm.isOn(d))
    }

    func testQuietHoursAndTheCapOnThePhonesCoaching() {
        let quiet = QuietHours(enabled: true, start: "21:00", end: "08:00")
        let times = [at(7, 30), at(9, 50), at(10, 40), at(11, 30), at(21, 30)]
        XCTAssertEqual(NotifyRules.allowed(times, quiet: quiet, cap: 0, used: 0, calendar: cal),
                       [at(9, 50), at(10, 40), at(11, 30)])
        XCTAssertEqual(NotifyRules.allowed(times, quiet: quiet, cap: 4, used: 2, calendar: cal),
                       [at(9, 50), at(10, 40)])
        XCTAssertEqual(NotifyRules.allowed(times, quiet: quiet, cap: 2, used: 5, calendar: cal), [])
        XCTAssertEqual(NotifyRules.allowed(times, quiet: QuietHours(), cap: 0, used: 9, calendar: cal), times)
    }

    func testTheLedgerCountsWhatWasShown() {
        var l = NudgeLedger().rolled(to: at(9), calendar: cal)
        XCTAssertEqual(l.day, "2026-12-16")
        l.record(id: "break.0", at: at(9, 50), now: at(9))
        l.record(id: "break.1", at: at(10, 40), now: at(9))
        XCTAssertEqual(l.delivered(now: at(9, 30)), 0)
        XCTAssertEqual(l.delivered(now: at(10)), 1)
        // re-planned at 10:00: what is still ahead is dropped, what was shown stays
        l.dropPending(prefix: "break.", now: at(10))
        XCTAssertEqual(l.times.count, 1)
        l.record(id: "break.0", at: at(10, 50), now: at(10))        // the id is used again
        XCTAssertEqual(l.delivered(now: at(10, 5)), 1)
        XCTAssertEqual(l.delivered(now: at(11)), 2)
        // a new day starts empty
        XCTAssertEqual(l.rolled(to: at(8, day: 17), calendar: cal), NudgeLedger(day: "2026-12-17"))
        XCTAssertEqual(l.rolled(to: at(23), calendar: cal), l)
    }

    func testTheLedgerSurvivesEncoding() throws {
        var l = NudgeLedger(day: "2026-12-16")
        l.record(id: "sleepctl.move.break.0", at: at(9, 50), now: at(9))
        let back = try JSONDecoder().decode(NudgeLedger.self, from: JSONEncoder().encode(l))
        XCTAssertEqual(back, l)
    }

    func testClockTextForThePickers() {
        XCTAssertEqual(NotifyRules.hhmm(at(6, 5), calendar: cal), "06:05")
        XCTAssertEqual(NotifyRules.date("22:30", on: at(9), calendar: cal), at(22, 30))
        XCTAssertNil(NotifyRules.date("late", on: at(9), calendar: cal))
    }

    func testTheSummaryLine() {
        XCTAssertEqual(NotifyRules.summary(quiet: QuietHours(), cap: 0, digest: DigestPrefs()),
                       "No quiet hours; no limit on coaching nudges.")
        XCTAssertEqual(NotifyRules.summary(quiet: QuietHours(enabled: true), cap: 1, digest: DigestPrefs()),
                       "Quiet from 22:00 to 07:00; at most 1 coaching nudge a day.")
        XCTAssertEqual(NotifyRules.summary(quiet: QuietHours(), cap: 3, digest: DigestPrefs(enabled: true)),
                       "No quiet hours; coaching arrives as two summaries (08:00 and 18:30).")
    }
}
