import XCTest

/// The Data tab's replies decode (every contract, full and with fields missing or of the wrong
/// type), and the pure logic behind its screens: the hypnogram, the range bar, status colours,
/// effect bars, plain numbers.
final class DataCenterTests: XCTestCase {
    private func decode<T: Decodable>(_ type: T.Type, _ json: String) throws -> T {
        try JSON.decoder.decode(type, from: Data(json.utf8))
    }

    // MARK: /biomarkers

    func testBiomarkersFull() throws {
        let r = try decode(BiomarkersReport.self, """
        {"generated": "2026-12-16T07:00:00",
         "markers": [
          {"key": "resting_hr", "name": "Resting heart rate", "group": "heart", "unit": "bpm",
           "latest": {"date": "2026-12-15", "value": 52.0, "quality": "good"},
           "baseline": {"median": 54, "low": 50, "high": 58, "n": 28},
           "status": "normal", "good_direction": "lower",
           "trend_30d": {"slope_per_week": -0.4, "p": 0.03},
           "evidence": {"summary": "Lower resting HR goes with fitness.",
                        "refs": [{"citation": "Smith 2020", "pmid": 12345678, "doi": "10.1000/xyz",
                                  "finding": "Each 10 bpm ...", "verified": true},
                                 {"citation": "Jones 2019", "verified": false}]},
           "explain": "Your heart's slowest steady rate."},
          {"key": "hrv", "name": "HRV", "group": "cardioresp", "unit": "ms",
           "latest": {"date": "2026-12-15", "value": 61, "quality": 0.9},
           "baseline": {"median": 48, "low": 40, "high": 56, "n": 30},
           "status": "high", "good_direction": "higher"}
         ]}
        """)
        XCTAssertEqual(r.generated, "2026-12-16T07:00:00")
        let m = try XCTUnwrap(r.markers)
        XCTAssertEqual(m.count, 2)
        XCTAssertEqual(m[0].key, "resting_hr")
        XCTAssertEqual(m[0].group, "heart")
        XCTAssertEqual(m[0].latest?.value, 52)
        XCTAssertEqual(m[0].latest?.quality, .string("good"))
        XCTAssertEqual(m[0].baseline?.n, 28)
        XCTAssertEqual(m[0].goodDirection, "lower")
        XCTAssertEqual(m[0].trend30d?.slopePerWeek, -0.4)
        XCTAssertEqual(m[0].trend30d?.p, 0.03)
        XCTAssertEqual(m[0].evidence?.refs?.count, 2)
        XCTAssertEqual(m[0].evidence?.refs?[0].pmid, "12345678")      // a number becomes text
        XCTAssertEqual(m[0].evidence?.refs?[0].verified, true)
        XCTAssertEqual(m[0].evidence?.refs?[0].link?.absoluteString, "https://pubmed.ncbi.nlm.nih.gov/12345678/")
        XCTAssertEqual(m[0].evidence?.refs?[1].verified, false)
        XCTAssertNil(m[0].evidence?.refs?[1].link)
        XCTAssertEqual(m[0].explain, "Your heart's slowest steady rate.")
        XCTAssertEqual(m[1].latest?.quality, .number(0.9))
        XCTAssertEqual(DataCenterMath.tone(status: m[1].status, goodDirection: m[1].goodDirection), .better)

        let groups = DataCenterMath.grouped(m)
        XCTAssertEqual(groups.map { $0.0 }, ["Heart", "Heart & breathing"])
    }

    func testBiomarkersMissingAndWrongFields() throws {
        let empty = try decode(BiomarkersReport.self, "{}")
        XCTAssertNil(empty.markers)
        XCTAssertNil(empty.generated)

        // an empty marker, a bare one, one with wrong types, and a non-object that is dropped
        let r = try decode(BiomarkersReport.self, """
        {"markers": [{}, {"key": "spo2"},
                     {"key": "resp", "latest": {"value": "14.5"}, "baseline": "soon", "status": null,
                      "evidence": {"refs": "none"}, "trend_30d": [1, 2]},
                     5]}
        """)
        let m = try XCTUnwrap(r.markers)
        XCTAssertEqual(m.count, 3)
        XCTAssertNil(m[0].key)
        XCTAssertEqual(m[0].title, "Measure")
        XCTAssertEqual(m[1].title, "Spo2")
        XCTAssertEqual(m[2].latest?.value, 14.5)                         // numeric text
        XCTAssertNil(m[2].baseline)
        XCTAssertNil(m[2].status)
        XCTAssertNil(m[2].evidence?.refs)
        XCTAssertNil(m[2].trend30d)
        XCTAssertEqual(DataCenterMath.tone(status: m[2].status, goodDirection: nil), .unknown)
        XCTAssertEqual(DataCenterMath.grouped(m).map { $0.0 }, ["Other"])
    }

