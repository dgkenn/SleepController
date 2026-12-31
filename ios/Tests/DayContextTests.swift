import XCTest

final class DayContextTests: XCTestCase {
    private var cal: Calendar = {
        var c = Calendar(identifier: .gregorian)
        c.timeZone = TimeZone(identifier: "America/New_York")!
        return c
    }()

    private func at(_ h: Int, _ m: Int = 0, day: Int = 14) -> Date {
        cal.date(from: DateComponents(year: 2026, month: 12, day: day, hour: h, minute: m))!
    }

    private func today(bed: String? = "23:30", wake: String? = "07:30") -> WatchToday {
        var t = WatchToday()
        var p = TonightPlan()
        p.inBedBy = bed
        p.wake = wake
        t.tonight = p
        return t
    }

    func testPhasesThroughTheDay() {
        let t = today()
        XCTAssertEqual(DayContext.phase(now: at(8), sessionRunning: false, today: t, calendar: cal), .morning)
        XCTAssertEqual(DayContext.phase(now: at(13), sessionRunning: false, today: t, calendar: cal), .day)
        XCTAssertEqual(DayContext.phase(now: at(20), sessionRunning: false, today: t, calendar: cal), .evening)
        XCTAssertEqual(DayContext.phase(now: at(22, 45), sessionRunning: false, today: t, calendar: cal), .bedtime)
        XCTAssertEqual(DayContext.phase(now: at(23, 50), sessionRunning: false, today: t, calendar: cal), .bedtime)
        XCTAssertEqual(DayContext.phase(now: at(2), sessionRunning: true, today: t, calendar: cal), .night)
    }

    func testANightOnTheBedWhileYouAreAwayFollowsTheClock() {
        let t = today()
        func phase(_ h: Int) -> DayPhase {
            DayContext.phase(now: at(h), sessionRunning: true, today: t, away: true, calendar: cal)
        }
        XCTAssertEqual(phase(8), .morning)
        XCTAssertEqual(phase(13), .day)
        XCTAssertEqual(phase(20), .evening)
        XCTAssertEqual(phase(23), .bedtime)
        XCTAssertEqual(phase(2), .bedtime)
        XCTAssertEqual(DayContext.phase(now: at(13), sessionRunning: true, today: t, away: false,
                                        calendar: cal), .night)
    }

    func testBedtimeAfterMidnightIsTonight() {
        let t = today(bed: "00:30")
        XCTAssertEqual(DayContext.phase(now: at(23, 45), sessionRunning: false, today: t, calendar: cal), .bedtime)
        XCTAssertEqual(DayContext.minutesUntil("00:30", now: at(23, 45), calendar: cal), 45)
        XCTAssertEqual(DayContext.phase(now: at(21), sessionRunning: false, today: t, calendar: cal), .evening)
    }

    func testWithoutAPlanFallsBackToTheClock() {
        XCTAssertEqual(DayContext.phase(now: at(19), sessionRunning: false, today: nil, calendar: cal), .evening)
        XCTAssertEqual(DayContext.phase(now: at(23), sessionRunning: false, today: nil, calendar: cal), .bedtime)
        XCTAssertEqual(DayContext.phase(now: at(9), sessionRunning: false, today: nil, calendar: cal), .morning)
        XCTAssertEqual(DayContext.phase(now: at(15), sessionRunning: false, today: nil, calendar: cal), .day)
    }

    func testDecodesTheBoxPayload() throws {
        let json = """
        {"generated":"2026-12-14T15:00:00","away":false,"tonight":{"in_bed_by":"23:30","wake":"07:30"},
         "caffeine_cutoff":"14:00","caffeine_mg":158,"daylight_min":12,"daylight_goal_min":30,
         "last_night":{"date":"2026-12-13","sleep_h":6.9,"wake_ups":3},
         "travel_today":{"phase":"before","home":{"seek_light":["06:30","09:30"]}}}
        """.data(using: .utf8)!
        let t = try JSON.decoder.decode(WatchToday.self, from: json)
        XCTAssertEqual(t.tonight?.inBedBy, "23:30")
        XCTAssertEqual(t.lastNight?.sleepH, 6.9)
        XCTAssertEqual(t.travelToday?.home?.seekLight, ["06:30", "09:30"])
    }
}
