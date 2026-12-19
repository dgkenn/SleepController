import XCTest

/// The hub's contract (docs/HUB.md): the brief, tracked actions, routines, the weekly review's
/// new parts, the nudge switches and the reasons the box can't be reached.
final class HubTests: XCTestCase {
    private let briefJSON = """
    {"generated": "2026-12-18T07:02:00", "phase": "morning",
     "headline": "A good night: 7 h 40 m, more deep sleep than usual",
     "night": {"date": "2026-12-17", "score": 78, "usual": 71, "sleep_min": 460, "coverage": 0.9},
     "cause": {"text": "Late caffeine", "factor": "caffeine", "status": "confirmed", "n": 23},
     "today": [{"text": "A late workout", "factor": "late_exertion", "status": "likely", "n": 4}],
     "tonight": "The bed starts pre-cooling at 22:15.",
     "action": {"id": "caffeine-cutoff-14", "type": "open", "label": "Try a 2 pm cutoff",
                "detail": "Linked to 18 min less deep sleep.", "params": {"target": "caffeine", "x": 3}},
     "counted": [{"kind": "caffeine", "text": "Coffee at 08:00 (your routine)", "source": "routine"}],
     "verdicts": [{"id": "v1", "label": "Cutoff", "result": "helped",
                   "text": "Deep sleep +14 min.", "nights": 12}],
     "freshness": {"data_as_of": "2026-12-18T06:58:00", "health_as_of": null, "stale": true,
                   "note": "Apple Health hasn't synced since 22:10."}}
    """

    private func decode<T: Decodable>(_ t: T.Type, _ s: String) throws -> T {
        try JSON.decoder.decode(t, from: Data(s.utf8))
    }

    func testFullBrief() throws {
        let b = try decode(HubBrief.self, briefJSON)
        XCTAssertEqual(b.phase, "morning")
        XCTAssertEqual(b.night?.score, 78)
        XCTAssertEqual(b.night?.sleepMin, 460)
        XCTAssertEqual(b.cause?.status, "confirmed")
        XCTAssertEqual(b.cause?.chip, "Confirmed")
        XCTAssertEqual(b.today?.first?.chip, "Likely")
        XCTAssertEqual(b.action?.id, "caffeine-cutoff-14")
        XCTAssertEqual(b.action?.target, "caffeine")
        XCTAssertEqual(b.action?.insightAction.type, "open")
        XCTAssertEqual(b.counted?.first?.source, "routine")
        XCTAssertEqual(b.verdicts?.first?.nights, 12)
        XCTAssertEqual(b.freshness?.stale, true)
        XCTAssertNil(b.freshness?.healthAsOf)
        XCTAssertEqual(HubWords.score(b.night), "Night score 78 · usual 71")
        XCTAssertEqual(HubWords.result("helped"), "Helped")
    }

    func testMinimalBrief() throws {
        let b = try decode(HubBrief.self, """
        {"headline": "Nothing yet", "night": null, "cause": null, "today": [], "action": null,
         "counted": [], "verdicts": [], "freshness": null}
        """)
        XCTAssertEqual(b.headline, "Nothing yet")
        XCTAssertNil(b.night)
        XCTAssertNil(b.cause)
        XCTAssertNil(b.action)
        XCTAssertEqual(b.verdicts?.count, 0)
        let empty = try decode(HubBrief.self, "{}")
        XCTAssertNil(empty.headline)
        XCTAssertNil(HubWords.score(empty.night))
        XCTAssertEqual(HubCause(status: nil).chip, "Too early to tell")
        XCTAssertEqual(HubCause(status: "unknown").chip, "Too early to tell")
    }

    func testUpdatedLine() {
        var cal = Calendar(identifier: .gregorian)
        cal.timeZone = TimeZone(identifier: "America/New_York")!
        let now = cal.date(from: DateComponents(year: 2026, month: 12, day: 18, hour: 7, minute: 1))!
        XCTAssertEqual(HubWords.updated(asOf: "2026-12-18T06:58:00", now: now, calendar: cal),
                       "Updated 3 min ago")
        XCTAssertEqual(HubWords.updated(asOf: "2026-12-18T07:01:00", now: now, calendar: cal),
                       "Updated just now")
        XCTAssertEqual(HubWords.updated(asOf: "2026-12-18T04:00:00", now: now, calendar: cal),
                       "Updated 3 h ago")
        XCTAssertNil(HubWords.updated(asOf: nil, now: now, calendar: cal))
        XCTAssertNil(HubWords.updated(asOf: "soon", now: now, calendar: cal))
    }

