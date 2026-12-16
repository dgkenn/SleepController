import XCTest

/// The one grammar every number is shown in (Shared/MetricGrammar.swift): value with unit, your
/// range, a colour only outside it, the trend in words, "not enough data", and the sparkline.
final class MetricGrammarTests: XCTestCase {
    func testInsideYourRangeHasNoColour() {
        let d = MetricGrammar.display(title: "Resting heart rate", value: 52, unit: "bpm", low: 50, high: 58,
                                      goodDirection: "lower", slopePerWeek: -0.4, trendP: 0.03)
        XCTAssertEqual(d.valueText, "52 bpm")
        XCTAssertEqual(d.tone, .usual)
        XCTAssertEqual(d.statusText, "Within your usual range")
        XCTAssertEqual(d.rangeText, "usual 50–58 bpm")
        XCTAssertEqual(d.trend, .falling)
        XCTAssertEqual(d.trendText, "Falling 0.4 bpm a week")
        XCTAssertNil(d.note)
        let r = try? XCTUnwrap(d.range)
        XCTAssertNotNil(r?.dot)
        XCTAssertEqual(d.spoken, "52 bpm, Within your usual range, usual 50 to 58 bpm, Falling 0.4 bpm a week")
    }

    func testOutsideYourRangeIsColouredByWhichWayIsGood() {
        let hrvUp = MetricGrammar.display(title: "HRV", value: 61, unit: "ms", low: 40, high: 56, goodDirection: "higher")
        XCTAssertEqual(hrvUp.tone, .better)
        XCTAssertEqual(hrvUp.statusText, "Above your usual range")
        let hrUp = MetricGrammar.display(title: "HR", value: 61, unit: "bpm", low: 40, high: 56, goodDirection: "lower")
        XCTAssertEqual(hrUp.tone, .attention)
        let low = MetricGrammar.display(title: "Sleep", value: 300, unit: "min", low: 430, high: 480, goodDirection: "higher")
        XCTAssertEqual(low.tone, .attention)
        XCTAssertEqual(low.statusText, "Below your usual range")
        // no direction: anything outside is worth a look
        let neither = MetricGrammar.display(title: "Bed", value: 90, unit: "°F", low: 78, high: 84)
        XCTAssertEqual(neither.tone, .attention)
        XCTAssertEqual(neither.valueText, "90°F")
    }

    func testTheBoxStatusWins() {
        let d = MetricGrammar.display(title: "X", value: 5, unit: nil, low: 1, high: 9, status: "high")
        XCTAssertEqual(d.statusText, "Above your usual range")
        XCTAssertEqual(d.tone, .attention)
    }

    func testNotEnoughData() {
        let none = MetricGrammar.display(title: "HRV", value: 48, unit: "ms", readings: 3)
        XCTAssertEqual(none.tone, .unknown)
        XCTAssertNil(none.range)
        XCTAssertNil(none.rangeText)
        XCTAssertEqual(none.statusText, "Not enough data yet")
        XCTAssertEqual(none.note, "Not enough data yet: 3 readings so far. Your own range needs about two weeks.")
        XCTAssertEqual(none.valueText, "48 ms")
        XCTAssertEqual(MetricGrammar.insufficientNote(readings: 1),
                       "Not enough data yet: 1 reading so far. Your own range needs about two weeks.")
        XCTAssertEqual(MetricGrammar.insufficientNote(readings: nil), "Not enough data yet: no readings so far.")
        // a range but no reading today
        let noValue = MetricGrammar.display(title: "HRV", value: nil, unit: "ms", low: 40, high: 56)
        XCTAssertEqual(noValue.valueText, "--")
        XCTAssertFalse(noValue.hasValue)
        XCTAssertEqual(noValue.statusText, "No reading yet")
        XCTAssertEqual(noValue.tone, .unknown)
        XCTAssertNil(noValue.range?.dot)
        // a reversed or broken range is no range
        XCTAssertFalse(MetricGrammar.hasRange(low: 9, high: 1))
        XCTAssertFalse(MetricGrammar.hasRange(low: .nan, high: 1))
        XCTAssertEqual(MetricGrammar.display(title: "X", value: .infinity, unit: nil, low: 1, high: 2).valueText, "--")
    }

