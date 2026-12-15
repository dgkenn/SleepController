import XCTest

final class DayPlanTests: XCTestCase {
    private var cal: Calendar = {
        var c = Calendar(identifier: .gregorian)
        c.timeZone = TimeZone(identifier: "America/New_York")!
        return c
    }()

    private var day: Date { cal.date(from: DateComponents(year: 2026, month: 12, day: 15, hour: 9))! }

    func testWatchTodayDecodesTheDayPlan() throws {
        let json = """
        {"caffeine_cutoff": "14:00",
         "day_plan": {"call": "RECOVER", "label": "Recover", "headline": "Recover: go easy",
                      "training_line": "Easy · Zone 1-2 only · volume about half",
                      "caffeine_cutoff": "12:15", "bed": "22:15", "wind_down": "21:15",
                      "earlier_by_min": 30, "actions": ["In bed by 22:15", "Easy Zone 1-2"],
                      "illness": false, "tonight_comfort": null, "unknown_key": 1},
         "energy": {"summary": "Best focus window 08:30–11:30.", "best_start": "08:30",
                    "best_end": "11:30", "dip": "14:45", "warnings": []}}
        """.data(using: .utf8)!
        let t = try JSON.decoder.decode(WatchToday.self, from: json)
        XCTAssertEqual(t.dayPlan?.label, "Recover")
        XCTAssertEqual(t.dayPlan?.trainingLine, "Easy · Zone 1-2 only · volume about half")
        XCTAssertEqual(t.dayPlan?.windDown, "21:15")
        XCTAssertEqual(t.dayPlan?.earlierByMin, 30)
        XCTAssertEqual(t.dayPlan?.actions?.count, 2)
        XCTAssertEqual(t.energy?.bestEnd, "11:30")
        // the plan's earlier cutoff wins over the plain one
        XCTAssertEqual(t.cutoffToday, "12:15")
        XCTAssertEqual(WatchToday().cutoffToday, "14:00")
    }

    func testEnergyTimesAfterMidnightLandOnTheNextDay() {
        let d = EnergyMath.date("00:30", wake: "07:00", on: day, calendar: cal)!
        XCTAssertEqual(cal.component(.day, from: d), 16)
        let e = EnergyMath.date("09:30", wake: "07:00", on: day, calendar: cal)!
        XCTAssertEqual(cal.component(.day, from: e), 15)
        XCTAssertNil(EnergyMath.date("nope", wake: "07:00", on: day, calendar: cal))
    }

    func testSeriesAndSpansAreClippedToTheCurve() throws {
        let json = """
        {"wake": "07:00", "bed": "00:30", "step_min": 15,
         "points": [{"t": "07:00", "alertness": 10, "zone": "low"},
                    {"t": "12:00", "alertness": 70, "zone": "peak"},
                    {"t": "00:30", "alertness": 20}],
         "best_window": {"start": "09:30", "end": "11:45", "peak": "10:30", "alertness": 75},
         "dip": {"clock": "14:30", "start": "14:00", "end": "15:15", "alertness": 60},
         "events": [{"start": "06:00", "end": "08:00", "title": "Gym"},
                    {"start": "14:00", "end": "15:00", "title": "Review", "warning": "dip"}]}
        """.data(using: .utf8)!
        let f = try JSON.decoder.decode(EnergyForecast.self, from: json)
        let s = EnergyMath.series(f, on: day, calendar: cal)
        XCTAssertEqual(s.count, 3)
        XCTAssertEqual(s.last.map { cal.component(.day, from: $0.date) }, 16)
        XCTAssertEqual(s.last?.zone, "steady")
        let spans = EnergyMath.spans(f, on: day, calendar: cal)
        XCTAssertEqual(spans.map(\.kind), ["focus", "dip", "event", "warning"])
        // the 06:00 event starts before the curve: clipped to the 07:00 wake
        XCTAssertEqual(spans[2].start, s.first?.date)
    }
}
