import XCTest

final class AutoLimitTests: XCTestCase {
    private func status(_ json: String) throws -> BedStatus {
        try JSON.decoder.decode(BedStatus.self, from: Data(json.utf8))
    }

    func testStatusCarriesTheLimit() throws {
        let s = try status(#"{"state": "idle", "auto_limit": {"max_f": 78.0, "on": true, "limiting": true}}"#)
        XCTAssertEqual(s.autoLimit, AutoLimit(maxF: 78, on: true, limiting: true))
        XCTAssertEqual(s.autoLimit?.setting, 78)
        XCTAssertEqual(AutoLimitText.limitingLine(s.autoLimit), "Auto is at your 78°F limit")
        // an older box and a wrong shape never cost the status
        XCTAssertNil(try status(#"{"state": "idle"}"#).autoLimit)
        XCTAssertNil(try status(#"{"state": "idle", "auto_limit": null}"#).autoLimit)
        XCTAssertEqual(try status(#"{"state": "idle", "auto_limit": 7}"#).state, "idle")
    }

    func testTheMorningLimit() throws {
        let s = try status(#"{"state": "maintenance", "auto_limit": {"max_f": 78.0, "on": true, "limiting": true, "morning_max_f": 88.0, "in_force_f": 88.0}}"#)
        XCTAssertEqual(s.autoLimit?.setting, 78)
        XCTAssertEqual(s.autoLimit?.morningSetting, 88)
        XCTAssertEqual(s.autoLimit?.showsMorning(88), true)
        XCTAssertEqual(AutoLimitText.limitingLine(s.autoLimit), "Auto is at your 88°F limit")
        // an older box has none, and the row stays hidden
        XCTAssertEqual(AutoLimit(maxF: 78, on: true).morningSetting, 0)
        XCTAssertEqual(AutoLimit(maxF: 78, on: true).current, 78)
        XCTAssertEqual(AutoLimit(maxF: 0, on: false, inForceF: 88).current, 0)
    }

    func testASwitchOffTheBedHasNotConfirmedIsSaid() throws {
        let s = try status(#"{"state": "idle", "off_pending": {"kind": "stop", "since": "2026-12-31T14:00:00"}}"#)
        XCTAssertEqual(BedReadout.ownerLine(mode: "auto", powerOn: false, holdUntil: nil, hold: nil,
                                            offPending: s.offPending),
                       "Switching off · the bed hasn't confirmed it yet")
        XCTAssertEqual(BedReadout.ownerLine(mode: "auto", powerOn: false, holdUntil: nil, hold: nil),
                       "Bed off · turn it on under Control")
        XCTAssertNil(try status(#"{"state": "idle", "off_pending": null}"#).offPending)
        XCTAssertNil(try status(#"{"state": "idle", "off_pending": 7}"#).offPending?.since)
    }

    func testOffMeansOff() {
        XCTAssertEqual(AutoLimit(maxF: 0, on: false).setting, 0)
        XCTAssertEqual(AutoLimit(maxF: 78, on: false).setting, 0)
        XCTAssertNil(AutoLimitText.limitingLine(AutoLimit(maxF: 0, on: false, limiting: true)))
        XCTAssertNil(AutoLimitText.limitingLine(AutoLimit(maxF: 78, on: true, limiting: false)))
        XCTAssertTrue(AutoLimit(maxF: 78, on: true).shows(78))
        XCTAssertFalse(AutoLimit(maxF: 78, on: true).shows(0))
    }

    func testWholeDegreesTheBoxAccepts() {
        XCTAssertEqual(AutoLimitText.clamp(77.6), 78)
        XCTAssertEqual(AutoLimitText.clamp(50), 65)
        XCTAssertEqual(AutoLimitText.clamp(120), 95)
        XCTAssertEqual(AutoLimitText.clamp(.nan), 78)
        XCTAssertEqual(AutoLimitText.value(78), "78°F · dial \(Dial.format(Dial.dial(fahrenheit: 78)))")
    }

    func testTheBedLineSaysSoOnlyWhileAutoSteers() {
        let l = AutoLimit(maxF: 78, on: true, limiting: true)
        XCTAssertEqual(BedReadout.ownerLine(mode: "auto", powerOn: true, holdUntil: nil, hold: nil,
                                            autoLimit: l), "Auto is at your 78°F limit")
        XCTAssertEqual(BedReadout.ownerLine(mode: "auto", powerOn: true, holdUntil: "11:04 pm", hold: nil,
                                            autoLimit: l), "Yours until 11:04 pm, then Auto")
        XCTAssertEqual(BedReadout.ownerLine(mode: "manual", powerOn: true, holdUntil: nil, hold: nil,
                                            autoLimit: l), "Manual: the bed stays where you set it")
    }
}
