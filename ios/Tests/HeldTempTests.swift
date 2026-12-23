import XCTest

/// The temperature you set goes on the bed and stays there (Shared/HeldTemp.swift): `app_hold`
/// decoded whatever shape it comes in, the dial staying on a change the box has, the held line,
/// the retry rules of a send that may not have arrived, and the 3 s look-again.
final class HeldTempTests: XCTestCase {
    private func status(_ json: String) throws -> BedStatus {
        try JSON.decoder.decode(BedStatus.self, from: Data(json.utf8))
    }

    private var cal: Calendar { Calendar.current }

    /// 2026-12-23 `h:m` in the phone's own time zone (the box writes local times, no zone).
    private func local(_ h: Int, _ m: Int, _ s: Int = 0) -> Date {
        var c = DateComponents()
        c.year = 2026; c.month = 12; c.day = 23; c.hour = h; c.minute = m; c.second = s
        return cal.date(from: c)!
    }

    private func hold(_ state: String, level: Double = -40, until: String? = "2026-12-23T23:40:00.123456",
                      defended: Int = 0) -> AppHold {
        AppHold(level: level, targetF: 84, state: state, until: until, tries: 1, defended: defended)
    }

    private let hhmm: (Date) -> String = { (d: Date) -> String in
        let c = Calendar.current.dateComponents([.hour, .minute], from: d)
        return String(format: "%02d:%02d", c.hour ?? 0, c.minute ?? 0)
    }

    // MARK: decoding

    func testAppHoldDecodes() throws {
        let s = try status("""
        {"app_hold": {"level": -40, "target_f": 84.0, "state": "on", "at": "2026-12-23T22:40:00",
         "until": "2026-12-23T23:40:00.5", "tries": 0, "defended": 2, "taken_s": 14.5},
         "bed_delivery": {"state": "ok", "asked_level": -40, "bed_target_level": -40, "side_off": false}}
        """)
        XCTAssertEqual(s.appHold?.level, -40)
        XCTAssertEqual(s.appHold?.targetF, 84)
        XCTAssertEqual(s.appHold?.state, "on")
        XCTAssertEqual(s.appHold?.defended, 2)
        XCTAssertEqual(s.appHold?.takenS, 14.5)
        XCTAssertEqual(s.bedDelivery?.state, "ok")
        XCTAssertEqual(s.bedDelivery?.sideOff, false)
    }