    func testBiomarkerSeries() throws {
        let s = try decode(BiomarkerSeries.self, """
        {"key": "hrv", "series": [{"date": "2026-12-14", "value": 50, "quality": "ok"},
                                  {"date": "2026-12-13", "value": 47},
                                  {"date": "2026-12-14", "value": 99},
                                  {"date": "bad", "value": 1},
                                  {"date": "2026-12-12", "value": null}],
         "baseline": {"median": 48, "low": 40, "high": 56}}
        """)
        XCTAssertEqual(s.key, "hrv")
        XCTAssertEqual(s.series?.count, 5)
        XCTAssertNil(s.baseline?.n)
        XCTAssertEqual(s.baseline?.hasRange, true)
        // sorted, one per day, undated and empty days dropped
        let pts = DataCenterMath.points(s.series)
        XCTAssertEqual(pts.map(\.value), [47, 50])

        let bare = try decode(BiomarkerSeries.self, "{}")
        XCTAssertNil(bare.series)
        XCTAssertTrue(DataCenterMath.points(bare.series).isEmpty)
    }

    // MARK: /datacenter/last-night

    func testLastNightFull() throws {
        let r = try decode(LastNightReport.self, """
        {"date": "2026-12-15",
         "in_bed": {"start": "2026-12-15T23:00:00", "end": "2026-12-16T01:00:00"},
         "asleep_min": 452, "in_bed_min": 490, "efficiency": 0.92, "onset_latency_min": 11,
         "stages": {"awake": 10, "light": 60, "deep": 40, "rem": 10,
                    "hypnogram": [["2026-12-15T23:00:00", "awake"], ["2026-12-15T23:10:00", "light"],
                                  ["2026-12-15T23:40:00", "light"], ["2026-12-16T00:10:00", "deep"],
                                  ["2026-12-16T00:50:00", "rem"]]},
         "awakenings": [{"t": "2026-12-16T03:12:00", "min": 6, "cause": "too_warm",
                         "evidence": "bed 4 °F above plan"},
                        {"t": 1765850000, "min": 2, "cause": "noise", "evidence": {"text": "a door"}}],
         "hr": {"nadir": 48, "nadir_time": "2026-12-16T03:30:00", "nadir_frac": 0.55, "dip_pct": 14},
         "hrv": {"rmssd_night": 52, "rmssd_deep": 63},
         "resp": {"rate": 14.2, "vs_baseline": -0.3},
         "spo2": {"min": 91, "below90_min": 0},
         "temps": {"bed_mean_f": 81.5, "room_mean_f": 67, "in_band_frac": 0.86,
                   "adjustments": [{"t": "x"}, {"t": "y"}, {"t": "z"}]},
         "bed_actions": ["Cooled 1 step at 02:10", {"text": "Warmed for the wake-up"}],
         "coverage": {"watch_min": 420, "phone_min": 60, "neither_min": 10},
         "comparisons": {"asleep_min": {"value": 452, "baseline": 440}, "deep_min": "usual"},
         "notes": ["Late caffeine yesterday."]}
        """)
        XCTAssertFalse(r.isEmpty)
        XCTAssertEqual(r.asleepMin, 452)
        XCTAssertEqual(r.efficiency, 0.92)
        XCTAssertEqual(r.onsetLatencyMin, 11)
        XCTAssertEqual(r.stages?.hypnogram?.count, 5)
        XCTAssertEqual(r.awakenings?.count, 2)
        XCTAssertEqual(r.awakenings?[0].cause, "too_warm")
        XCTAssertEqual(r.awakenings?[1].evidence, "a door")              // an object, summarised
        XCTAssertEqual(r.hr?.nadir, 48)
        XCTAssertEqual(r.hr?.dipPct, 14)
        XCTAssertEqual(r.hrv?.rmssdDeep, 63)
        XCTAssertEqual(r.resp?.vsBaseline?.number, -0.3)
        XCTAssertEqual(r.spo2?.below90Min, 0)
        XCTAssertEqual(r.temps?.bedMeanF, 81.5)
        XCTAssertEqual(r.temps?.adjustmentCount, 3)
        XCTAssertEqual(r.bedActions, ["Cooled 1 step at 02:10", "Warmed for the wake-up"])
        XCTAssertEqual(r.coverage?.watchMin, 420)
        XCTAssertEqual(r.comparisons?["deep_min"]?.string, "usual")
        XCTAssertEqual(r.comparisons?["asleep_min"]?["baseline"]?.number, 440)
        XCTAssertEqual(r.notes, ["Late caffeine yesterday."])
        XCTAssertEqual(r.comparisons?.hasContent, true)
        XCTAssertEqual(JSONValue.object([:]).hasContent, false)

        // the hypnogram: light + light merge; the last stretch runs to getting up
        let start = DataCenterMath.moment(r.inBed?.start)
        let end = DataCenterMath.moment(r.inBed?.end)
        XCTAssertNotNil(start)
        let segs = DataCenterMath.segments(r.stages?.hypnogram, start: start, end: end)
        XCTAssertEqual(segs.map(\.stage), [.awake, .light, .deep, .rem])
        let t = Hypnogram.totals(segs)
        XCTAssertEqual(t[.awake] ?? 0, 10, accuracy: 0.01)
        XCTAssertEqual(t[.light] ?? 0, 60, accuracy: 0.01)
        XCTAssertEqual(t[.deep] ?? 0, 40, accuracy: 0.01)
        XCTAssertEqual(t[.rem] ?? 0, 10, accuracy: 0.01)
    }

