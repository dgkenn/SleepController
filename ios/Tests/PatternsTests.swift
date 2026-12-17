import XCTest

/// The Patterns pictures: deviation grid, stacked nights, week strips, driver dots, event marks,
/// and the unit-coordinate accessors of ProfileLayout.
final class PatternsTests: XCTestCase {
    private func decode<T: Decodable>(_ type: T.Type, _ json: String) throws -> T {
        try JSON.decoder.decode(type, from: Data(json.utf8))
    }

    // MARK: deviations

    private let devJSON = """
    {"days": 3, "generated": "2026-12-17T07:42", "dates": ["2026-12-14", "2026-12-15", "2026-12-16"],
     "rows": [
      {"key": "resp", "title": "Breathing rate", "kind": "biomarker", "good_direction": "lower",
       "cells": [{"date": "2026-12-14", "value": 14.1, "z": 0.4, "tone": "usual"},
                 {"date": "2026-12-15", "value": null, "z": null, "tone": "none"},
                 {"date": "2026-12-16", "value": 17.0, "z": 3.0, "tone": "attention"}],
       "unusual": 1},
      {"key": "deep", "title": "Deep sleep", "kind": "night", "good_direction": "higher",
       "cells": [{"date": "2026-12-16", "value": 90, "z": -8, "tone": "good"}], "unusual": 0}],
     "worst_dates": ["2026-12-16"]}
    """

    func testDeviationDecodeAndLayout() throws {
        let r = try decode(DeviationReport.self, devJSON)
        XCTAssertEqual(r.dates?.count, 3)
        XCTAssertEqual(r.rows?[0].cells?[1].value, nil)
        let l = DeviationLayout.make(r)
        XCTAssertEqual(l.rowCount, 2)
        XCTAssertEqual(l.columnCount, 3)
        XCTAssertFalse(l.isEmpty)
        XCTAssertEqual(l.rows[0].cells.map { $0.tone }, [.usual, .none, .attention])
        XCTAssertEqual(l.rows[0].cells[2].intensity, 0.75, accuracy: 1e-9)
        XCTAssertEqual(l.rows[0].cells[0].intensity, 0)
        // a row with a single cell is padded to the full width, matched by date
        XCTAssertEqual(l.rows[1].cells.count, 3)
        XCTAssertEqual(l.rows[1].cells.map { $0.tone }, [.none, .none, .good])
        XCTAssertEqual(l.rows[1].cells[2].intensity, 1)   // clamped
        XCTAssertEqual(l.worstColumns, [2])
        // the first label gives way to the last one when they would touch
        XCTAssertEqual(l.dateLabels, [DeviationDateLabel(column: 2, text: "16 Dec")])
        XCTAssertEqual(l.rows[0].spoken, "Breathing rate: 1 unusual night.")
        XCTAssertEqual(l.rows[1].spoken, "Deep sleep: all nights usual.")
    }

    func testDeviationMaxRowsAndEmpty() throws {
        let r = try decode(DeviationReport.self, devJSON)
        XCTAssertEqual(DeviationLayout.make(r, maxRows: 1).rowCount, 1)
        let e = DeviationLayout.make(DeviationReport())
        XCTAssertTrue(e.isEmpty)
        XCTAssertEqual(e.rowCount, 0)
        XCTAssertTrue(e.dateLabels.isEmpty)
        XCTAssertTrue(e.spoken.contains("Nothing"))
        XCTAssertTrue(try decode(DeviationReport.self, "{}").rows == nil)
    }

    func testDeviationDatesFromFirstRowWhenMissingAndUnknownTone() throws {
        let r = try decode(DeviationReport.self, """
        {"rows": [{"key": "a", "cells": [{"date": "2026-12-01", "value": 1, "z": 5, "tone": "wild"},
                                         {"date": "2026-12-02", "value": 1, "z": 0, "tone": "usual"}]}]}
        """)
        let l = DeviationLayout.make(r)
        XCTAssertEqual(l.dates, ["2026-12-01", "2026-12-02"])
        XCTAssertEqual(l.rows[0].cells[0].tone, .none)
        XCTAssertEqual(l.rows[0].title, "A")
    }

    func testDeviationDateLabelsEvery7th() {
        let dates: [String] = (1...30).map { (d: Int) -> String in
            d < 10 ? "2026-11-0\(d)" : "2026-11-\(d)"
        }
        let row = DeviationRow(key: "a", cells: dates.map { DeviationCell(date: $0, value: 1, z: 0, tone: "usual") })
        let l = DeviationLayout.make(DeviationReport(dates: dates, rows: [row]))
        // column 28 gives way to the last column (29), which is the newest night
        XCTAssertEqual(l.dateLabels.map { $0.column }, [0, 7, 14, 21, 29])
        XCTAssertEqual(l.dateLabels.first?.text, "1 Nov")
    }

