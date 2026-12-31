import XCTest

/// Preheat / pre-cool (Shared/BedPrep.swift).
final class BedPrepTests: XCTestCase {
    private func status(_ json: String) throws -> BedStatus {
        try JSON.decoder.decode(BedStatus.self, from: Data(json.utf8))
    }

    private let clock: (Date) -> String = { (_: Date) -> String in "7:40 PM" }

    func testDecodesAndAnOlderBoxHasNone() throws {
        let s = try status(#"{"state":"idle","bed_prep":{"available":true,"active":true,"dial":3,"target_f":88.5,"until":"2026-12-31T19:40:00.123456-05:00","reached":false,"state":"on"}}"#)
        XCTAssertEqual(s.bedPrep?.dial, 3)
        XCTAssertEqual(s.bedPrep?.targetF, 88.5)
        XCTAssertNil(try status(#"{"state":"idle"}"#).bedPrep)
        XCTAssertNil(try status(#"{"state":"idle","bed_prep":null}"#).bedPrep)
        // an unexpected shape costs only itself
        XCTAssertEqual(try status(#"{"state":"idle","bed_prep":"soon"}"#).state, "idle")
        // and it survives being passed on to the Watch
        let again = try JSON.decoder.decode(BedStatus.self, from: JSON.encoder.encode(s))
        XCTAssertEqual(again.bedPrep, s.bedPrep)
    }

    func testShownOnlyAtHomeOutsideANight() {
        let has = BedPrepInfo(available: true)
        XCTAssertTrue(BedPrep.shows(info: has, sessionRunning: false, away: false))
        XCTAssertFalse(BedPrep.shows(info: has, sessionRunning: true, away: false))
        XCTAssertFalse(BedPrep.shows(info: has, sessionRunning: false, away: true))
        XCTAssertFalse(BedPrep.shows(info: nil, sessionRunning: false, away: false))
        XCTAssertFalse(BedPrep.shows(info: BedPrepInfo(available: false), sessionRunning: false, away: false))
    }

    func testWords() {
        XCTAssertEqual(BedPrep.title(3), "Preheat +3")
        XCTAssertEqual(BedPrep.title(-3), "Pre-cool −3")
        var p = BedPrepInfo(available: true, active: true, dial: 3,
                            until: "2026-12-31T19:40:00-05:00", reached: false, state: "on")
        XCTAssertEqual(BedPrep.line(p, clock: clock), "Preheating to +3 · until 7:40 PM")
        p.reached = true
        XCTAssertEqual(BedPrep.line(p, clock: clock), "Ready at +3 · until 7:40 PM")
        p.dial = -3
        p.reached = false
        XCTAssertEqual(BedPrep.line(p, clock: clock), "Pre-cooling to −3 · until 7:40 PM")
        p.state = "not_following"
        p.until = nil
        XCTAssertEqual(BedPrep.line(p, clock: clock), "The bed isn't following −3 yet")
        p.active = false
        XCTAssertNil(BedPrep.line(p, clock: clock))
    }

    func testTheTimeWithItsOffset() {
        let plain = BedPrep.date("2026-12-31T19:40:00-05:00")
        XCTAssertNotNil(plain)
        XCTAssertEqual(BedPrep.date("2026-12-31T19:40:00.5-05:00"), plain)
        XCTAssertEqual(BedPrep.date("2027-01-01T00:40:00+00:00"), plain)
    }

    func testConfirmedOnlyWhenTheStatusShowsIt() {
        let on = BedPrepInfo(available: true, active: true, dial: 3)
        let off = BedPrepInfo(available: true, active: false)
        XCTAssertTrue(BedPrep.confirmed(on, dial: 3))
        XCTAssertFalse(BedPrep.confirmed(on, dial: -3))
        XCTAssertFalse(BedPrep.confirmed(off, dial: 3))
        XCTAssertTrue(BedPrep.confirmed(off, dial: nil))
        XCTAssertFalse(BedPrep.confirmed(on, dial: nil))
        XCTAssertFalse(BedPrep.confirmed(nil, dial: nil))
    }
}