    func testLastNightMissingFields() throws {
        let r = try decode(LastNightReport.self, "{}")
        XCTAssertTrue(r.isEmpty)
        XCTAssertNil(r.stages)
        XCTAssertNil(r.awakenings)
        XCTAssertNil(r.temps?.adjustmentCount)
        XCTAssertTrue(DataCenterMath.segments(r.stages?.hypnogram).isEmpty)

        let partial = try decode(LastNightReport.self, """
        {"date": "2026-12-15", "asleep_min": "430", "stages": {"deep": 55, "hypnogram": "later"},
         "hr": {}, "awakenings": [null, {"min": 3}], "bed_actions": null, "notes": "one"}
        """)
        XCTAssertFalse(partial.isEmpty)
        XCTAssertEqual(partial.asleepMin, 430)
        XCTAssertEqual(partial.stages?.deep, 55)
        XCTAssertNil(partial.stages?.hypnogram)
        XCTAssertNil(partial.hr?.nadir)
        XCTAssertEqual(partial.awakenings?.count, 1)
        XCTAssertNil(partial.awakenings?.first?.t)
        XCTAssertNil(partial.bedActions)
        XCTAssertNil(partial.notes)
    }

    func testHypnogramUnixSecondsNumbersAndMinutes() throws {
        // unix seconds, a numeric stage (2 = deep) merging with "deep"; the last point lasts 30 s
        let unix: [[JSONValue]] = [[.number(1_765_843_200), .string("deep")], [.number(1_765_845_000), .number(2)]]
        let s1 = DataCenterMath.segments(unix)
        XCTAssertEqual(s1.count, 1)
        XCTAssertEqual(s1[0].stage, .deep)
        XCTAssertEqual(s1[0].minutes, 30.5, accuracy: 0.01)

        // minutes after getting into bed; an unknown stage ends the stretch
        let base = Date(timeIntervalSince1970: 1_765_843_200)
        let mins: [[JSONValue]] = [[.number(0), .string("N2")], [.number(30), .string("SWS")],
                                   [.number(45), .string("?")], [.number(50), .string("REM")]]
        let s2 = DataCenterMath.segments(mins, start: base, end: base.addingTimeInterval(60 * 60))
        XCTAssertEqual(s2.map(\.stage), [.light, .deep, .rem])
        XCTAssertEqual(s2[0].start, base)
        XCTAssertEqual(s2[1].minutes, 15, accuracy: 0.01)
        XCTAssertEqual(s2[2].minutes, 10, accuracy: 0.01)

        // without a start, minutes cannot be placed
        XCTAssertTrue(DataCenterMath.segments(mins).isEmpty)
        // a stray 1970 time does not stretch the night
        let glitch: [[JSONValue]] = unix + [[.number(1_000_000_001), .string("rem")]]
        XCTAssertEqual(DataCenterMath.segments(glitch).map(\.stage), [.deep])
    }

