import XCTest

/// GET /datacenter/summary decodes (full, sparse and garbage) and its helpers.
final class DataSummaryTests: XCTestCase {
    private func decode(_ json: String) throws -> DataSummary {
        try JSON.decoder.decode(DataSummary.self, from: Data(json.utf8))
    }

    func testFull() throws {
        let s = try decode("""
        {"generated": "2026-12-17T07:42", "night": "2026-12-16",
         "verdict": {"text": "7 h 12 min asleep.", "tone": "good"},
         "notable": [
           {"kind": "biomarker", "key": "resp_rate_night", "title": "Breathing rate",
            "text": "16.9 /min last night.", "tone": "attention", "open": "biomarker"},
           {"kind": "night", "key": "deep", "title": "Deep sleep", "text": "More.",
            "tone": "good", "open": "night"}],
         "in_range": {"count": 20, "of": 23},
         "waiting": [{"what": "12 biomarkers", "keys": ["vo2max", "six_minute_walk"],
                      "why": "They need 7 nights with the Watch; you have 3.",
                      "when": "In about 4 nights."}],
         "sources": {
           "health": {"last_received": "2026-12-17T02:42", "points_24h": 14012, "ok": true},
           "bed": {"last_sample": "2026-12-17T07:40", "ok": true},
           "watch": {"last_seen": "2026-12-17T07:10", "ok": false},
           "biomarkers": {"last_run": "2026-12-17T07:15", "state": "failed",
                          "error": "store: OperationalError", "with_data": 23, "of": 35},
           "drivers": {"state": "pending", "nights": 3, "needed": 14}},
         "sections": {
           "lastNight": {"state": "ready", "why": null, "when": null,
                         "updated": "2026-12-17T07:40", "from": "Watch + bed"},
           "drivers": {"state": "pending", "why": "Needs 14 nights.", "when": "In 11 nights."}}}
        """)
        XCTAssertEqual(s.generated, "2026-12-17T07:42")
        XCTAssertEqual(s.night, "2026-12-16")
        XCTAssertEqual(s.verdict?.text, "7 h 12 min asleep.")
        XCTAssertEqual(s.verdict?.toneKind, .good)
        XCTAssertEqual(s.notable?.count, 2)
        XCTAssertEqual(s.notable?[0].toneKind, .attention)
        XCTAssertEqual(s.notable?[0].open, "biomarker")
        XCTAssertEqual(s.notable?[0].id, "biomarker:resp_rate_night")
        XCTAssertEqual(s.inRange?.count, 20)
        XCTAssertEqual(s.inRange?.of, 23)
        XCTAssertEqual(s.waiting?[0].keys ?? [], ["vo2max", "six_minute_walk"])
        XCTAssertEqual(s.waiting?[0].when, "In about 4 nights.")
        XCTAssertEqual(s.sources?.health?.last, "2026-12-17T02:42")
        XCTAssertEqual(s.sources?.health?.points24h, 14012)
        XCTAssertEqual(s.sources?.bed?.last, "2026-12-17T07:40")
        XCTAssertEqual(s.sources?.watch?.ok, false)
        XCTAssertEqual(s.sources?.biomarkers?.stateKind, .failed)
        XCTAssertEqual(s.sources?.biomarkers?.error, "store: OperationalError")
        XCTAssertEqual(s.sources?.biomarkers?.withData, 23)
        XCTAssertEqual(s.sources?.drivers?.needed, 14)
        XCTAssertEqual(s.status(for: "lastNight")?.from, "Watch + bed")
        XCTAssertEqual(s.status(for: "lastNight")?.isPending, false)
        XCTAssertEqual(s.status(for: "drivers")?.isPending, true)
        XCTAssertEqual(s.status(for: "drivers")?.when, "In 11 nights.")
        XCTAssertEqual(s.status(for: "last_night")?.state, "ready")
        XCTAssertNil(s.status(for: "trends"))
        XCTAssertEqual(s.inRangeLine, "Everything else is in your usual range (20 of 23).")
    }

    func testEmptyObject() throws {
        let s = try decode("{}")
        XCTAssertNil(s.generated)
        XCTAssertNil(s.verdict)
        XCTAssertNil(s.notable)
        XCTAssertNil(s.sections)
        XCTAssertNil(s.inRangeLine)
        XCTAssertNil(s.status(for: "lastNight"))
    }