    func testDeviationGarbage() throws {
        let r = try decode(DeviationReport.self, """
        {"days": "x", "dates": [1, null, "2026-12-01"], "rows": [3, {"cells": "no"}], "worst_dates": 4}
        """)
        XCTAssertEqual(r.rows?.count, 1)
        let l = DeviationLayout.make(r)
        XCTAssertEqual(l.columnCount, 2)
        XCTAssertEqual(l.rowCount, 1)
    }

    // MARK: events

    func testTrendEventsDecodeAndMarks() throws {
        let t = try decode(TrendsReport.self, """
        {"metrics": [], "events": [{"date": "2026-12-09", "kind": "alcohol", "label": "2 drinks"},
                                   {"date": "2026-12-11", "kind": "mystery"}, 7]}
        """)
        XCTAssertEqual(t.events?.count, 2)
        XCTAssertEqual(t.events?[0].text, "2 drinks")
        XCTAssertEqual(t.events?[0].symbol, "wineglass")
        XCTAssertEqual(t.events?[1].text, "Note")
        let marks = (t.events ?? []).marks(dates: ["2026-12-09", "2026-12-10", "2026-12-11"])
        XCTAssertEqual(marks.map { $0.x }, [0, 1])
        XCTAssertTrue((t.events ?? []).marks(dates: ["2025-01-01"]).isEmpty)
        XCTAssertTrue((t.events ?? []).marks(dates: []).isEmpty)
        XCTAssertNil(try decode(TrendsReport.self, "{\"metrics\": []}").events)
    }

    // MARK: stacked nights

    private let stackedJSON = """
    {"days": 2, "clock_start": "18:00",
     "nights": [
      {"date": "2026-12-16", "source": "apple", "in_bed": [300, 780], "asleep": [312, 775],
       "segments": [[312, 340, "light"], [340, 400, "deep"], [400, 410, "mystery"], [410, 400, "rem"], "junk"],
       "awakenings": [480, 530]},
      {"date": "2026-12-15", "source": "ours", "in_bed": null, "asleep": null, "segments": [], "awakenings": []}],
     "usual": {"bedtime": 302, "wake": 778, "spread_bed_min": 24, "spread_wake_min": 18},
     "summary": "Bedtime varied by about 25 min."}
    """

    func testStackedDecodeAndLayout() throws {
        let r = try decode(StackedNightsReport.self, stackedJSON)
        XCTAssertEqual(r.nights?.count, 2)
        XCTAssertEqual(r.nights?[0].segments?.count, 4)   // "junk" dropped
        XCTAssertEqual(r.nights?[0].segments?[1].stage, .deep)
        XCTAssertNil(r.nights?[0].segments?[2].stage)
        let l = StackedNightLayout.make(r)
        XCTAssertFalse(l.isEmpty)
        XCTAssertEqual(l.rows.count, 2)
        XCTAssertEqual(l.rows[0].y1, 1, accuracy: 1e-9)
        XCTAssertEqual(l.rows[0].y0, 0.5, accuracy: 1e-9)
        XCTAssertEqual(l.rows[1].y0, 0, accuracy: 1e-9)
        XCTAssertEqual(l.rows[0].label, "16 Dec")
        XCTAssertEqual(l.rows[0].inBed?.x0 ?? -1, 300.0 / 1080, accuracy: 1e-9)
        XCTAssertEqual(l.rows[0].asleep?.x1 ?? -1, 775.0 / 1080, accuracy: 1e-9)
        XCTAssertNil(l.rows[1].inBed)
        // the backwards segment is dropped; light, deep and the unknown-stage one stay
        XCTAssertEqual(l.rows[0].segments.count, 3)
        XCTAssertEqual(l.rows[0].awakenings.count, 2)
        XCTAssertEqual(l.xLabels.map { $0.text }, ["20", "00", "04", "08"])
        XCTAssertEqual(l.xLabels[0].x, 120.0 / 1080, accuracy: 1e-9)
        XCTAssertEqual(l.hourTicks.count, 19)
        XCTAssertEqual(l.usualBedtimeX ?? -1, 302.0 / 1080, accuracy: 1e-9)
        XCTAssertEqual(l.bedBand?.x0 ?? -1, 278.0 / 1080, accuracy: 1e-9)
        XCTAssertEqual(l.wakeBand?.x1 ?? -1, 796.0 / 1080, accuracy: 1e-9)
        XCTAssertEqual(l.summary, "Bedtime varied by about 25 min.")
        XCTAssertTrue(l.spoken.hasPrefix("Your last 2 nights on one clock."))
    }

