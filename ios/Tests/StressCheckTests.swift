import XCTest

/// The Watch's daytime stress check (Shared/StressCheck.swift) and the day endpoints' JSON
/// (Shared/DayCoach.swift). Synthetic numbers only.
final class StressCheckTests: XCTestCase {
    private var cal: Calendar = {
        var c = Calendar(identifier: .gregorian)
        c.timeZone = TimeZone(identifier: "America/New_York")!
        return c
    }()

    private func at(_ h: Int, _ m: Int = 0) -> Date {
        cal.date(from: DateComponents(year: 2026, month: 12, day: 15, hour: h, minute: m))!
    }

    /// Readings every 5 min ending at `end`.
    private func hr(_ bpms: [Double], end: Date) -> [HRSample] {
        bpms.enumerated().map { i, b in
            HRSample(at: end.addingTimeInterval(-Double(bpms.count - 1 - i) * 300), bpm: b)
        }
    }

    private func check(_ s: [HRSample], steps: Double = 0, now: Date, prompts: [Date] = [],
                       workoutEnd: Date? = nil, snoozed: Date? = nil) -> StressCheck.Decision {
        StressCheck.evaluate(samples: s, stepsInWindow: steps, restingBPM: 60, now: now,
                             prompts: prompts, lastWorkoutEnd: workoutEnd, snoozedUntil: snoozed,
                             calendar: cal)
    }

    func testRaisedAtRestPrompts() {
        let now = at(11)
        XCTAssertEqual(StressCheck.threshold(restingBPM: 60), 75)
        let d = check(hr([82, 85, 80], end: now.addingTimeInterval(-60)), now: now)
        XCTAssertTrue(d.prompt, d.reason)
    }

    func testNotRaisedMovingOrOneReading() {
        let now = at(11)
        XCTAssertFalse(check(hr([82, 70, 80], end: now), now: now).prompt)
        XCTAssertFalse(check(hr([90, 92, 95], end: now), steps: 300, now: now).prompt)
        XCTAssertFalse(check(hr([90], end: now), now: now).prompt)
        // Apple tagged a reading as "active" (moving): not at rest
        var moving = hr([90, 92, 95], end: now)
        moving[1].active = true
        XCTAssertFalse(check(moving, now: now).prompt)
        // readings from half an hour ago are not "now"
        XCTAssertFalse(check(hr([90, 92], end: now.addingTimeInterval(-1200)), now: now).prompt)
    }

    func testQuietHoursWorkoutsAndSnooze() {
        XCTAssertFalse(check(hr([90, 92, 95], end: at(22)), now: at(22)).prompt)
        XCTAssertFalse(check(hr([90, 92, 95], end: at(7)), now: at(7)).prompt)
        let now = at(15)
        XCTAssertFalse(check(hr([90, 92, 95], end: now), now: now,
                             workoutEnd: now.addingTimeInterval(-1800)).prompt)
        XCTAssertFalse(check(hr([90, 92, 95], end: now), now: now,
                             snoozed: now.addingTimeInterval(600)).prompt)
        XCTAssertFalse(StressCheck.evaluate(samples: hr([90, 92], end: now), stepsInWindow: 0,
                                            restingBPM: nil, now: now, prompts: [],
                                            calendar: cal).prompt)
    }

    func testAtMostThreeADayTwoHoursApart() {
        let s = { (now: Date) in self.hr([90, 92, 95], end: now) }
        XCTAssertFalse(check(s(at(12)), now: at(12), prompts: [at(11)]).prompt)
        XCTAssertTrue(check(s(at(14)), now: at(14), prompts: [at(11)]).prompt)
        XCTAssertFalse(check(s(at(18)), now: at(18), prompts: [at(9), at(12), at(15)]).prompt)
        XCTAssertEqual(StressCheck.today([at(9), at(12)], now: at(13), calendar: cal).count, 2)
    }

    func testDayEndpointsDecode() throws {
        let nap = """
        {"suggest": true, "why_not": null, "reason": "4.2 h of sleep debt.", "debt_h": 4.2,
         "duration_min": 20, "cutoff": "15:00", "late": false, "can_arm": true,
         "override_needed": false, "wake": {"method": "pod_vibration", "text": "x"}}
        """
        let n = try JSON.decoder.decode(NapCoach.self, from: Data(nap.utf8))
        XCTAssertEqual(n.durationMin, 20)
        XCTAssertEqual(n.canArm, true)
        XCTAssertEqual(n.wake?.method, "pod_vibration")
        let air = """
        {"latest": {"room": "work", "temp_f": 66.0, "humidity": 40, "co2_ppm": 1300,
         "age_min": 1.0}, "available": true, "co2": "stuffy", "advice": ["a"],
         "prompt": {"kind": "co2", "ppm": 1300, "title": "Open a window?", "body": "b"}}
        """
        let a = try JSON.decoder.decode(DayAir.self, from: Data(air.utf8))
        XCTAssertEqual(a.latest?.co2Ppm, 1300)
        XCTAssertEqual(a.prompt?.title, "Open a window?")
        let rep = """
        {"metrics": [{"key": "resting_hr", "label": "Resting heart rate", "unit": "bpm",
          "now": 62, "before": 56, "change": 6, "trend": "worse", "days": 30,
          "series": [{"date": "2026-11-02", "value": 61.0}]}],
         "missing": [], "focus": {"key": "sleep_h", "title": "More sleep",
          "template": "earlier_bedtime"}, "headline": "Last 30 days."}
        """
        let r = try JSON.decoder.decode(MonthlyReport.self, from: Data(rep.utf8))
        XCTAssertEqual(r.metrics?.first?.trend, "worse")
        XCTAssertEqual(r.focus?.template, "earlier_bedtime")
        let shower = """
        {"available": true, "status": "upcoming", "in_bed_by": "23:00",
         "window": {"start": "21:00", "end": "22:00"}, "best": "21:30"}
        """
        let p = try JSON.decoder.decode(ShowerPlan.self, from: Data(shower.utf8))
        XCTAssertEqual(p.window?.start, "21:00")
        XCTAssertEqual(p.inBedBy, "23:00")
    }
}
