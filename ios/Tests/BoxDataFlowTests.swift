import XCTest

/// Everything the app reads from the bed's computer decodes, and the buttons that live outside
/// the app (Control Center, the lock screen, the Live Activity, Siri) reach it. Runs against the
/// simulated box in CI's UI lane (ios/scripts/fake_box.py); skipped when there is none.
final class BoxDataFlowTests: XCTestCase {
    private let api = APIClient.shared
    private let box = FakeBox.shared

    override func setUpWithError() throws {
        try XCTSkipUnless(Store.testBox != nil && box.reachable,
                          "no simulated box (CI's UI lane starts ios/scripts/fake_box.py)")
    }

    private func row(_ screen: String, _ button: String, _ does: String, _ ok: Bool, _ detail: String) {
        box.report([["platform": "Outside the app", "screen": screen, "button": button, "does": does,
                     "result": ok ? "PASS" : "FAIL", "detail": detail, "requests": [], "test": name]])
    }

    /// Every screen's data: the request is accepted and the reply decodes into the app's models.
    func testEveryReadDecodes() async throws {
        func read(_ what: String, _ op: () async throws -> String) async {
            do {
                let detail = try await op()
                row("Data the screens read", what, "Decodes the box's reply", true, detail)
            } catch {
                row("Data the screens read", what, "Decodes the box's reply", false, "\(error)")
                XCTFail("\(what): \(error)")
            }
        }
        await read("GET /status") {
            let s = try await self.api.status()
            XCTAssertNotNil(s.mode)
            XCTAssertNotNil(s.powerOn)
            return "mode \(s.mode ?? "-"), power \(s.powerOn.map { "\($0)" } ?? "-"), state \(s.state ?? "-")"
        }
        await read("GET /watch/today") { _ = try await self.api.watchToday(); return "ok" }
        var last: String?
        await read("GET /nights") {
            let n = try await self.api.nights(limit: 21)
            XCTAssertFalse(n.isEmpty, "the seeded nights")
            last = n.last?.date
            return "\(n.count) nights"
        }
        if let d = last {
            await read("GET /nights/{date}/samples") { "\(try await self.api.nightSamples(date: d).count) samples" }
        }
        await read("GET /outcomes/disruptors") { _ = try await self.api.disruptors(); return "ok" }
        await read("GET /review/weekly") { _ = try await self.api.weeklyReview(); return "ok" }
        await read("GET /nudges/config") { _ = try await self.api.nudges(); return "ok" }
        await read("GET /alerts/active") { "\(try await self.api.activeAlerts().count) alerts" }
        await read("GET /checkin/status") { _ = try await self.api.checkinStatus(); return "ok" }
        await read("GET /cbti/advice") { _ = try await self.api.sleepWindow(); return "ok" }
        await read("GET /circadian") { _ = try await self.api.bodyClock(); return "ok" }
        await read("GET /circadian/shift-plan") { _ = try await self.api.activeShiftPlan(); return "ok" }
        await read("GET /experiments/templates") { "\(try await self.api.experimentTemplates().count) templates" }
        await read("GET /experiments") { "\(try await self.api.experiments().count) experiments" }
        // the Data tab: what the box sends must be what the app reads (lists, not keyed tables)
        await read("GET /biomarkers") {
            let b = try await self.api.biomarkers()
            XCTAssertNotNil(b.markers, "markers")
            return "\(b.markers?.count ?? 0) markers"
        }
        await read("GET /datacenter/last-night") { _ = try await self.api.lastNightReport(); return "ok" }
        await read("GET /datacenter/today") { _ = try await self.api.todayReport(); return "ok" }
        await read("GET /datacenter/trends") {
            let t = try await self.api.trendsReport(days: 30)
            XCTAssertNotNil(t.metrics, "trends must arrive as a list")
            return "\(t.metrics?.count ?? 0) measures"
        }
        await read("GET /datacenter/drivers") {
            let d = try await self.api.driversReport()
            XCTAssertNotNil(d.waiting ?? d.findings, "drivers must carry findings or waiting")
            return "\(d.findings?.count ?? 0) findings, \(d.waiting?.count ?? 0) waiting"
        }
        await read("GET /datacenter/records") {
            let r = try await self.api.recordsReport()
            XCTAssertNotNil(r.baselines, "records' baselines must arrive as a list")
            return "\(r.baselines?.count ?? 0) baselines"
        }
        // the aligned night timeline: last night is seeded minute by minute (fake_box.py). Ask
        // for that night by date: past midnight UTC the box's own simulated evening is newer.
        let health = box.send("GET", "/__test__/health") as? [String: Any]
        let seeded = health?["seeded_night"] as? String
        await read("GET /datacenter/night-timeline") {
            let r = try await self.api.nightTimeline(date: seeded)
            let t = try XCTUnwrap(NightTimelineMath.prepare(r), "last night must have a timeline")
            XCTAssertTrue(t.hasStages, "stages")
            XCTAssertFalse(t.hr.isEmpty, "heart rate")
            XCTAssertFalse(t.bed.isEmpty, "bed surface")
            XCTAssertFalse(t.target.isEmpty, "what the bed was set to")
            XCTAssertFalse(t.movement.isEmpty, "movement")
            XCTAssertLessThanOrEqual(t.hr.count, 600)
            XCTAssertTrue(t.markers.contains { $0.kind == .awakening }, "the awakening")
            XCTAssertTrue(t.markers.contains { $0.kind == .bed }, "what the bed did")
            return "\(t.count) min, \(t.markers.count) markers"
        }
        await read("GET /datacenter/system") {
            let r = try await self.api.systemReport()
            let h = try XCTUnwrap(r.health, "health")
            XCTAssertNotNil(h.verdict)
            XCTAssertFalse(h.checks.isEmpty, "checks must arrive as a list")
            let s = SystemMath.screen(r)
            XCTAssertFalse(s.control.isEmpty, "controller rows")
            XCTAssertFalse(s.learning.isEmpty, "learning rows")
            return "\(h.verdict ?? "-"), \(h.checks.count) checks"
        }
        await read("GET /nights?limit=90") { "\(try await self.api.nightHistory().count) nights" }
    }

