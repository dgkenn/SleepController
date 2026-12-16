import XCTest

/// The aligned night timeline (Shared/NightTimeline.swift): the box's reply decodes, every
/// series lands on one axis, a long night is thinned to what a chart needs, and scrubbing reads
/// every value at a minute.
final class NightTimelineTests: XCTestCase {
    private let start = 1_797_289_200.0          // a whole minute

    private func decode(_ json: String) throws -> NightTimelineReply {
        try JSON.decoder.decode(NightTimelineReply.self, from: Data(json.utf8))
    }

    private func reply(n: Int = 6) throws -> NightTimelineReply {
        try decode("""
        {"date": "2026-12-14", "source": "timeline", "start_unix": \(Int(start)), "end_unix": \(Int(start) + 60 * n),
         "epoch_s": 60, "n": \(n),
         "series": {"stage": ["awake", "light", "light", null, "deep", "rem"],
                    "hr": [62.0, 60.5, null, null, 55.0, 54.0],
                    "bed_f": [80.0, 80.1, 80.2, 80.3, 80.4, 80.5],
                    "target_f": [79.0, 79.0, 79.0, 81.0, 81.0, 81.0],
                    "room_f": [68.0, null, null, null, null, 68.5],
                    "movement": [0.4, 0.0, 0.1, 0.9, 0.0, "0.2"]},
         "sources": {"hr": "ours", "stage": "consensus", "target_f": "commanded"},
         "band_f": [77.0, 84.0],
         "markers": [
          {"t_unix": \(Int(start) + 180), "t": "2026-12-15T02:03", "kind": "awakening", "type": "cold",
           "min": 2.0, "label": "Awake 2 min (cold)", "detail": "bed 76°F, below your range", "before_bed_min": null},
          {"t_unix": \(Int(start) + 240), "kind": "bed", "type": "warm", "count": 1, "label": "Warmer 1.0°F",
           "detail": "cold wake", "magnitude_f": 1.0},
          {"t_unix": \(Int(start) - 7200), "kind": "event", "type": "meal", "label": "Late meal",
           "detail": "2.0 h before bed", "before_bed_min": 120},
          {"kind": "event", "type": "caffeine", "label": "no time: dropped"},
          "not a marker"]}
        """)
    }

    func testReplyDecodes() throws {
        let r = try reply()
        XCTAssertEqual(r.date, "2026-12-14")
        XCTAssertEqual(r.startUnix, start)
        XCTAssertEqual(r.n, 6)
        XCTAssertEqual(r.stages, ["awake", "light", "light", nil, "deep", "rem"])
        XCTAssertEqual(r.series["hr"], [62.0, 60.5, nil, nil, 55.0, 54.0])
        XCTAssertEqual(r.series["movement"]?.last ?? nil, 0.2)      // a number sent as text
        XCTAssertNil(r.series["stage"])
        XCTAssertEqual(r.sources["target_f"], "commanded")
        XCTAssertEqual(r.bandF, [77.0, 84.0])
        XCTAssertEqual(r.markers.count, 4)                          // the non-object entry is dropped
        XCTAssertEqual(r.markers[0].minutes, 2)
    }

