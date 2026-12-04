import XCTest

/// The dial must agree with the box (sleepctl/controller/calibration.py) at the anchors, and
/// the JSON the box sends must decode even with fields missing or null.
final class DialTests: XCTestCase {
    func testAnchorsMatchTheBox() {
        XCTAssertEqual(Dial.level(fahrenheit: 68), -58)
        XCTAssertEqual(Dial.level(fahrenheit: 70), -49)
        XCTAssertEqual(Dial.level(fahrenheit: 75), -26)
        XCTAssertEqual(Dial.level(fahrenheit: 81), 1)
        // between anchors: the same floor(x + 0.5) rounding as calibration.py
        XCTAssertEqual(Dial.level(fahrenheit: 74.25), -30)
        XCTAssertEqual(Dial.level(fahrenheit: 73.1), -35)
        XCTAssertEqual(Dial.fahrenheit(level: -57), 68.25, accuracy: 0.01)
        XCTAssertEqual(Dial.fahrenheit(level: -58), 68, accuracy: 0.01)
        XCTAssertEqual(Dial.fahrenheit(level: -100), 55, accuracy: 0.01)
    }

    func testDialIsLevelOverTen() {
        XCTAssertEqual(Dial.dial(level: -26), -2.6, accuracy: 0.001)
        XCTAssertEqual(Dial.format(-2.6), "\u{2212}2.6")
        XCTAssertEqual(Dial.format(3.1), "+3.1")
        XCTAssertEqual(Dial.format(0), "0.0")
    }

    func testOneStepIsTenLevels() {
        let d = Dial.stepDeltaF(fromLevel: -44, steps: 1)          // 71 F -> -34 (~73.2 F)
        XCTAssertGreaterThan(d, 1.5)
        XCTAssertLessThan(d, 3.5)
        XCTAssertLessThan(Dial.stepDeltaF(fromLevel: -44, steps: -1), 0)
        XCTAssertEqual(Dial.stepDeltaF(fromLevel: 100, steps: 1), 0, accuracy: 0.001)
    }

    func testStatusDecodesWithMissingAndNullFields() throws {
        let json = """
        {"state":"maintenance","mode":"auto","power_on":true,"target_temp_f":null,
         "bed_now":{"now_f":68.2,"now_level":-57,"now_measured":false,"heading_f":71.0,
                    "heading_level":-44,"trend":"warming"},
         "room":{"f":63.0,"usual_f":70.0,"bias_f":2.0,"age_min":40,"source":"pod","reason":"x"},
         "wake":{"wake_time":"07:00","window_min":30,"vibration_power":50},
         "wake_alert":{"ringing":false,"snoozed_until":null,"snooze_count":0,"snooze_min":9},
         "something_new":{"a":1}}
        """
        let s = try JSON.decoder.decode(BedStatus.self, from: Data(json.utf8))
        XCTAssertEqual(s.headingLevel, -44)
        XCTAssertEqual(s.room?.biasF, 2.0)
        XCTAssertEqual(s.wake?.wakeTime, "07:00")
        XCTAssertTrue(s.isSessionRunning)
        XCTAssertTrue(s.isAsleep)
        XCTAssertNil(s.targetTempF)
    }

    func testWakeDateRollsToTomorrow() {
        var s = BedStatus()
        s.wake = WakeInfo(wakeTime: "07:00", windowMin: 30, vibrationPower: 50, source: nil)
        let cal = Calendar(identifier: .gregorian)
        let evening = cal.date(from: DateComponents(year: 2026, month: 12, day: 4, hour: 22))!
        let d = s.wakeDate(now: evening, calendar: cal)!
        XCTAssertEqual(cal.component(.day, from: d), 5)
        XCTAssertEqual(cal.component(.hour, from: d), 7)
    }
}