    func testStackedEmptyAndClamp() throws {
        let e = StackedNightLayout.make(StackedNightsReport())
        XCTAssertTrue(e.isEmpty)
        XCTAssertTrue(e.rows.isEmpty)
        XCTAssertNil(e.usualBedtimeX)
        XCTAssertEqual(e.xLabels.map { $0.text }, ["20", "00", "04", "08"])
        let r = try decode(StackedNightsReport.self, """
        {"nights": [{"date": "2026-12-16", "in_bed": [-50, 5000], "usual": 1}], "usual": {"bedtime": 5000}}
        """)
        let l = StackedNightLayout.make(r)
        XCTAssertEqual(l.rows[0].inBed?.x0, 0)
        XCTAssertEqual(l.rows[0].inBed?.x1, 1)
        XCTAssertEqual(l.usualBedtimeX, 1)
        XCTAssertNil(l.bedBand)
    }

    func testStackedOtherClockStart() {
        let l = StackedNightLayout.make(StackedNightsReport(clockStart: "20:00"), span: 960)
        XCTAssertEqual(l.xLabels.map { $0.text }, ["20", "00", "04", "08"])
        XCTAssertEqual(l.xLabels[0].x, 0)
        XCTAssertEqual(StackedNightLayout.startMinute("bad"), 1080)
    }

    // MARK: week strips

    func testWeeksDecodeAndLayout() throws {
        let r = try decode(WeekReport.self, """
        {"week": {"from": "2026-12-10", "to": "2026-12-16"},
         "measures": [
          {"key": "asleep", "title": "Time asleep", "unit": "min", "good_direction": "higher",
           "this_week": 431.0, "n": 6,
           "before": {"mean": 418.0, "low": 402.0, "high": 433.0, "weeks": 4},
           "change": 13.0, "tone": "good", "text": "13 min more than your last four weeks."},
          {"key": "steps", "title": "Steps", "this_week": 8000, "before": null, "tone": "usual"},
          {"key": "empty"}]}
        """)
        let l = WeekCompareLayout.make(r)
        XCTAssertEqual(l.weekLabel, "10 Dec to 16 Dec")
        XCTAssertEqual(l.strips.count, 2)   // no data at all: left out
        let a = l.strips[0]
        XCTAssertEqual(a.tone, .good)
        XCTAssertEqual(a.thisText, "431 min")
        XCTAssertEqual(a.beforeText, "402 to 433 min")
        for v in [a.beforeX0, a.beforeX1, a.meanX, a.dotX] {
            let x = try XCTUnwrap(v)
            XCTAssertTrue(x >= 0 && x <= 1)
        }
        XCTAssertLessThan(try XCTUnwrap(a.beforeX0), try XCTUnwrap(a.beforeX1))
        XCTAssertLessThan(try XCTUnwrap(a.dotX), try XCTUnwrap(a.beforeX1) + 0.2)
        XCTAssertEqual(a.text, "13 min more than your last four weeks.")
        XCTAssertTrue(a.spoken.contains("Time asleep: 431 min this week."))
        let b = l.strips[1]
        XCTAssertNil(b.beforeX0)
        XCTAssertNil(b.beforeText)
        XCTAssertNotNil(b.dotX)
    }

    func testWeeksEmptyAndFlat() throws {
        XCTAssertTrue(WeekCompareLayout.make(WeekReport()).isEmpty)
        XCTAssertNil(WeekCompareLayout.make(WeekReport()).weekLabel)
        let m = WeekMeasure(key: "k", thisWeek: 5, before: WeekBefore(mean: 5, low: 5, high: 5, weeks: 4))
        let s = WeekCompareLayout.make(WeekReport(measures: [m])).strips[0]
        XCTAssertEqual(s.dotX ?? -1, 0.5, accuracy: 1e-9)
        XCTAssertTrue((s.beforeX0 ?? -1) >= 0 && (s.beforeX1 ?? 2) <= 1)
    }

    // MARK: driver dots