    func testEmptyAndOddRepliesDecode() throws {
        let none = try decode(#"{"date": "2026-12-14", "source": "rollup", "start_unix": null, "n": 0, "series": {}, "markers": []}"#)
        XCTAssertNil(NightTimelineMath.prepare(none))
        let odd = try decode(#"{"series": "nope", "markers": {"a": 1}, "sources": [1], "band_f": "x"}"#)
        XCTAssertTrue(odd.series.isEmpty)
        XCTAssertTrue(odd.markers.isEmpty)
        XCTAssertNil(NightTimelineMath.prepare(odd))
        _ = try decode("{}")
    }

    func testEverySeriesSharesOneAxis() throws {
        let t = try XCTUnwrap(NightTimelineMath.prepare(try reply()))
        XCTAssertEqual(t.start, Date(timeIntervalSince1970: start))
        XCTAssertEqual(t.end, Date(timeIntervalSince1970: start + 360))
        XCTAssertEqual(t.count, 6)
        // stages: awake 1 min, light 2 min, (a minute nothing staged), deep, rem
        XCTAssertEqual(t.segments.map(\.stage), [.awake, .light, .deep, .rem])
        XCTAssertEqual(t.segments[1].minutes, 2)
        XCTAssertEqual(t.segments[2].start, Date(timeIntervalSince1970: start + 240))
        // each point sits on its own minute of the shared grid
        XCTAssertEqual(t.hr.map(\.value), [62.0, 60.5, 55.0, 54.0])
        XCTAssertEqual(t.hr[2].t, Date(timeIntervalSince1970: start + 240))
        XCTAssertEqual(t.bed.count, 6)
        XCTAssertEqual(t.target.last?.value, 81)
        XCTAssertEqual(t.room.count, 2)
        XCTAssertTrue(t.hrv.isEmpty)
        XCTAssertEqual(t.bandLow, 77)
        XCTAssertEqual(t.bandHigh, 84)
        XCTAssertEqual(t.stats["hr"]?.low, 54)
        XCTAssertEqual(t.stats["hr"]?.high, 62)
        XCTAssertEqual(t.stats["hr"]?.count, 4)
        XCTAssertTrue(t.hasData)
        for p in t.hr + t.bed + t.target + t.room + t.movement {
            XCTAssertGreaterThanOrEqual(p.t, t.start)
            XCTAssertLessThan(p.t, t.end)
        }
    }

    func testMarkersAreOrderedAndPlacedOnTheAxis() throws {
        let t = try XCTUnwrap(NightTimelineMath.prepare(try reply()))
        XCTAssertEqual(t.markers.map(\.label), ["Late meal", "Awake 2 min (cold)", "Warmer 1.0°F"])
        XCTAssertEqual(t.markers.map(\.id), [0, 1, 2])
        let meal = t.markers[0]
        XCTAssertEqual(meal.kind, .event)
        XCTAssertEqual(meal.t, t.start)                              // before bed: pinned to the start
        XCTAssertEqual(meal.at, Date(timeIntervalSince1970: start - 7200))
        XCTAssertEqual(meal.beforeBedMin, 120)
        XCTAssertEqual(meal.whenNote, "2 h before bed")
        XCTAssertEqual(meal.symbol, "fork.knife")
        XCTAssertEqual(t.markers[1].kind, .awakening)
        XCTAssertNil(t.markers[1].whenNote)
        XCTAssertEqual(t.markers[2].symbol, "arrow.up.circle.fill")
        XCTAssertEqual(t.awakeFractions, [0.5])
        XCTAssertFalse(t.ticks.isEmpty && t.end.timeIntervalSince(t.start) >= 3600)
    }

    func testDownsamplingKeepsAtMostTheCap() {
        let d0 = Date(timeIntervalSince1970: start)
        // a 20-hour night at one a minute
        let long: [Double?] = (0..<1200).map { (i: Int) -> Double? in Double(i) }
        let pts = NightTimelineMath.downsample(long, start: d0, epochS: 60, maxPoints: 600)
        XCTAssertEqual(pts.count, 600)
        XCTAssertEqual(pts[0].value, 0.5)                            // the mean of minutes 0 and 1
        XCTAssertEqual(pts[0].t, d0.addingTimeInterval(30))          // at their middle
        XCTAssertEqual(pts.map(\.t), pts.map(\.t).sorted())
        XCTAssertEqual(Set(pts.map(\.run)), [0])
        // a night that already fits is left alone
        let short: [Double?] = [1, 2, 3]
        XCTAssertEqual(NightTimelineMath.downsample(short, start: d0, epochS: 60).map(\.value), [1, 2, 3])
        // an awkward length still fits under the cap
        let odd: [Double?] = (0..<1201).map { (i: Int) -> Double? in Double(i) }
        XCTAssertLessThanOrEqual(NightTimelineMath.downsample(odd, start: d0, epochS: 60, maxPoints: 600).count, 600)
        // movement keeps its peaks
        let bursts: [Double?] = [0, 0.9, 0, 0, 0.1, 0]
        let peak = NightTimelineMath.downsample(bursts, start: d0, epochS: 60, maxPoints: 2, reduce: .peak)
        XCTAssertEqual(peak.map(\.value), [0.9, 0.1])
        XCTAssertTrue(NightTimelineMath.downsample([], start: d0, epochS: 60).isEmpty)
        XCTAssertTrue(NightTimelineMath.downsample([nil, .nan], start: d0, epochS: 60).isEmpty)
    }

    func testAGapStartsANewRun() {
        let d0 = Date(timeIntervalSince1970: start)
        var v: [Double?] = [Double?](repeating: nil, count: 120)
        v[0] = 60
        v[5] = 59          // the Pod's own points come every 5 minutes: one run
        v[10] = 58
        v[100] = 55        // 90 minutes of nothing: the line stops and starts again
        v[105] = 54
        let pts = NightTimelineMath.downsample(v, start: d0, epochS: 60)
        XCTAssertEqual(pts.map(\.run), [0, 0, 0, 1, 1])
    }

    func testScrubbingReadsEveryValueAtThatMinute() throws {
        let t = try XCTUnwrap(NightTimelineMath.prepare(try reply()))
        XCTAssertEqual(NightTimelineMath.index(at: t.start.addingTimeInterval(125), in: t), 2)
        XCTAssertEqual(NightTimelineMath.index(at: t.start.addingTimeInterval(-500), in: t), 0)
        XCTAssertEqual(NightTimelineMath.index(at: t.end.addingTimeInterval(500), in: t), 5)
        XCTAssertEqual(NightTimelineMath.index(atFraction: 0.5, in: t), 3)
        XCTAssertEqual(NightTimelineMath.index(atFraction: 1.0, in: t), 5)
        XCTAssertEqual(NightTimelineMath.index(atFraction: -0.2, in: t), 0)
        XCTAssertEqual(NightTimelineMath.fraction(of: t.start.addingTimeInterval(180), in: t), 0.5, accuracy: 1e-9)
        XCTAssertEqual(NightTimelineMath.date(at: 4, in: t), t.start.addingTimeInterval(240))

        let r = NightTimelineMath.readout(at: 4, in: t)
        XCTAssertEqual(r.stage, .deep)
        XCTAssertEqual(r.hr, 55)
        XCTAssertEqual(r.bedF, 80.4)
        XCTAssertEqual(r.targetF, 81)
        XCTAssertEqual(r.roomF, 68.5)                                // the nearest reading, a minute on
        XCTAssertEqual(r.movement, 0)
        XCTAssertNil(r.hrv)
        XCTAssertEqual(r.lines.map(\.label), ["Stage", "Heart rate", "Bed", "Bed set to", "Room", "Movement"])
        XCTAssertEqual(r.lines.map(\.value), ["Deep", "55 bpm", "80.4°F", "81°F", "68.5°F", "0"])
        // the awakening (3 min in, 2 min long) and the bed's answer are both "here"
        XCTAssertEqual(r.markers.map(\.label), ["Awake 2 min (cold)", "Warmer 1.0°F"])
        XCTAssertEqual(NightTimelineMath.spoken(r),
                       "Stage Deep, Heart rate 55 bpm, Bed 80.4°F, Bed set to 81°F, Room 68.5°F, Movement 0, Awake 2 min (cold), Warmer 1.0°F")

        // a minute nothing staged: the line stays, with "--"
        let gap = NightTimelineMath.readout(at: 3, in: t)
        XCTAssertNil(gap.stage)
        XCTAssertEqual(gap.lines.first?.value, "--")
        XCTAssertEqual(gap.hr, 55)                                   // the nearest reading, a minute on
        // out of range is clamped
        XCTAssertEqual(NightTimelineMath.readout(at: 99, in: t).index, 5)
        XCTAssertEqual(NightTimelineMath.readout(at: -4, in: t).index, 0)
    }

    func testNearestReadingHasAReach() {
        let v: [Double?] = [1, nil, nil, nil, nil, nil, 7]
        XCTAssertEqual(NightTimelineMath.value(v, at: 0), 1)
        XCTAssertEqual(NightTimelineMath.value(v, at: 2), 1)
        XCTAssertEqual(NightTimelineMath.value(v, at: 4), 7)
        XCTAssertNil(NightTimelineMath.value(v, at: 3, reach: 2))
        XCTAssertNil(NightTimelineMath.value(v, at: 1, reach: 0))
        XCTAssertNil(NightTimelineMath.value(v, at: 40))
        XCTAssertNil(NightTimelineMath.value(nil, at: 0))
    }

    func testWordsForVoiceOver() throws {
        let t = try XCTUnwrap(NightTimelineMath.prepare(try reply()))
        XCTAssertEqual(NightTimelineMath.laneSummary(t.stats["hr"], unit: "bpm"), "54 to 62 bpm, average 57.9")
        XCTAssertEqual(NightTimelineMath.laneRange(t.stats["hr"], unit: "bpm"), "54–62 bpm")
        XCTAssertEqual(NightTimelineMath.laneRange(t.stats["target_f"], unit: "°F"), "79–81°F")
        XCTAssertEqual(NightTimelineMath.laneSummary(nil, unit: "bpm"), "no data")
        XCTAssertEqual(NightTimelineMath.stageSummary(t.segments), "Deep 1 min, REM 1 min, Light 2 min, Awake 1 min")
        XCTAssertEqual(NightTimelineMath.stageSummary([]), "no stages")
        // worked out once with the night, not while scrubbing
        XCTAssertEqual(t.words["hr.range"], "54–62 bpm")
        XCTAssertEqual(t.words["bed.range"], "80–81°F · dashed: set to · shaded: your band")
        XCTAssertEqual(t.words["bed.spoken"],
                       "surface 80 to 80.5°F, average 80.3, set to 79 to 81°F, average 80, your comfort band 77 to 84°F")
        XCTAssertEqual(t.words["movement.spoken"], "peak 0.9, average 0.27")
        XCTAssertEqual(t.words["stages.spoken"], "Deep 1 min, REM 1 min, Light 2 min, Awake 1 min")
        XCTAssertEqual(t.words["room.spoken"], "68 to 68.5°F, average 68.3")
    }

    func testHourTicks() {
        var cal = Calendar(identifier: .gregorian)
        cal.timeZone = TimeZone(identifier: "UTC")!
        let a = Date(timeIntervalSince1970: 1_797_289_200 + 600)     // ten past an hour
        let b = a.addingTimeInterval(8 * 3600)
        let ticks = NightTimelineMath.ticks(start: a, end: b, maxTicks: 5, calendar: cal)
        XCTAssertEqual(ticks.count, 4)                               // every 2 hours
        XCTAssertEqual(ticks[0].date.timeIntervalSince1970.truncatingRemainder(dividingBy: 3600), 0)
        XCTAssertEqual(ticks[1].date.timeIntervalSince(ticks[0].date), 7200)
        for t in ticks {
            XCTAssertGreaterThanOrEqual(t.fraction, 0)
            XCTAssertLessThanOrEqual(t.fraction, 1)
        }
        XCTAssertTrue(NightTimelineMath.ticks(start: b, end: a).isEmpty)
        // a nap still gets its hour
        XCTAssertEqual(NightTimelineMath.ticks(start: a, end: a.addingTimeInterval(3600), calendar: cal).count, 1)
    }

    func testAnOlderBoxsSamplesBecomeTheSameTimeline() throws {
        let json = """
        [{"ts": "2026-12-14T23:00:10", "stage": "awake", "heart_rate": 62, "bed_temp_f": 80, "room_temp_f": 68},
         {"ts": "2026-12-14T23:00:40", "stage": "light", "heart_rate": 60, "bed_temp_f": 80.2},
         {"ts": "2026-12-14T23:01:10", "stage": "light", "heart_rate": 58, "hrv": 45},
         {"ts": "2026-12-14T23:03:10", "stage": "deep", "heart_rate": 0},
         {"ts": "1970-01-01T00:00:00", "stage": "deep", "heart_rate": 50},
         {"ts": null, "stage": "rem"}]
        """
        let samples = try JSON.decoder.decode([NightSample].self, from: Data(json.utf8))
        let r = NightTimelineMath.reply(fromSamples: samples, date: "2026-12-14")
        XCTAssertEqual(r.n, 4)                                       // the 1970 stamp is not the night
        XCTAssertEqual(r.stages, ["awake", "light", nil, "deep"])    // awake wins its minute
        XCTAssertEqual(r.series["hr"], [61, 58, nil, nil])           // the minute's mean; 0 is no reading
        XCTAssertEqual(r.series["hrv"], [nil, 45, nil, nil])
        XCTAssertNil(r.series["movement"])
        let t = try XCTUnwrap(NightTimelineMath.prepare(r))
        XCTAssertEqual(t.segments.map(\.stage), [.awake, .light, .deep])
        XCTAssertEqual(t.count, 4)
        // nothing at all
        let none = NightTimelineMath.reply(fromSamples: [], date: nil)
        XCTAssertNil(NightTimelineMath.prepare(none))
    }
}