    // MARK: /datacenter/today

    func testTodayLoose() throws {
        let r = try decode(TodayReport.self, """
        {"readiness": {"score": 78, "headline": "Ready for a normal day", "why": "HRV near usual"},
         "day_plan": {"call": "maintain", "first_action": "Daylight before 10"},
         "energy": null, "caffeine": {"now_mg": 40, "last_coffee_by": "14:00"},
         "last_meal": "19:30", "stress": 2, "air": {"co2_ppm": 900}}
        """)
        XCTAssertEqual(r.parts.map { $0.0 }, ["readiness", "day_plan", "caffeine", "last_meal", "stress", "air"])
        XCTAssertNil(r.energy)
        XCTAssertEqual(r.readiness?["score"]?.number, 78)
        XCTAssertEqual(r.readiness?.firstText(["headline", "summary"]), "Ready for a normal day")
        XCTAssertEqual(r.dayPlan?["first_action"]?.string, "Daylight before 10")
        XCTAssertEqual(r.dayPlan?["firstAction"]?.string, "Daylight before 10")
        XCTAssertEqual(r.lastMeal?.string, "19:30")
        XCTAssertEqual(r.stress?.number, 2)
        XCTAssertEqual(r.readiness?.summary, "Ready for a normal day")
        let rows = r.caffeine?.scalarRows() ?? []
        XCTAssertEqual(rows.count, 2)
        XCTAssertTrue(rows.contains { $0.label == "Now mg" && $0.value == "40" })

        let empty = try decode(TodayReport.self, "{}")
        XCTAssertTrue(empty.parts.isEmpty)
    }

    // MARK: /datacenter/trends

    func testTrends() throws {
        let r = try decode(TrendsReport.self, """
        {"metrics": [
          {"key": "sleep_h", "name": "Sleep", "unit": "h",
           "series": [{"date": "2026-12-14", "value": 7.1}, {"date": "2026-12-15", "value": 7.6}],
           "baseline": {"median": 7.2, "low": 6.6, "high": 7.8},
           "trend": {"slope_per_week": 0.1, "p": 0.01}},
          {"key": "deep_min"},
          "junk"]}
        """)
        let m = try XCTUnwrap(r.metrics)
        XCTAssertEqual(m.count, 2)
        XCTAssertEqual(m[0].title, "Sleep")
        XCTAssertEqual(m[1].title, "Deep min")
        XCTAssertEqual(DataCenterMath.points(m[0].series).count, 2)
        XCTAssertEqual(DataCenterMath.trendLine(m[0].trend, unit: "h"), "Rising 0.1 h a week")
        XCTAssertNil(DataCenterMath.trendLine(m[1].trend, unit: nil))
        XCTAssertEqual(DataCenterMath.status(value: 7.6, baseline: m[0].baseline), "normal")
        XCTAssertEqual(DataCenterMath.status(value: 8.1, baseline: m[0].baseline), "high")
        XCTAssertEqual(DataCenterMath.status(value: 7, baseline: m[1].baseline), "insufficient")

        XCTAssertNil(try decode(TrendsReport.self, "{}").metrics)
    }

    // MARK: /datacenter/drivers