    func testMinutesReadAsHours() {
        XCTAssertEqual(MetricGrammar.valueText(452, unit: "min"), "7 h 32 min")
        XCTAssertEqual(MetricGrammar.valueText(38, unit: "min"), "38 min")
        XCTAssertEqual(MetricGrammar.valueText(14.12, unit: "/min"), "14.1 /min")
        XCTAssertEqual(MetricGrammar.valueText(94.2, unit: "%"), "94.2%")
        XCTAssertEqual(MetricGrammar.valueText(nil, unit: "ms"), "--")
        XCTAssertEqual(MetricGrammar.spanText(low: 430, high: 480, unit: "min"), "7 h 10 min–8 h")
        XCTAssertEqual(MetricGrammar.spanText(low: 10, high: 25, unit: "min"), "10–25 min")
        XCTAssertEqual(MetricGrammar.rangeText(low: 50, high: 58, unit: "bpm"), "usual 50–58 bpm")
    }

    func testTrendArrowAndWords() {
        XCTAssertEqual(MetricGrammar.trend(slopePerWeek: 0.4), .rising)
        XCTAssertEqual(MetricGrammar.trend(slopePerWeek: -3), .falling)
        XCTAssertEqual(MetricGrammar.trend(slopePerWeek: 0), .steady)
        XCTAssertEqual(MetricGrammar.trend(slopePerWeek: 2, p: 0.4), .steady)
        XCTAssertEqual(MetricGrammar.trend(slopePerWeek: 2, direction: "steady"), .steady)
        XCTAssertNil(MetricGrammar.trend(slopePerWeek: nil))
        XCTAssertEqual(MetricGrammar.trend(slopePerWeek: nil, direction: "rising"), .rising)
        XCTAssertEqual(MetricGrammar.trendText(slopePerWeek: 0.4, unit: "ms"), "Rising 0.4 ms a week")
        XCTAssertEqual(MetricGrammar.trendText(slopePerWeek: -3.2, direction: "worsening", unit: "min"),
                       "Falling 3.2 min a week, worsening")
        XCTAssertEqual(MetricGrammar.trendText(slopePerWeek: 2, p: 0.4, unit: "ms"), "Steady")
        XCTAssertNil(MetricGrammar.trendText(slopePerWeek: nil))
        XCTAssertEqual(MetricTrend.rising.symbol, "arrow.up.right")
        XCTAssertEqual(MetricTrend.steady.word, "Steady")
        XCTAssertEqual(MetricGrammar.direction(better: 1), "higher")
        XCTAssertEqual(MetricGrammar.direction(better: -1), "lower")
        XCTAssertNil(MetricGrammar.direction(better: 0))
        XCTAssertNil(MetricGrammar.direction(better: nil))
    }

    func testARangeOnItsOwn() {
        let d = MetricGrammar.rangeDisplay(title: "Sleep duration", low: 430, high: 480, median: 455, unit: "min", readings: 85)
        XCTAssertEqual(d.valueText, "7 h 10 min–8 h")
        XCTAssertEqual(d.statusText, "Middle 7 h 35 min, from 85 nights")
        XCTAssertEqual(d.tone, .usual)
        XCTAssertNil(d.range?.dot)
        XCTAssertNotNil(d.range)
        let none = MetricGrammar.rangeDisplay(title: "HRV", low: nil, high: nil, readings: 2)
        XCTAssertEqual(none.tone, .unknown)
        XCTAssertFalse(none.hasValue)
    }

