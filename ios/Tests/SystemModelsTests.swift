import XCTest

/// The System screen's read (Shared/SystemModels.swift): GET /datacenter/system decodes whole,
/// in part and with the wrong types, and each part becomes rows of plain words.
final class SystemModelsTests: XCTestCase {
    private func decode(_ json: String) throws -> SystemReport {
        try JSON.decoder.decode(SystemReport.self, from: Data(json.utf8))
    }

    private let full = """
    {"generated": "2026-12-16T09:00:00",
     "health": {"verdict": "DEGRADED", "headline": "Remote access is down", "primary_remedy": "log back in to Tailscale",
                "counts": {"fail": 1, "warn": 1, "ok": 2, "info": 1},
                "checks": [
                  {"id": "daemon", "title": "Control daemon", "status": "fail", "detail": "heartbeat stale", "remedy": "restart it"},
                  {"id": "remote_access", "title": "Remote access", "status": "warn", "detail": "funnel off", "remedy": null},
                  {"id": "api", "title": "API", "status": "ok", "detail": "answering", "remedy": null},
                  {"id": "db", "title": "Database", "status": "OK", "detail": "fine", "remedy": null},
                  {"id": "version", "status": "info", "detail": "commit abc", "remedy": null},
                  7],
                "version": {"sha": "98f01aa", "branch": "main"}, "generated_at": "2026-12-16T09:00:00+00:00"},
     "daemon": {"alive": true, "stale": false, "live": true, "updated": "2026-12-16T08:59:30+00:00",
                "state": "MAINTENANCE", "mode": "auto", "in_session": true},
     "device": {"online": true, "has_water": false, "priming": false, "needs_priming": true,
                "sensor_connected": true, "firmware_version": "9.9.9", "simulated": null,
                "power_on": true, "away": false, "error": null, "bed_now_f": 80.24, "heading_f": 79.0,
                "room_f": 68.0, "reported": true,
                "hold": {"live": true, "status": "holding", "reference_f": 85.2, "measured_f": 84.9,
                         "error_f": -0.3, "correcting": true}},
     "wearable": {"verdict": "streaming_full", "headline": "Armband streaming", "remedy": null,
                  "battery_pct": 15.0, "watch_live": false},
     "learning": {"autopilot": {"enabled": true, "nights": 12, "best": {"early": -0.5},
                                "tonight": {"early": -0.5, "middle": 0.0, "late": 1.0},
                                "why": "trying a warmer late night", "explore_phase": "late"},
                  "comfort_band": {"cool_edge_f": 76.0, "neutral_f": 80.0, "warm_edge_f": 84.0,
                                   "source": "revealed", "user_chosen": true, "recorded": true},
                  "staging_trust": {"trusted": false, "reason": "no night compared yet", "nights": 0, "passing": 0},
                  "personal_stager": {"enabled": false, "nights": 0, "trained_at": null,
                                      "reason": "not trained yet", "logged_nights": 3, "min_nights": 8},
                  "model": {"confidence": 0.74, "clean_nights": 18, "min_nights": 14},
                  "biomarkers": {"total": 37, "with_value": 12, "with_range": 9, "outside_range": 2,
                                 "backfill_complete": false, "last_run": null},
                  "thermal_strategy": {"nights_recorded": 4, "wrist_validated": false,
                                       "tonight": {"status": "on", "terms": {"wrist": 0.4}, "extra_f": 0.4},
                                       "surface_loop": {"nights_active": 2, "mean_abs_div_f": 0.6, "actuates": false},
                                       "steady_hold": {"nights": 3, "held_min": 600, "pct_within_05": 91.2,
                                                       "pct_within_1": 99.0, "corrections": 14}}},
     "alerts": [{"id": 1, "ts": "2026-12-16T03:25:06+00:00", "type": "short_sleep", "severity": "info", "message": "Short sleep: 330 min."},
                {"id": 2, "type": "short_sleep", "severity": "critical", "message": "Again."},
                {"id": 3, "type": "no_message"}],
     "nights": {"last_30_days": 21, "with_stages": 21}}
    """

    func testFullReplyDecodes() throws {
        let r = try decode(full)
        let h = try XCTUnwrap(r.health)
        XCTAssertEqual(h.verdict, "DEGRADED")
        XCTAssertEqual(h.primaryRemedy, "log back in to Tailscale")
        XCTAssertEqual(h.checks.count, 5)                            // the stray 7 is dropped
        XCTAssertEqual(h.checks[3].status, "ok")                     // whatever its case
        XCTAssertEqual(h.checks[4].name, "Version")                  // no title: its id, in words
        XCTAssertEqual(h.versionSha, "98f01aa")
        XCTAssertEqual(h.versionBranch, "main")
        XCTAssertEqual(r.alerts.count, 3)
        XCTAssertEqual(r.nights?["last_30_days"]?.number, 21)
    }