    func testMissingAndOddAppHoldNeverCostTheStatus() throws {
        // an older box, a null (no window), a wrong shape, wrong field types
        XCTAssertNil(try status(#"{"mode": "auto"}"#).appHold)
        XCTAssertNil(try status(#"{"mode": "auto", "app_hold": null}"#).appHold)
        let odd = try status(#"{"mode": "auto", "app_hold": "yes", "bed_delivery": 3}"#)
        XCTAssertEqual(odd.mode, "auto")
        XCTAssertNil(odd.appHold?.level)
        let bad = try status(#"{"mode": "auto", "app_hold": {"level": "cold", "state": 7, "defended": "x", "until": 5}}"#)
        XCTAssertEqual(bad.mode, "auto")
        XCTAssertNil(bad.appHold?.level)
        XCTAssertNil(bad.appHold?.state)
        // unknown state words and extra fields are fine
        let future = try status(#"{"app_hold": {"level": -40, "state": "teleporting", "new_field": [1]}}"#)
        XCTAssertEqual(future.appHold?.state, "teleporting")
    }

    // MARK: the dial stays on a change the box has

    func testVerdictOnAnOlderBoxKeepsTheTwelveSecondRule() throws {
        let s = try status(#"{"device_target_level": 20}"#)
        XCTAssertEqual(HeldTemp.verdict(status: s, wanted: -40, age: 5, sending: false), .waiting)
        XCTAssertEqual(HeldTemp.verdict(status: s, wanted: -40, age: 13, sending: false), .notTaken)
    }

    func testVerdictWhileTheBoxHasTheChange() throws {
        let setting = try status(#"{"device_target_level": 20, "app_hold": {"level": -38, "target_f": 84, "state": "sending"}}"#)
        // 13 s, 60 s: the box has it (within 5 levels), so the dial stays: no "didn't take it"
        XCTAssertEqual(HeldTemp.verdict(status: setting, wanted: -40, age: 13, sending: false), .setting)
        XCTAssertEqual(HeldTemp.verdict(status: setting, wanted: -40, age: 60, sending: false), .setting)
        let stuck = try status(#"{"device_target_level": 20, "app_hold": {"level": -40, "state": "not_following"}}"#)
        XCTAssertEqual(HeldTemp.verdict(status: stuck, wanted: -40, age: 90, sending: false), .notFollowing)
        let on = try status(#"{"device_target_level": 20, "app_hold": {"level": -40, "state": "on"}}"#)
        XCTAssertEqual(HeldTemp.verdict(status: on, wanted: -40, age: 3, sending: false), .applied)
        // the bed shows it: applied whatever the hold says
        let shown = try status(#"{"device_target_level": -40}"#)
        XCTAssertEqual(HeldTemp.verdict(status: shown, wanted: -40, age: 1, sending: true), .applied)
    }

    func testVerdictWhenTheBoxHoldsADifferentLevel() throws {
        let other = try status(#"{"device_target_level": 20, "app_hold": {"level": 30, "state": "on"}}"#)
        XCTAssertEqual(HeldTemp.verdict(status: other, wanted: -40, age: 5, sending: false), .waiting)
        XCTAssertEqual(HeldTemp.verdict(status: other, wanted: -40, age: 13, sending: false), .notTaken)
        // a request still going: never "didn't take it"
        XCTAssertEqual(HeldTemp.verdict(status: other, wanted: -40, age: 40, sending: true), .waiting)
    }

    func testTheLineUnderTheDial() throws {
        let setting = try status(#"{"app_hold": {"level": -40, "target_f": 84, "state": "sending"}}"#)
        XCTAssertEqual(HeldTemp.sentLine(status: setting, wanted: -40), "Setting 84°F…")
        let stuck = try status(#"{"app_hold": {"level": -40, "target_f": 84, "state": "not_following"}}"#)
        XCTAssertEqual(HeldTemp.sentLine(status: stuck, wanted: -40), "The bed isn't taking it yet. Still trying.")
        XCTAssertNil(HeldTemp.sentLine(status: setting, wanted: 60))          // a different level
        XCTAssertNil(HeldTemp.sentLine(status: try status("{}"), wanted: -40))   // older box
    }

    // MARK: the held line

    func testParsesTheBoxsLocalTimes() {
        XCTAssertEqual(HeldTemp.parse("2026-12-23T23:40:12.123456"), local(23, 40, 12))
        XCTAssertEqual(HeldTemp.parse("2026-12-23T23:40:12"), local(23, 40, 12))
        XCTAssertEqual(HeldTemp.parse("2026-12-23T23:40"), local(23, 40, 0))
        XCTAssertEqual(HeldTemp.parse("2026-12-23T23:40:00Z"),
                       Date(timeIntervalSince1970: 1_798_069_200 + 0) .addingTimeInterval(0))
        // the box's own offset wins over the phone's zone: away from home the window still runs
        let box = HeldTemp.parse("2026-12-23T01:07:22.105180-05:00")
        XCTAssertEqual(box, HeldTemp.parse("2026-12-23T06:07:22Z"))
        let hold = AppHold(level: -30, targetF: 74.4, state: "on", until: "2026-12-23T01:07:22.105180-05:00")
        let during: Date = (box ?? Date()).addingTimeInterval(-3000)
        XCTAssertNotNil(HeldTemp.active(hold, now: during))
        XCTAssertNil(HeldTemp.active(hold, now: during.addingTimeInterval(3600)))
        XCTAssertNil(HeldTemp.parse(nil))
        XCTAssertNil(HeldTemp.parse("soon"))
    }

    func testHeldLine() {
        let now = local(22, 41)
        XCTAssertEqual(HeldTemp.ownerLine(hold("on"), deviceLevel: -40, now: now, clock: hhmm),
                       "Holding 84°F until 23:40")
        XCTAssertEqual(HeldTemp.ownerLine(hold("sending"), deviceLevel: 20, now: now, clock: hhmm),
                       "Setting 84°F…")
        // on, but the water is still more than 5 levels away
        XCTAssertEqual(HeldTemp.ownerLine(hold("on"), deviceLevel: 20, now: now, clock: hhmm),
                       "On its way to 84°F · held until 23:40")
        XCTAssertEqual(HeldTemp.ownerLine(hold("on"), deviceLevel: -36, now: now, clock: hhmm),
                       "Holding 84°F until 23:40")
        XCTAssertEqual(HeldTemp.ownerLine(hold("not_following"), deviceLevel: 20, now: now, clock: hhmm),
                       "The bed isn't taking it yet. Still trying.")
        // no end time from the box: the phone's own guess, else none
        XCTAssertEqual(HeldTemp.ownerLine(hold("on", until: nil), deviceLevel: -40, now: now,
                                          phoneUntil: local(23, 41), clock: hhmm),
                       "Holding 84°F until 23:41")
        XCTAssertEqual(HeldTemp.ownerLine(hold("on", until: nil), deviceLevel: -40, now: now, clock: hhmm),
                       "Holding 84°F")
        // the window is over, or there is none
        XCTAssertNil(HeldTemp.ownerLine(hold("on"), deviceLevel: -40, now: local(23, 41), clock: hhmm))
        XCTAssertNil(HeldTemp.ownerLine(nil, deviceLevel: -40, now: now, clock: hhmm))
    }

    func testDefendedIsOnlyAQuietDetail() {
        let now = local(22, 41)
        // never in the main line
        XCTAssertEqual(HeldTemp.ownerLine(hold("on", defended: 3), deviceLevel: -40, now: now, clock: hhmm),
                       "Holding 84°F until 23:40")
        XCTAssertNil(HeldTemp.defendedNote(hold("on"), now: now))
        XCTAssertEqual(HeldTemp.defendedNote(hold("on", defended: 1), now: now),
                       "Put back once after something else changed it.")
        XCTAssertEqual(HeldTemp.defendedNote(hold("on", defended: 3), now: now),
                       "Put back 3 times after something else changed it.")
    }

    func testOwnerLineUsesTheBoxHoldInAutoAndManualOnly() {
        let now = local(22, 41)
        let h = hold("on")
        for mode in ["auto", "manual"] {
            XCTAssertEqual(BedReadout.ownerLine(mode: mode, powerOn: true, holdUntil: "11:04 pm", hold: nil,
                                                appHold: h, deviceLevel: -40, now: now)
                           .hasPrefix("Holding 84°F until "), true, mode)
        }
        XCTAssertEqual(BedReadout.ownerLine(mode: "view", powerOn: true, holdUntil: nil, hold: nil,
                                            appHold: h, deviceLevel: -40, now: now),
                       "View only: nothing is sent to the bed")
        XCTAssertEqual(BedReadout.ownerLine(mode: "auto", powerOn: false, holdUntil: nil, hold: nil,
                                            appHold: h, deviceLevel: -40, now: now),
                       "Bed off · turn it on under Control")
        // an older box: the old words
        XCTAssertEqual(BedReadout.ownerLine(mode: "auto", powerOn: true, holdUntil: "11:04 pm", hold: nil),
                       "Yours until 11:04 pm, then Auto")
    }

    // MARK: sends that may not have arrived

    func testRetryRules() {
        struct Boom: Error {}
        XCTAssertEqual(NudgeRetry.waitsS, [2, 5])
        XCTAssertTrue(NudgeRetry.retry(after: APIError.unreachable("timed out"), attempt: 0))
        XCTAssertTrue(NudgeRetry.retry(after: APIError.unreachable("timed out"), attempt: 1))
        XCTAssertFalse(NudgeRetry.retry(after: APIError.unreachable("timed out"), attempt: 2))   // 3 tries in all
        XCTAssertTrue(NudgeRetry.retry(after: APIError.http(503, ""), attempt: 0))
        XCTAssertFalse(NudgeRetry.retry(after: APIError.http(422, ""), attempt: 0))      // a refusal stays refused
        XCTAssertFalse(NudgeRetry.retry(after: APIError.unauthorized, attempt: 0))
        XCTAssertTrue(NudgeRetry.retry(after: Boom(), attempt: 0))
    }

    func testRetryCountsFromWhereTheBedIsNow() {
        // the dial was taken to +2.0 (level 20); Retry goes there from wherever the bed is,
        // so a send that did arrive is not counted twice
        XCTAssertEqual(NudgeRetry.stepsToReach(target: 20, heading: 0), 2)
        XCTAssertEqual(NudgeRetry.stepsToReach(target: 20, heading: 10), 1)
        XCTAssertEqual(NudgeRetry.stepsToReach(target: 20, heading: 20), 0)
        XCTAssertEqual(NudgeRetry.stepsToReach(target: -40, heading: 0), -4)
        XCTAssertEqual(NudgeRetry.stepsToReach(target: 20, heading: nil), 0)
    }

    func testResendingTheSameBodyLandsOnTheSameLevel() {
        // the body is relative to an absolute base: any number of repeats ends on one level
        let base = -40.0
        let delta = Dial.stepDeltaF(fromLevel: base, steps: 2)
        let landing = Dial.fahrenheit(level: base) + delta
        XCTAssertEqual(Dial.fahrenheit(level: base + 20), landing, accuracy: 0.011)
        XCTAssertEqual(Dial.fahrenheit(level: base) + delta, landing)     // the second try
    }

    // MARK: looking again while a change is being set

    func testSettlePollStopsAfterAMinuteAndInTheBackground() throws {
        XCTAssertEqual(SettlePoll.everyS, 3)
        XCTAssertEqual(SettlePoll.upToS, 60)
        XCTAssertTrue(SettlePoll.shouldContinue(elapsedS: 0, beingSet: true, foreground: true))
        XCTAssertTrue(SettlePoll.shouldContinue(elapsedS: 59, beingSet: true, foreground: true))
        XCTAssertFalse(SettlePoll.shouldContinue(elapsedS: 60, beingSet: true, foreground: true))
        XCTAssertFalse(SettlePoll.shouldContinue(elapsedS: 5, beingSet: true, foreground: false))
        XCTAssertFalse(SettlePoll.shouldContinue(elapsedS: 5, beingSet: false, foreground: true))
    }

    func testBeingSet() throws {
        let now = Date()
        let until = "2999-01-01T00:00:00"
        let sending = try status(#"{"app_hold": {"level": -40, "state": "sending", "until": "\#(until)"}}"#)
        let on = try status(#"{"app_hold": {"level": -40, "state": "on", "until": "\#(until)"}}"#)
        XCTAssertTrue(SettlePoll.beingSet(awaitingBed: true, status: on, now: now))
        XCTAssertTrue(SettlePoll.beingSet(awaitingBed: false, status: sending, now: now))
        XCTAssertFalse(SettlePoll.beingSet(awaitingBed: false, status: on, now: now))
        XCTAssertFalse(SettlePoll.beingSet(awaitingBed: false, status: try status("{}"), now: now))
    }
}