    func testUsualRangesFromRecordsAndTrends() throws {
        let records = try JSON.decoder.decode(RecordsReport.self, from: Data("""
        {"baselines": [{"key": "sleep_min", "name": "Sleep duration", "unit": "min", "median": 455,
                        "low": 430, "high": 480, "n": 85, "better": 1},
                       {"key": "hr_nadir", "name": "Lowest heart rate", "unit": "bpm", "low": 48, "high": 54, "better": -1},
                       {"key": "mood", "low": null, "high": null}]}
        """.utf8))
        let trends = try JSON.decoder.decode(TrendsReport.self, from: Data("""
        {"metrics": [{"key": "hrv", "name": "HRV", "unit": "ms", "better": 1, "series": [],
                      "baseline": {"median": 48, "low": 40, "high": 56, "n": 30},
                      "trend": {"slope_per_week": 0.4, "p": null, "direction": "improving"}},
                     {"key": "sleep_min", "unit": "min", "better": 1, "baseline": {"low": 1, "high": 2}},
                     {"key": "steps", "baseline": {"low": null, "high": null}}]}
        """.utf8))
        XCTAssertEqual(trends.metrics?.first?.trend?.direction, "improving")
        XCTAssertEqual(trends.metrics?.first?.better, 1)
        XCTAssertEqual(records.baselines?.first?.median, 455)
        let u = MetricGrammar.usuals(records: records, trends: trends)
        XCTAssertEqual(Set(u.keys), ["sleepmin", "hrnadir", "hrv"])
        XCTAssertEqual(u[DCKey.norm("sleep_min")]?.low, 430)             // Records wins
        XCTAssertEqual(u[DCKey.norm("sleep_min")]?.goodDirection, "higher")
        XCTAssertEqual(u[DCKey.norm("hr_nadir")]?.goodDirection, "lower")
        XCTAssertEqual(u[DCKey.norm("hrv")]?.high, 56)
        XCTAssertTrue(MetricGrammar.usuals(records: nil, trends: nil).isEmpty)
    }

    func testASeriesInOneSentence() {
        let d0 = Date(timeIntervalSince1970: 1_797_289_200)
        let pts: [DayPoint] = [DayPoint(date: d0, value: 48), DayPoint(date: d0.addingTimeInterval(86400), value: 41),
                               DayPoint(date: d0.addingTimeInterval(2 * 86400), value: 58.25)]
        XCTAssertEqual(DataCenterMath.seriesSummary(pts, unit: "ms"), "3 days, from 41 to 58.2 ms, latest 58.2 ms")
        XCTAssertEqual(DataCenterMath.seriesSummary([], unit: "ms"), "no data")
        XCTAssertEqual(DataCenterMath.seriesSummary([pts[0]], unit: nil), "1 day, from 48 to 48, latest 48")
    }

    func testSparkline() {
        let s = MetricGrammar.spark([50, 55, 60], low: 40, high: 70)
        XCTAssertEqual(s.ys.count, 3)
        XCTAssertEqual(s.bandLow ?? -1, 0, accuracy: 1e-9)
        XCTAssertEqual(s.bandHigh ?? -1, 1, accuracy: 1e-9)
        XCTAssertEqual(s.ys[1], 0.5, accuracy: 1e-9)
        // no band: the values fill the height
        let plain = MetricGrammar.spark([1, 2, 3])
        XCTAssertEqual(plain.ys, [0, 0.5, 1])
        XCTAssertNil(plain.bandLow)
        // flat, short, or not numbers
        XCTAssertEqual(MetricGrammar.spark([5, 5, 5]).ys, [0.5, 0.5, 0.5])
        XCTAssertTrue(MetricGrammar.spark([5]).isEmpty)
        XCTAssertTrue(MetricGrammar.spark([.nan, .infinity]).isEmpty)
        // a year of days is thinned, in order
        let year: [Double] = (0..<365).map { (i: Int) -> Double in Double(i) }
        let thin = MetricGrammar.spark(year, maxPoints: 60)
        XCTAssertLessThanOrEqual(thin.ys.count, 60)
        XCTAssertGreaterThanOrEqual(thin.ys.count, 50)
        XCTAssertEqual(thin.ys, thin.ys.sorted())
        XCTAssertEqual(MetricGrammar.thin([1, 2, 3, 4, 5, 6], maxPoints: 3), [1.5, 3.5, 5.5])
        XCTAssertEqual(MetricGrammar.thin([1, 2, 3], maxPoints: 60), [1, 2, 3])
    }
}