    /// The Control Center / lock screen / Live Activity / Siri buttons: each one's intent, run.
    func testButtonsOutsideTheApp() async throws {
        func press(_ screen: String, _ button: String, _ does: String, path: String,
                   _ op: () async throws -> Void) async {
            let mark = box.requestMark
            do {
                try await op()
                let hit = box.requests(since: mark).first { $0.path == path }
                let ok = hit.map { $0.status < 400 } ?? false
                row(screen, button, does, ok, hit?.line ?? "no \(path) arrived")
                XCTAssertTrue(ok, "\(button): \(hit?.line ?? "nothing arrived")")
            } catch {
                row(screen, button, does, false, "\(error)")
                XCTFail("\(button): \(error)")
            }
        }
        let cc = "Control Center · Lock Screen · Live Activity"
        await press(cc, "Snooze", "Snoozes the alarm", path: "/tonight/snooze") {
            _ = try await SnoozeControlIntent().perform()
        }
        await press(cc, "Lights off", "Wake lights off", path: "/wake/light") {
            _ = try await LightsOffIntent().perform()
        }
        await press(cc, "Warmer", "One dial step warmer", path: "/tonight/temp/nudge") {
            _ = try await DialStepIntent(steps: 1).perform()
        }
        await press(cc, "Cooler", "One dial step cooler", path: "/tonight/temp/nudge") {
            _ = try await DialStepIntent(steps: -1).perform()
        }
        await press(cc, "I'm awake", "Ends the night", path: "/tonight/wake-up") {
            _ = try await WakeUpControlIntent().perform()
        }
        // "Going to sleep" opens the app, which runs the bedtime routine as it comes forward
        _ = try await BedtimeControlIntent().perform()
        let asked = BedtimeRequest.take()
        row(cc, "Going to sleep", "Opens the app, which starts the night", asked,
            asked ? "the app will start the night as it opens" : "no request left for the app")
        XCTAssertTrue(asked)
    }
}

/// Bodies the app sends can't crash it: NaN, infinity and odd types become JSON-safe.
final class JSONSafeTests: XCTestCase {
    func testNonFiniteNumbersBecomeNull() throws {
        let body: [String: Any] = ["a": Double.nan, "b": [1.0, Double.infinity, -Double.infinity],
                                   "c": ["d": Float.nan], "e": true, "f": 3, "g": "x",
                                   "h": Optional<Double>.none as Any, "i": Date(timeIntervalSince1970: 0)]
        XCTAssertFalse(JSONSerialization.isValidJSONObject(body))
        let clean = JSONSafe.clean(body)
        XCTAssertTrue(JSONSerialization.isValidJSONObject(clean))
        let data = try JSONSerialization.data(withJSONObject: clean)
        let back = try XCTUnwrap(try JSONSerialization.jsonObject(with: data) as? [String: Any])
        XCTAssertTrue(back["a"] is NSNull)
        XCTAssertEqual((back["b"] as? [Any])?.count, 3)
        XCTAssertEqual(back["e"] as? Bool, true)
        XCTAssertEqual(back["f"] as? Int, 3)
        XCTAssertEqual(back["g"] as? String, "x")
        XCTAssertTrue(back["h"] is NSNull)
    }
}

/// The box's timestamps parse in every shape it sends (shared formatters since 2026-12-14).
final class TimestampTests: XCTestCase {
    func testShapes() {
        let naive = Hypnogram.date("2026-12-13T23:01:00")
        XCTAssertNotNil(naive)
        XCTAssertNotNil(Hypnogram.date("2026-12-13T23:01:00.123456"))
        XCTAssertNotNil(Hypnogram.date("2026-12-13T23:01:00.123"))
        XCTAssertEqual(Hypnogram.date("2026-12-14T04:01:00Z")?.timeIntervalSince1970,
                       Hypnogram.date("2026-12-13T23:01:00-05:00")?.timeIntervalSince1970)
        XCTAssertNotNil(Hypnogram.date("2026-12-13T23:01:00.123456+00:00"))
        XCTAssertNil(Hypnogram.date("garbage"))
        XCTAssertNil(Hypnogram.date(nil))
    }
}