    func testDrivers() throws {
        let r = try decode(DriversReport.self, """
        {"findings": [{"factor": "late_caffeine", "outcome": "deep_min", "effect": -12, "unit": "min",
                       "ci": [-20, -4], "n": 34, "sentence": "Coffee after 2 pm: 12 min less deep sleep",
                       "strength": "moderate"},
                      {"factor": "alcohol", "ci": [null, 3], "n": "9"}],
         "waiting": [{"factor": "nap", "outcome": "onset_latency_min", "n": 3, "needed": 8},
                     {"factor": "sauna"}]}
        """)
        let f = try XCTUnwrap(r.findings)
        XCTAssertEqual(f.count, 2)
        XCTAssertEqual(f[0].ciLow, -20)
        XCTAssertEqual(f[0].ciHigh, -4)
        XCTAssertEqual(f[0].n, 34)
        XCTAssertTrue(f[0].isAbout("deep_min"))
        XCTAssertTrue(f[0].isAbout("deepMin"))
        XCTAssertFalse(f[0].isAbout("hrv"))
        XCTAssertEqual(f[1].ci, [3])                                     // null dropped
        XCTAssertNil(f[1].ciLow)
        XCTAssertEqual(f[1].n, 9)
        let w = try XCTUnwrap(r.waiting)
        XCTAssertEqual(w[0].progress, 3.0 / 8.0, accuracy: 1e-9)
        XCTAssertEqual(w[1].progress, 0)

        let e = try XCTUnwrap(DataCenterMath.effect(f[0].effect, low: f[0].ciLow, high: f[0].ciHigh))
        XCTAssertEqual(e.zero, 0.5)
        XCTAssertLessThan(e.high, e.zero)                                // the range leaves out zero
        XCTAssertLessThan(e.low, e.dot)
        XCTAssertLessThan(e.dot, e.high)
        XCTAssertNil(DataCenterMath.effect(nil, low: 1, high: 2))

        let empty = try decode(DriversReport.self, "{}")
        XCTAssertNil(empty.findings)
        XCTAssertNil(empty.waiting)
    }

    // MARK: /datacenter/records

    func testRecords() throws {
        let r = try decode(RecordsReport.self, """
        {"baselines": [{"key": "hrv", "name": "HRV", "low": 40, "high": 56, "unit": "ms"}],
         "best": [{"date": "2026-11-30", "why": "8 h, 1 wake-up"}],
         "worst": [{"date": "2026-12-02", "why": {"text": "late dinner"}}, {"date": "2026-12-03"}],
         "streaks": [{"text": "5 nights in bed by 23:00"}, "3 days of daylight", 7]}
        """)
        XCTAssertEqual(r.baselines?.first?.unit, "ms")
        XCTAssertEqual(r.best?.first?.why, "8 h, 1 wake-up")
        XCTAssertEqual(r.worst?.first?.why, "late dinner")
        XCTAssertNil(r.worst?.last?.why)
        XCTAssertEqual(r.streaks?.map(\.summary), ["5 nights in bed by 23:00", "3 days of daylight", "7"])

        let empty = try decode(RecordsReport.self, "{}")
        XCTAssertNil(empty.baselines)
        XCTAssertNil(empty.streaks)
    }

    // MARK: pure helpers

    func testRangeLayout() throws {
        let inside = try XCTUnwrap(DataCenterMath.range(value: 50, low: 40, high: 60))
        XCTAssertEqual(inside.bandStart, 5.0 / 30.0, accuracy: 1e-9)
        XCTAssertEqual(inside.bandEnd, 25.0 / 30.0, accuracy: 1e-9)
        XCTAssertEqual(inside.dot ?? -1, 0.5, accuracy: 1e-9)
        let above = try XCTUnwrap(DataCenterMath.range(value: 70, low: 40, high: 60))
        XCTAssertGreaterThan(above.dot ?? 0, above.bandEnd)
        XCTAssertLessThanOrEqual(above.dot ?? 2, 1)
        let flat = try XCTUnwrap(DataCenterMath.range(value: nil, low: 5, high: 5))
        XCTAssertNil(flat.dot)
        XCTAssertGreaterThan(flat.bandStart, 0)
        XCTAssertNil(DataCenterMath.range(value: 1, low: nil, high: 5))
        XCTAssertNil(DataCenterMath.range(value: 1, low: 6, high: 5))
    }

