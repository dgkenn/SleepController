import XCTest

/// Movement breaks, the meal walk and step pace (Shared/Movement.swift), against the box's
/// rules (sleepctl/learning/movement_target.py, movement_breaks.py).
final class MovementTests: XCTestCase {
    private var cal: Calendar = {
        var c = Calendar(identifier: .gregorian)
        c.timeZone = TimeZone(identifier: "America/New_York")!
        return c
    }()

    private func at(_ h: Int, _ m: Int = 0) -> Date {
        cal.date(from: DateComponents(year: 2026, month: 6, day: 30, hour: h, minute: m))!
    }

    func testQuietHoursWrapMidnight() {
        XCTAssertTrue(MovementPlanner.inQuiet(at(22), calendar: cal))
        XCTAssertTrue(MovementPlanner.inQuiet(at(3), calendar: cal))
        XCTAssertFalse(MovementPlanner.inQuiet(at(8), calendar: cal))
        XCTAssertFalse(MovementPlanner.inQuiet(at(21, 29), calendar: cal))
        XCTAssertEqual(MovementPlanner.minutes("21:30"), 1290)
        XCTAssertNil(MovementPlanner.minutes("nope"))
    }

    func testBreaksEveryFiftyMinutesAfterYouLastMoved() {
        let p = MovementPlanner.breakPrompts(lastMove: at(9), now: at(9, 5), calendar: cal)
        XCTAssertEqual(p, [at(9, 50), at(10, 40), at(11, 30), at(12, 20)])
    }

    func testBreakNeverSoonerThanTenMinutes() {
        let p = MovementPlanner.breakPrompts(lastMove: at(7), now: at(10), maxCount: 1, calendar: cal)
        XCTAssertEqual(p, [at(10, 10)])
    }

    func testMeetingPushesThePromptToJustAfter() {
        let meeting = DateInterval(start: at(9, 30), end: at(10, 15))
        let p = MovementPlanner.breakPrompts(lastMove: at(9), now: at(9, 5), busy: [meeting],
                                             maxCount: 2, calendar: cal)
        XCTAssertEqual(p, [at(10, 17), at(11, 7)])
    }

    func testNoBreaksIntoTheQuietHours() {
        let p = MovementPlanner.breakPrompts(lastMove: at(20), now: at(20, 5), calendar: cal)
        XCTAssertEqual(p, [at(20, 50)])
    }

    func testMealWalkPrompt() {
        XCTAssertEqual(MovementPlanner.mealWalkPrompt(mealAt: at(12), calendar: cal), at(12, 12))
        XCTAssertNil(MovementPlanner.mealWalkPrompt(mealAt: at(21, 25), calendar: cal))
        let meeting = DateInterval(start: at(12, 5), end: at(13))
        XCTAssertNil(MovementPlanner.mealWalkPrompt(mealAt: at(12), busy: [meeting], calendar: cal))
    }

    func testBusyBlocksFromTheBox() {
        let tz = cal.timeZone
        var b = MoveBusyBlock()
        b.start = "2026-06-30T09:00"
        b.end = "2026-06-30T10:30"
        let blocks = MovementPlanner.blocks([b, MoveBusyBlock()], timeZone: tz)
        XCTAssertEqual(blocks.count, 1)
        XCTAssertEqual(blocks.first?.start, at(9))
        XCTAssertEqual(blocks.first?.end, at(10, 30))
    }

    func testPaceMatchesTheBox() {
        // steps evenly 08:00-20:00: by 13:00, 5/12 of the day
        var profile = [Double](repeating: 0, count: 24)
        for h in 0..<24 { profile[h] = h < 8 ? 0 : min(1, Double(h - 7) / 12) }
        XCTAssertEqual(MovementPlanner.pace(soFar: 3300, target: 8000, profile: profile, now: at(13), calendar: cal), "on pace")
        XCTAssertEqual(MovementPlanner.pace(soFar: 1000, target: 8000, profile: profile, now: at(13), calendar: cal), "behind")
        XCTAssertEqual(MovementPlanner.pace(soFar: 5000, target: 8000, profile: profile, now: at(13), calendar: cal), "ahead")
        XCTAssertEqual(MovementPlanner.pace(soFar: 9000, target: 8000, profile: profile, now: at(13), calendar: cal), "done")
        XCTAssertEqual(MovementPlanner.pace(soFar: 0, target: 8000, profile: profile, now: at(7), calendar: cal), "early")
    }

    func testDecodesTheBoxReplies() throws {
        let movement = """
        {"date": "2026-06-30", "mode": "push", "readiness_call": "Ready", "multiplier": 1.1,
         "steps": {"target": 8800, "usual": 8000, "so_far": 4210, "pace": "on pace",
                   "expected_by_now": 3600, "personal": true, "base_days": 14},
         "active_energy": {"target_kcal": 550, "so_far_kcal": 210, "pace": "behind"},
         "profile": [0, 0.5, 1], "meal_walks": [{"at": "12:30", "kind": "meal", "steps_after": 900,
         "status": "walked"}], "headline": "x"}
        """.data(using: .utf8)!
        let m = try JSON.decoder.decode(DayMovement.self, from: movement)
        XCTAssertEqual(m.steps?.soFar, 4210)
        XCTAssertEqual(m.activeEnergy?.targetKcal, 550)
        XCTAssertEqual(m.mealWalks?.first?.status, "walked")
        XCTAssertEqual(MovementPlanner.glance(soFar: 4210, target: 8800, pace: "on pace").hasPrefix("Steps "), true)

        let busy = """
        {"date": "2026-06-30", "busy": [{"start": "2026-06-30T09:00", "end": "2026-06-30T10:00"}],
         "in_meeting": false, "quiet": {"start": "21:30", "end": "08:00"}, "sleeping": false,
         "away": false, "prompts_ok": true, "sit_min": 50, "break_min": 2, "walk_after_meal_min": 12}
        """.data(using: .utf8)!
        let b = try JSON.decoder.decode(MoveDayBusy.self, from: busy)
        XCTAssertEqual(b.sitMin, 50)
        XCTAssertEqual(b.quiet?.start, "21:30")
        XCTAssertEqual(b.walkAfterMealMin, 12)

        let trend = """
        {"verdict": "improving", "score": 2, "headline": "Fitness improving",
         "evidence": [{"signal": "hr_recovery", "recent": 30, "prior": 25, "delta": 5, "vote": 1,
                       "text": "heart-rate recovery up 5 bpm"}],
         "weeks": [{"week": "2026-06-22", "workouts": 2, "hrr1": 30, "resting_hr": 55, "vo2max": null}]}
        """.data(using: .utf8)!
        let t = try JSON.decoder.decode(FitnessTrend.self, from: trend)
        XCTAssertEqual(t.verdict, "improving")
        XCTAssertEqual(t.weeks?.first?.restingHr, 55)
        XCTAssertEqual(t.evidence?.first?.vote, 1)
    }
}