    func testDriverNightsDecodeAndDots() throws {
        let rep = try decode(DriversReport.self, """
        {"findings": [{"factor": "late_caffeine", "outcome": "hrv", "unit": "ms",
          "nights": [{"date": "2026-12-16", "with": true, "value": 40},
                     {"date": "2026-12-15", "with": true, "value": 50},
                     {"date": "2026-12-14", "with": false, "value": 60},
                     {"date": "2026-12-13", "with": false, "value": 70},
                     {"date": "2026-12-12", "with": false, "value": 80},
                     {"date": "2026-12-11", "with": null, "value": 80},
                     {"date": "2026-12-10", "with": true, "value": null}, 4]}]}
        """)
        let f = try XCTUnwrap(rep.findings?.first)
        XCTAssertEqual(f.nights?.count, 7)
        let l = DriverDotsLayout.make(f)
        XCTAssertFalse(l.isEmpty)
        XCTAssertEqual(l.withDots.count, 2)
        XCTAssertEqual(l.withoutDots.count, 3)
        XCTAssertEqual(l.withMedian, 45)
        XCTAssertEqual(l.withoutMedian, 70)
        XCTAssertLessThan(try XCTUnwrap(l.withMedianY), try XCTUnwrap(l.withoutMedianY))
        XCTAssertEqual(l.withLabel, "With (2)")
        XCTAssertEqual(l.withoutLabel, "Without (3)")
        for d in l.withDots + l.withoutDots {
            XCTAssertTrue(d.x >= 0 && d.x <= 1 && d.y >= 0 && d.y <= 1)
        }
        XCTAssertTrue(l.withDots.allSatisfy { $0.x > 0.5 })
        XCTAssertTrue(l.withoutDots.allSatisfy { $0.x < 0.5 })
        XCTAssertEqual(l.yTicks.count, 3)
        XCTAssertTrue(l.spoken.contains("Late caffeine"))
        XCTAssertTrue(l.spoken.contains("With it: typical 45 ms over 2 nights."))
    }

    func testDriverDotsEmptyAndOneSided() throws {
        let none = try decode(DriverFinding.self, "{\"factor\": \"x\"}")
        XCTAssertNil(none.nights)
        let l = DriverDotsLayout.make(none)
        XCTAssertTrue(l.isEmpty)
        XCTAssertNil(l.withMedianY)
        XCTAssertTrue(l.yTicks.isEmpty)
        let one = try decode(DriverFinding.self, "{\"nights\": [{\"with\": true, \"value\": 3}]}")
        let o = DriverDotsLayout.make(one)
        XCTAssertFalse(o.isEmpty)
        XCTAssertNil(o.withoutMedianY)
        XCTAssertEqual(o.withMedian, 3)
        XCTAssertTrue(o.withDots[0].y >= 0 && o.withDots[0].y <= 1)
    }

    func testDriverDotsCapsNights() throws {
        let many: [DriverNight] = (0..<200).map { (i: Int) -> DriverNight in
            DriverNight(date: "d\(i)", with: i % 2 == 0, value: Double(i))
        }
        var f = try decode(DriverFinding.self, "{}")
        f.nights = many
        let l = DriverDotsLayout.make(f)
        XCTAssertEqual(l.withDots.count + l.withoutDots.count, 120)
    }

    // MARK: ProfileLayout unit coordinates

    func testProfileUnitCoordinates() {
        let bins: [ProfileBin] = [
            ProfileBin(hour: 20, median: 60, low: 50, high: 70, latest: 100),
            ProfileBin(hour: 21, median: 60, low: 50, high: 70, latest: 40),
            ProfileBin(hour: 22, median: 60, low: 50, high: 70, latest: 60, flag: "high"),
        ]
        let l = ProfileLayout.make(SignalProfile(key: "k", span: "night", bins: bins))
        XCTAssertEqual(l.unitX(0), 0)
        XCTAssertEqual(l.unitX(1), 0.5)
        XCTAssertEqual(l.unitX(2), 1)
        XCTAssertEqual(l.unitY(l.yMin), 0, accuracy: 1e-9)
        XCTAssertEqual(l.unitY(l.yMax), 1, accuracy: 1e-9)
        let p = l.unit(l.latest[0][0])
        XCTAssertEqual(p.x, 0)
        XCTAssertTrue(p.y > 0.9 && p.y < 1)
        let band = l.unitBands()
        XCTAssertEqual(band.count, 1)
        XCTAssertLessThan(band[0][0].low, band[0][0].high)
        XCTAssertEqual(l.unitRuns(l.median)[0].count, 3)
        XCTAssertEqual(l.unit(l.flagged[0]).x, 1)
        XCTAssertEqual(l.unitLabels().first?.x, 0)
        let single = ProfileLayout.make(SignalProfile(key: "k", bins: [ProfileBin(hour: 1, median: 1, low: 0, high: 2)]))
        XCTAssertEqual(single.unitX(0), 0.5)
    }
}