    func testNullPartsAndEmptyLists() throws {
        let s = try decode("""
        {"generated": "2026-12-17T07:42", "night": null, "verdict": null, "notable": [],
         "in_range": null, "waiting": [], "sources": null, "sections": {}}
        """)
        XCTAssertNil(s.night)
        XCTAssertNil(s.verdict)
        XCTAssertEqual(s.notable, [])
        XCTAssertNil(s.inRange)
        XCTAssertEqual(s.waiting, [])
        XCTAssertNil(s.sources)
        XCTAssertEqual(s.sections?.count, 0)
        XCTAssertNil(s.inRangeLine)
    }

    func testUnknownWordsDoNotBreakDecoding() throws {
        let s = try decode("""
        {"verdict": {"text": "x", "tone": "sparkly"},
         "notable": [{"kind": "mystery", "key": "k", "tone": "loud"}],
         "sources": {"biomarkers": {"state": "dreaming"}},
         "sections": {"lastNight": {"state": "napping"}}}
        """)
        XCTAssertEqual(s.verdict?.tone, "sparkly")
        XCTAssertEqual(s.verdict?.toneKind, .unknown)
        XCTAssertEqual(s.notable?[0].toneKind, .unknown)
        XCTAssertEqual(s.sources?.biomarkers?.stateKind, .unknown)
        let st = try XCTUnwrap(s.status(for: "lastNight"))
        XCTAssertEqual(st.stateKind, .unknown)
        XCTAssertFalse(st.isPending)
        XCTAssertFalse(st.isFailed)
    }

    func testGarbageTypesAreDroppedNotFatal() throws {
        let s = try decode("""
        {"generated": 5, "verdict": "oops", "notable": [1, {"title": "ok", "kind": "trend"}, null],
         "in_range": {"count": "20", "of": "x"}, "waiting": {"a": 1},
         "sources": {"health": [], "bed": {"ok": "yes", "last_sample": 7}},
         "sections": {"a": 5, "lastNight": {"state": "failed", "why": "The job stopped."}}}
        """)
        XCTAssertEqual(s.generated, "5")
        XCTAssertNil(s.verdict)
        XCTAssertEqual(s.notable?.count, 1)
        XCTAssertEqual(s.notable?[0].title, "ok")
        XCTAssertEqual(s.inRange?.count, 20)
        XCTAssertNil(s.inRange?.of)
        XCTAssertNil(s.inRangeLine)
        XCTAssertNil(s.waiting)
        XCTAssertNil(s.sources?.health)
        XCTAssertEqual(s.sources?.bed?.ok, true)
        XCTAssertEqual(s.status(for: "lastNight")?.isFailed, true)
        XCTAssertEqual(s.status(for: "lastNight")?.why, "The job stopped.")
        XCTAssertNil(s.status(for: "a"))
    }

    func testTopLevelNotAnObjectThrowsOnlyThere() {
        XCTAssertThrowsError(try decode("[1,2]"))
    }

    func testInRangeLineEdgeCases() {
        XCTAssertNil(DataSummary(inRange: SummaryInRange(count: 0, of: 0)).inRangeLine)
        XCTAssertNil(DataSummary(inRange: SummaryInRange(count: 3, of: nil)).inRangeLine)
        XCTAssertEqual(DataSummary(inRange: SummaryInRange(count: 0, of: 5)).inRangeLine,
                       "Everything else is in your usual range (0 of 5).")
    }

    func testWaitingGroupLookup() {
        let s = DataSummary(waiting: [SummaryWaiting(what: "2", keys: ["a", "b"], why: "Need nights.")])
        XCTAssertEqual(s.waitingGroup(forKey: "b")?.why, "Need nights.")
        XCTAssertNil(s.waitingGroup(forKey: "c"))
    }

    func testSectionFreshnessLine() {
        var cal = Calendar(identifier: .gregorian)
        cal.timeZone = TimeZone(identifier: "UTC")!
        let now = cal.date(from: DateComponents(year: 2026, month: 12, day: 17, hour: 9))!
        let st = SectionStatus(state: "ready", updated: "2026-12-17T07:40", from: "Watch + bed")
        XCTAssertEqual(st.freshnessLine(now: now, calendar: cal), "Updated 07:40 · Watch + bed")
    }
}
