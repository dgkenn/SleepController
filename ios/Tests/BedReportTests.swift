import XCTest

final class BedReportTests: XCTestCase {
    private func report(_ json: String) throws -> BedReport {
        try JSON.decoder.decode(BedReport.self, from: Data(json.utf8))
    }

    private let full = """
    {"available": true, "night": "2026-12-23",
     "summary": {"asked": 3, "reached": 2, "missed": 1, "text": "Bed: 2 of 3 temperatures reached"},
     "asks": [
       {"at": "2026-12-24T01:10:00+00:00", "by": "auto", "target_f": 72.0, "reached_at": null,
        "reach_min": null, "held_min": null, "max_drift_f": null, "ended_by": "session_end",
        "status": "missed"},
       {"at": "2026-12-23T23:04:00+00:00", "by": "you", "target_f": 86.0,
        "reached_at": "2026-12-23T23:16:00+00:00", "reach_min": 12.0, "held_min": 60.0,
        "max_drift_f": 1.5, "ended_by": "time_up", "status": "ok"}],
     "alerts": [{"at": "2026-12-24T01:40:00+00:00", "text": "The bed did not take 72°F."}]}
    """

    func testDecodesTheContract() throws {
        let r = try report(full)
        XCTAssertEqual(r.night, "2026-12-23")
        XCTAssertEqual(r.summary?.asked, 3)
        XCTAssertEqual(r.shownAsks.map { (a: BedReportAsk) -> String in a.by ?? "" }, ["you", "auto"])
        XCTAssertEqual(r.shownAsks.first?.reachMin, 12)
        XCTAssertEqual(r.shownAsks.first?.endedBy, "time_up")
        XCTAssertEqual(r.shownAlerts, ["The bed did not take 72°F."])
        XCTAssertFalse(r.isEmpty)
    }

    func testAWrongFieldOrEntryCostsOnlyItself() throws {
        let r = try report("""
        {"available": "yes", "night": 4, "summary": [1], "asks": [7, {"target_f": "warm", "at": "2026-12-23T23:04:00+00:00"}],
         "alerts": "none", "new_field": 1}
        """)
        XCTAssertNil(r.available)
        XCTAssertNil(r.night)
        XCTAssertEqual(r.shownAsks.count, 1)
        XCTAssertNil(r.shownAsks.first?.targetF)
        XCTAssertTrue(r.shownAlerts.isEmpty)
    }

    func testTheOneLine() throws {
        XCTAssertEqual(BedReportText.line(try report(full)), "Bed: 2 of 3 temperatures reached")
        let counted = try report("""
        {"available": true, "summary": {"asked": 1, "reached": 1, "missed": 0, "text": ""},
         "asks": [{"target_f": 80}]}
        """)
        XCTAssertEqual(BedReportText.line(counted), "Bed: 1 of 1 temperature reached")
        let none = try report("{\"available\": false, \"asks\": [], \"alerts\": []}")
        XCTAssertTrue(none.isEmpty)
        XCTAssertEqual(BedReportText.line(none), "Nothing to report yet")
        XCTAssertEqual(BedReportText.flag(none), "")
        XCTAssertEqual(BedReportText.flag(try report(full)), "1 alert")
    }

    func testWhatEachAskSays() throws {
        let asks = try report(full).shownAsks
        let ok = asks[0], missed = asks[1]
        XCTAssertEqual(BedReportText.who(ok), "You")
        XCTAssertEqual(BedReportText.who(missed), "Auto")
        XCTAssertEqual(BedReportText.target(ok),
                       "86°F · dial \(Dial.format(Dial.dial(fahrenheit: 86)))")
        XCTAssertEqual(BedReportText.progress(ok), "reached in 12 min · held 1 h 0 min")
        XCTAssertEqual(BedReportText.ending(ok), "ended: its time was up · strayed up to 1.5°F")
        XCTAssertEqual(BedReportText.mark(ok), .ok)
        XCTAssertEqual(BedReportText.progress(missed), "never reached")
        XCTAssertEqual(BedReportText.mark(missed), .missed)
        XCTAssertEqual(BedReportText.mark(missed)?.label, "Missed")
        var running = BedReportAsk()
        running.status = "running"
        XCTAssertEqual(BedReportText.progress(running), "not there yet")
        running.status = "replaced"
        XCTAssertEqual(BedReportText.progress(running), "changed before the bed got there")
        running.status = "something new"
        XCTAssertNil(BedReportText.mark(running))
    }

    func testTheReportIsARowOnlyWhenTheBoxHasOne() throws {
        func rows(_ r: BedReport?) -> [MoreRow] {
            BedMore.rows(phase: .morning, sessionRunning: false, checkinDue: false, lastNightH: 7.2,
                         planLabel: nil, setupDone: 0, setupTotal: 0, setupHidden: false, bedReport: r)
        }
        XCTAssertFalse(rows(nil).contains { (m: MoreRow) -> Bool in m.id == "more.bedReport" })
        let with = rows(try report(full))
        XCTAssertEqual(with.map { (m: MoreRow) -> String in m.id }.prefix(2),
                       ["home.lastNight", "more.bedReport"])
        XCTAssertEqual(with[1].sub, "Bed: 2 of 3 temperatures reached")
        XCTAssertEqual(with[1].value, "1 alert")
    }

    func testSurfaceInStatus() throws {
        let s = try JSON.decoder.decode(BedStatus.self, from: Data("""
        {"state": "idle", "bed_surface": {"f": 84.6, "at": "2026-12-23T23:00:00+00:00", "age_min": 3}}
        """.utf8))
        let at = try XCTUnwrap(Hypnogram.date("2026-12-23T23:00:00+00:00"))
        // the age is counted from the reading's own time, not the reply's `age_min`
        XCTAssertEqual(SurfaceLine.text(s.bedSurface, now: at.addingTimeInterval(50 * 60)),
                       "surface 85°F, 50 min ago")
        XCTAssertNil(SurfaceLine.text(s.bedSurface, now: at.addingTimeInterval(181 * 60)))
        XCTAssertEqual(SurfaceLine.text(BedSurface(f: 80, ageMin: 40), now: at), "surface 80°F, 40 min ago")
        XCTAssertNil(SurfaceLine.text(nil, now: at))
        XCTAssertNil(SurfaceLine.text(BedSurface(f: nil, ageMin: 4), now: at))
        // an older box, a null and a wrong shape never cost the status
        for body in ["{\"state\": \"idle\"}", "{\"state\": \"idle\", \"bed_surface\": null}",
                     "{\"state\": \"idle\", \"bed_surface\": 85}"] {
            let old = try JSON.decoder.decode(BedStatus.self, from: Data(body.utf8))
            XCTAssertEqual(old.state, "idle")
            XCTAssertNil(SurfaceLine.text(old.bedSurface, now: at))
        }
    }

    func testIWasAwakeSaysWhereItIsAndCountsOnce() {
        XCTAssertEqual(AwakeMark.label(.idle), "I was awake")
        XCTAssertEqual(AwakeMark.label(.sent), "Noted ✓")
        XCTAssertEqual(AwakeMark.label(.failed("no answer")), "Not noted · tap again")
        XCTAssertTrue(AwakeMark.canTap(.idle))
        XCTAssertTrue(AwakeMark.canTap(.failed("no answer")))
        XCTAssertFalse(AwakeMark.canTap(.sending))
        XCTAssertFalse(AwakeMark.canTap(.sent))
    }
}