    func testPartsThatFailedAreJustMissing() throws {
        let r = try decode(#"{"health": null, "daemon": null, "device": "x", "learning": 3, "alerts": null}"#)
        XCTAssertNil(r.health)
        XCTAssertTrue(r.alerts.isEmpty)
        XCTAssertTrue(SystemMath.deviceRows(r.device).isEmpty)
        XCTAssertTrue(SystemMath.learningRows(r.learning).isEmpty)
        XCTAssertTrue(SystemMath.controlRows(daemon: r.daemon, wearable: r.wearable).isEmpty)
        XCTAssertTrue(SystemMath.alertRows(r.alerts).isEmpty)
        _ = try decode("{}")
        let odd = try decode(#"{"health": {"verdict": 3, "checks": "none", "version": "v1"}}"#)
        XCTAssertEqual(odd.health?.checks.count, 0)
        XCTAssertNil(odd.health?.versionSha)
    }

    func testHealthWords() throws {
        let h = try XCTUnwrap(try decode(full).health)
        XCTAssertEqual(SystemMath.verdictTitle(h.verdict), "Needs attention")
        XCTAssertEqual(SystemMath.verdictTone(h.verdict), .attention)
        XCTAssertEqual(SystemMath.verdictTone("HEALTHY"), .better)
        XCTAssertEqual(SystemMath.verdictTone(nil), .unknown)
        XCTAssertEqual(SystemMath.verdictTitle("healthy"), "Healthy")
        XCTAssertEqual(SystemMath.verdictSymbol("DOWN"), "xmark.octagon.fill")
        XCTAssertEqual(SystemMath.needingAttention(h.checks).map(\.id), ["daemon", "remote_access"])
        XCTAssertEqual(SystemMath.countsLine(h.checks), "2 need attention, 3 fine")
        XCTAssertEqual(SystemMath.countsLine(Array(h.checks.suffix(3))), "All 3 checks fine")
        XCTAssertEqual(SystemMath.countsLine(Array(h.checks.suffix(4))), "1 needs attention, 3 fine")
        XCTAssertEqual(SystemMath.countsLine([]), "No checks reported")
        XCTAssertEqual(SystemMath.checkWord("warn"), "Warning")
        XCTAssertEqual(SystemMath.checkTone("fail"), .attention)
        XCTAssertEqual(SystemMath.checkTone("info"), .unknown)
        XCTAssertEqual(SystemMath.checkSymbol("ok"), "checkmark.circle.fill")
    }

    func testThePodsRows() throws {
        let rows = SystemMath.deviceRows(try decode(full).device)
        let by: [String: SystemRow] = Dictionary(uniqueKeysWithValues: rows.map { (r: SystemRow) -> (String, SystemRow) in (r.label, r) })
        XCTAssertEqual(rows.count, by.count)                         // labels are ids
        XCTAssertEqual(by["Connection"]?.value, "Online")
        XCTAssertEqual(by["Connection"]?.tone, .usual)
        XCTAssertEqual(by["Water"]?.value, "Low")
        XCTAssertEqual(by["Water"]?.tone, .attention)
        XCTAssertEqual(by["Priming"]?.value, "Needed")
        XCTAssertEqual(by["Cover sensors"]?.value, "Connected")
        XCTAssertEqual(by["Firmware"]?.value, "9.9.9")
        XCTAssertEqual(by["Power"]?.value, "On")
        XCTAssertNil(by["Away mode"])
        XCTAssertEqual(by["Bed now"]?.value, "80.2°F")
        XCTAssertEqual(by["Heading to"]?.value, "79°F")
        XCTAssertEqual(by["Holding your level"]?.value, "85.2°F")
        XCTAssertEqual(by["Holding your level"]?.detail, "Surface now 84.9°F, correcting a drift")
        XCTAssertNil(by["Pod error"])
        XCTAssertNil(by["Pod"])
        XCTAssertEqual(by["Water"]?.spoken, "Low, needs attention. Refill the Pod's water tank.")
        // a controller that has not read the Pod yet
        let quiet = SystemMath.deviceRows(try decode(#"{"device": {"reported": false, "power_on": true, "bed_now_f": 70.2}}"#).device)
        XCTAssertEqual(quiet.map(\.label), ["Pod", "Power", "Bed now"])
        XCTAssertEqual(quiet[0].tone, .unknown)
        let sim = SystemMath.deviceRows(try decode(#"{"device": {"simulated": true, "online": false, "error": "timeout"}}"#).device)
        XCTAssertEqual(sim.map(\.value), ["Simulated", "Offline", "Reported"])
        XCTAssertEqual(sim[2].detail, "timeout")
    }

    func testControllerAndWearableRows() throws {
        let r = try decode(full)
        let now = try XCTUnwrap(Hypnogram.date("2026-12-16T09:00:00+00:00"))
        let rows = SystemMath.controlRows(daemon: r.daemon, wearable: r.wearable, now: now)
        XCTAssertEqual(rows.map(\.label), ["Controller", "Doing", "Mode", "Last check-in", "Heart sensor",
                                           "Watch stream", "Sensor battery"])
        XCTAssertEqual(rows.map(\.value), ["Running", "Asleep", "Auto", "30 s ago", "Streaming", "Not streaming", "15%"])
        XCTAssertEqual(rows[4].detail, "Armband streaming")
        XCTAssertEqual(rows[6].tone, .attention)                     // under 20 %
        let down = SystemMath.controlRows(daemon: try decode(#"{"daemon": {"alive": false}}"#).daemon, wearable: nil)
        XCTAssertEqual(down.first?.value, "Stopped")
        XCTAssertEqual(down.first?.tone, .attention)
        let stale = SystemMath.controlRows(daemon: try decode(#"{"daemon": {"alive": true, "stale": true, "live": false}}"#).daemon, wearable: nil)
        XCTAssertEqual(stale.map(\.value), ["Not answering", "Simulated"])
        XCTAssertEqual(SystemMath.stateWord("IDLE"), "Ready")
        XCTAssertEqual(SystemMath.stateWord("wake_window"), "Wake window")
    }

    func testWhatItHasLearned() throws {
        let rows = SystemMath.learningRows(try decode(full).learning)
        XCTAssertEqual(rows.map(\.label), ["Autopilot", "Comfort band", "Sleep staging", "Personal stager",
                                           "Night model", "Thermal strategy", "Biomarkers"])
        XCTAssertEqual(rows[0].value, "On")
        XCTAssertEqual(rows[0].detail, "12 nights learned from. Tonight: early -0.5°F, middle 0°F, late +1°F. trying a warmer late night")
        XCTAssertEqual(rows[1].value, "76–84°F")
        XCTAssertEqual(rows[1].detail, "Neutral 80°F, set by your own changes")
        XCTAssertEqual(rows[2].value, "Not trusted yet")
        XCTAssertEqual(rows[2].detail, "No night compared yet")
        XCTAssertEqual(rows[2].tone, .unknown)
        XCTAssertEqual(rows[3].value, "Learning")
        XCTAssertEqual(rows[3].detail, "3 of 8 nights logged. not trained yet")
        XCTAssertEqual(rows[4].value, "74% confident")
        XCTAssertEqual(rows[4].detail, "18 clean nights (it needs 14)")
        XCTAssertEqual(rows[5].value, "4 nights")
        XCTAssertEqual(rows[5].detail, "Tonight +0.4°F on top of the usual plan, wrist temperature not validated yet (warm side only, half strength), your chosen level held within 0.5°F 91% of the time, bed-surface loop watching only")
        XCTAssertEqual(rows[6].value, "12 of 37 measured")
        XCTAssertEqual(rows[6].detail, "9 have your own range, 2 outside it, history still being worked through")
        // a band not learned yet says so
        let none = SystemMath.learningRows(try decode(#"{"learning": {"comfort_band": null, "autopilot": {"enabled": false}}}"#).learning)
        XCTAssertEqual(none.map(\.value), ["Off", "Not learned yet"])
    }

    func testTheWholeScreen() throws {
        let now = try XCTUnwrap(Hypnogram.date("2026-12-16T09:00:00+00:00"))
        let s = SystemMath.screen(try decode(full), now: now)
        XCTAssertEqual(s.verdict, "DEGRADED")
        XCTAssertEqual(s.countsLine, "2 need attention, 3 fine")
        XCTAssertEqual(s.attention.count, 2)
        XCTAssertEqual(s.checks.count, 5)
        XCTAssertEqual(s.version, "98f01aa on main")
        XCTAssertEqual(s.nightsLine, "21 nights in the last 30 days")
        XCTAssertFalse(s.device.isEmpty)
        XCTAssertFalse(s.control.isEmpty)
        XCTAssertEqual(s.learning.count, 7)
        XCTAssertEqual(s.alerts.count, 2)
        // nothing at all still makes a screen
        let empty = SystemMath.screen(try decode("{}"), now: now)
        XCTAssertNil(empty.verdict)
        XCTAssertEqual(empty.countsLine, "No checks reported")
        XCTAssertNil(empty.version)
    }

    func testAlertsAndAges() throws {
        let rows = SystemMath.alertRows(try decode(full).alerts)
        XCTAssertEqual(rows.map(\.label), ["Short sleep", "Short sleep 2"])
        XCTAssertEqual(rows.map(\.value), ["Note", "Critical"])
        XCTAssertEqual(rows[1].tone, .attention)
        XCTAssertEqual(rows[0].detail, "Short sleep: 330 min.")
        let now = try XCTUnwrap(Hypnogram.date("2026-12-16T09:00:00+00:00"))
        XCTAssertEqual(SystemMath.ago("2026-12-16T08:59:57+00:00", now: now), "just now")
        XCTAssertEqual(SystemMath.ago("2026-12-16T08:48:00+00:00", now: now), "12 min ago")
        XCTAssertEqual(SystemMath.ago("2026-12-16T06:00:00+00:00", now: now), "3 h ago")
        XCTAssertEqual(SystemMath.ago("2026-12-14T09:00:00+00:00", now: now), "2 days ago")
        XCTAssertEqual(SystemMath.ago("2026-12-16T09:05:00+00:00", now: now), "just now")   // a clock ahead
        XCTAssertNil(SystemMath.ago(nil, now: now))
        XCTAssertNil(SystemMath.ago("yesterday", now: now))
    }
}