    func testTones() {
        XCTAssertEqual(DataCenterMath.tone(status: "high", goodDirection: "higher"), .better)
        XCTAssertEqual(DataCenterMath.tone(status: "high", goodDirection: "lower"), .attention)
        XCTAssertEqual(DataCenterMath.tone(status: "low", goodDirection: "lower"), .better)
        XCTAssertEqual(DataCenterMath.tone(status: "low", goodDirection: "in_range"), .attention)
        XCTAssertEqual(DataCenterMath.tone(status: "normal", goodDirection: "higher"), .usual)
        XCTAssertEqual(DataCenterMath.tone(status: "insufficient", goodDirection: "higher"), .unknown)
        XCTAssertEqual(DataCenterMath.tone(status: nil, goodDirection: nil), .unknown)
        XCTAssertEqual(DataCenterMath.statusLine("low"), "Below your usual range")
        XCTAssertEqual(DataCenterMath.statusLine(nil), "Not enough data yet")
    }

    func testStagesKeysAndNumbers() {
        XCTAssertEqual(DataCenterMath.stage(.string("Deep")), .deep)
        XCTAssertEqual(DataCenterMath.stage(.string("core")), .light)
        XCTAssertEqual(DataCenterMath.stage(.string("wake")), .awake)
        XCTAssertEqual(DataCenterMath.stage(.number(3)), .rem)
        XCTAssertNil(DataCenterMath.stage(.string("?")))
        XCTAssertNil(DataCenterMath.stage(nil))

        XCTAssertEqual(DCKey.norm("trend_30d"), DCKey.norm("trend30D"))
        XCTAssertEqual(DCKey.human("day_plan"), "Day plan")
        XCTAssertEqual(DCKey.human("dayPlan"), "Day plan")
        XCTAssertEqual(DCKey.human("too_warm"), "Too warm")

        XCTAssertEqual(DCFormat.number(45), "45")
        XCTAssertEqual(DCFormat.number(14.5), "14.5")
        XCTAssertEqual(DCFormat.number(0.125, unit: nil).count, 4)
        XCTAssertEqual(DCFormat.number(81, unit: "°F"), "81°F")
        XCTAssertEqual(DCFormat.number(52, unit: "bpm"), "52 bpm")
        XCTAssertEqual(DCFormat.number(12, unit: "%"), "12%")
        XCTAssertEqual(DCFormat.optional(nil), "--")
        XCTAssertEqual(DCFormat.minutes(452), "7 h 32 min")
        XCTAssertEqual(DCFormat.minutes(38), "38 min")
        XCTAssertEqual(DCFormat.minutes(120), "2 h")
        XCTAssertEqual(DCFormat.percent(0.91), "91%")
        XCTAssertEqual(DCFormat.percent(91), "91%")
        XCTAssertEqual(DCFormat.percent(nil), "--")

        XCTAssertNotNil(DataCenterMath.day("2026-12-15"))
        XCTAssertNotNil(DataCenterMath.day("2026-12-15T23:00:00"))
        XCTAssertNil(DataCenterMath.day("soon"))
        XCTAssertNotNil(DataCenterMath.moment(.number(1_765_843_200_000)))   // milliseconds
        XCTAssertNil(DataCenterMath.moment(.number(30)))                     // minutes, no base
        XCTAssertNil(DataCenterMath.moment(.bool(true)))
    }

    func testLooseValues() throws {
        let v = try decode(JSONValue.self, """
        {"a": 1, "b": "two", "c": true, "d": null, "e": [1, 2], "f": {"g": 3}}
        """)
        XCTAssertEqual(v["a"]?.number, 1)
        XCTAssertEqual(v["b"]?.string, "two")
        XCTAssertEqual(v["c"], .bool(true))
        XCTAssertEqual(v["d"], .null)
        XCTAssertEqual(v["e"]?.array?.count, 2)
        XCTAssertEqual(v["f"]?["g"]?.number, 3)
        XCTAssertEqual(v.scalarRows().map(\.label), ["A", "B", "C"])
        XCTAssertEqual(JSONValue.array([.number(1), .string("x")]).summary, "1, x")
    }
}