    func testTrackedActions() throws {
        let r = try decode(HubTrackedReply.self, """
        {"tracked": [{"id": "a", "label": "Cutoff", "type": "reminder",
                      "accepted": "2026-12-01T08:00:00", "check_on": "2026-12-15", "status": "done",
                      "verdict": {"id": "v", "label": "Cutoff", "result": "no_change",
                                  "text": "No change.", "nights": 12}},
                     {"id": "b", "status": "running", "verdict": null}]}
        """)
        XCTAssertEqual(r.tracked?.count, 2)
        XCTAssertEqual(r.tracked?[0].checkOn, "2026-12-15")
        XCTAssertEqual(r.tracked?[0].verdict?.result, "no_change")
        XCTAssertNil(r.tracked?[1].verdict)
        let ok = try decode(HubAcceptReply.self, #"{"ok": true, "tracked": {"id": "a"}}"#)
        XCTAssertEqual(ok.tracked?.id, "a")
    }

    func testRoutines() throws {
        let r = try decode(RoutinesReply.self, """
        {"routines": [{"id": "r1", "kind": "caffeine", "label": "Coffee", "amount": 95.0,
                       "time": "08:00", "days": [0,1,2,3,4], "on": true}],
         "kinds": ["caffeine", "alcohol"]}
        """)
        XCTAssertEqual(r.routines?.first?.amount, 95)
        XCTAssertEqual(r.routines?.first?.days, [0, 1, 2, 3, 4])
        XCTAssertEqual(r.kinds, ["caffeine", "alcohol"])
        let none = try decode(RoutinesReply.self, #"{"routines": []}"#)
        XCTAssertEqual(none.routines?.count, 0)
    }

    func testWeeklyReview() throws {
        let old = try decode(WeeklyReview.self, """
        {"nights": 7, "headline": "A steady week", "changes": ["x"], "suggestion": {"text": "t", "template": "k"}}
        """)
        XCTAssertEqual(old.nights, 7)
        XCTAssertNil(old.learned)
        XCTAssertNil(old.proposal)
        let new = try decode(WeeklyReview.self, """
        {"nights": 7, "headline": "h",
         "learned": [{"text": "Late caffeine: confirmed (23 nights)", "factor": "caffeine", "status": "confirmed"}],
         "bed_changed": ["Autopilot moved the first half of the night 0.5°F cooler"],
         "unknowns": [{"factor": "late_exertion", "label": "Evening workout", "needs": "4 more nights with one"}],
         "proposal": {"id": "caffeine-cutoff-14", "type": "reminder", "label": "Try a 2 pm cutoff",
                      "detail": "d", "params": {"caffeine_cutoff": "14:00"}}}
        """)
        XCTAssertEqual(new.learned?.first?.status, "confirmed")
        XCTAssertEqual(new.bedChanged?.count, 1)
        XCTAssertEqual(new.unknowns?.first?.needs, "4 more nights with one")
        XCTAssertEqual(new.proposal?.id, "caffeine-cutoff-14")
        XCTAssertNil(new.proposal?.target)
        let nulled = try decode(WeeklyReview.self, #"{"nights": 0, "proposal": null, "learned": null}"#)
        XCTAssertNil(nulled.proposal)
    }

    func testNudgeSettings() throws {
        let old = try decode(NudgeSettings.self, #"{"air": true, "daylight": false, "weekly": true}"#)
        XCTAssertNil(old.caffeineCutoff)
        XCTAssertEqual(old.daylight, false)
        let new = try decode(NudgeSettings.self, """
        {"air": true, "daylight": true, "weekly": true,
         "caffeine_cutoff": true, "wind_down": false, "easy_day": true}
        """)
        XCTAssertEqual(new.caffeineCutoff, true)
        XCTAssertEqual(new.windDown, false)
        XCTAssertEqual(new.easyDay, true)
    }

    func testUnreachableReason() {
        XCTAssertEqual(UnreachableReason.text(atHome: false, remoteBlank: true,
                                              triedLocal: true, triedRemote: false),
                       "You're away from home and the app has no remote address yet. Open it once on home Wi-Fi, or add the address in Settings → Change addresses.")
        XCTAssertEqual(UnreachableReason.text(atHome: true, remoteBlank: true,
                                              triedLocal: true, triedRemote: false),
                       "The bed's computer isn't answering on your home network.")
        XCTAssertEqual(UnreachableReason.text(atHome: nil, remoteBlank: false,
                                              triedLocal: true, triedRemote: true),
                       "The bed's computer isn't answering on your home network.")
        XCTAssertEqual(UnreachableReason.text(atHome: false, remoteBlank: false,
                                              triedLocal: false, triedRemote: true),
                       "The bed's computer isn't answering at its remote address (is it on?).")
        XCTAssertEqual(APIError.unreachable(UnreachableReason.homeSilent).errorDescription,
                       UnreachableReason.homeSilent)
        XCTAssertEqual(APIError.unreachable("timed out").errorDescription,
                       "Can't reach the bed's computer (timed out).")
    }

    // 2026-12-18 breaking points

    func testARefusalShowsTheBoxsReasonNotItsJSON() {
        let busy: String = APIError.httpText(409, #"{"detail":"an experiment is already running"}"#)
        XCTAssertEqual(busy, "The bed's computer said no: An experiment is already running.")
        XCTAssertEqual(APIError.httpText(404, #"{"detail":"no such action"}"#),
                       "That suggestion has changed. Pull down to refresh.")
        let pyd: String = APIError.httpText(422, #"{"detail":[{"msg":"Input should be a valid integer"}]}"#)
        XCTAssertEqual(pyd, "The bed's computer said no: Input should be a valid integer.")
        XCTAssertEqual(APIError.httpText(500, "Internal Server Error"),
                       "The bed's computer said 500: Internal Server Error")
    }

    func testUpdatedUsesTheBoxsOffsetInAnyTimeZone() {
        // the box (UTC-5) says 06:00 local = 11:00 UTC; the phone is in Tokyo (UTC+9)
        var tokyo = Calendar(identifier: .gregorian)
        tokyo.timeZone = TimeZone(identifier: "Asia/Tokyo")!
        let now = Date(timeIntervalSince1970: 1_797_505_200)        // 2026-12-17T11:00:00Z
        let line: String? = HubWords.updated(asOf: "2026-12-17T06:00:00-05:00", now: now.addingTimeInterval(1800),
                                             calendar: tokyo)
        XCTAssertEqual(line, "Updated 30 min ago")
        // fractional seconds too
        let frac: String? = HubWords.updated(asOf: "2026-12-17T06:00:00.250-05:00", now: now.addingTimeInterval(120),
                                             calendar: tokyo)
        XCTAssertEqual(frac, "Updated 1 min ago")
    }
}
