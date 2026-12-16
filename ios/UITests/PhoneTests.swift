import XCTest

/// Every screen of the iPhone app, in each state it has (day, morning, evening, bedtime, a night
/// running, the alarm ringing, the box offline), crawled button by button against the simulated
/// box; then the flows that matter most, step by step with what the screen must show.
final class PhoneScreensTests: CrawlTestCase {

    // MARK: Home through the day

    private var onHome: () -> Bool { { [unowned self] in self.app.buttons["dial.plus"].exists } }

    func testHomeDay() {
        crawl("Home · day", open: { launch(localHour: 13); tab("Home") }, here: onHome)
    }

    func testHomeMorning() {
        box.scenario("checkin_due")
        box.scenario("alert")
        crawl("Home · morning (check-in due, a bed alert)", open: { launch(localHour: 7.5); tab("Home") },
              here: onHome)
    }

    func testHomeEvening() {
        crawl("Home · evening", open: { launch(localHour: 20); tab("Home") }, here: onHome)
    }

    func testHomeBedtime() {
        crawl("Home · bedtime", open: { launch(localHour: 22.75); tab("Home") }, here: onHome)
    }

    func testHomeNight() {
        box.scenario("night")
        box.settle()
        crawl("Home · night (dim screen)", open: { launch(); tab("Home") },
              here: { [unowned self] in self.app.buttons["night.plus"].exists })
    }

    func testHomeNightFull() {
        box.scenario("night")
        box.settle()
        crawl("Home · night, full app", open: { [unowned self] in
            launch(); tab("Home")
            if app.buttons["Full app"].waitForExistence(timeout: 15) { app.buttons["Full app"].tap() }
        }, here: onHome)
    }

    func testHomeAlarmRinging() {
        executionTimeAllowance = 900     // the bed rings again before each ending press
        box.scenario("ringing")
        let ringing = box.waitStatus(timeout: 120) { s in
            ((s["wake_alert"] as? [String: Any])?["ringing"] as? Bool) == true
        }
        if !ringing { record("Home · alarm ringing", "(setup)", nil, "FAIL", "the simulated bed never rang") }
        crawl("Home · alarm ringing", reset: { [unowned self] in self.ringAgain() }, open: { launch(); tab("Home") },
              here: { [unowned self] in self.app.buttons["alarm.snooze"].exists || self.app.buttons["dial.plus"].exists })
    }

    func testHomeOffline() {
        // a box address that answers nothing: the offline card after a few missed polls
        offline = true
        crawl("Home · bed computer offline", open: { [unowned self] in
            launch(boxURL: "http://localhost:9")
            tab("Home")
            _ = app.buttons["Open the Eight Sleep app"].waitForExistence(timeout: 40)
        }, here: { [unowned self] in self.app.buttons["Open the Eight Sleep app"].exists })
    }

    func testCantSleep() {
        box.scenario("night")
        box.settle()
        crawl("Can't sleep", open: { [unowned self] in
            launch(); tab("Home")
            if app.buttons["Can't sleep?"].waitForExistence(timeout: 15) { app.buttons["Can't sleep?"].tap() }
        }, here: { [unowned self] in self.app.navigationBars["Can't sleep"].exists })
    }

    func testBreathe() {
        crawl("Breathe", open: { [unowned self] in
            launch(localHour: 20); tab("Home")
            tapScrolling("Breathe for 5 minutes")
        }, here: { [unowned self] in self.app.navigationBars["Breathe"].exists })
    }

    func testAlarmEditor() {
        crawl("Alarm editor", open: { [unowned self] in
            launch(localHour: 13); tab("Home")
            tapScrolling("home.alarmCard")
        }, here: { [unowned self] in self.app.navigationBars["Alarm"].exists })
    }

    func testLastNight() {
        crawl("Last night", open: { [unowned self] in
            launch(localHour: 7.5); tab("Home")
            tapScrolling("home.lastNight")
        }, here: { [unowned self] in self.exists("screen.nightDetail") })
    }

    // MARK: the other tabs

    func testTonightAuto() {
        crawl("Tonight", open: { launch(); tab("Tonight") },
              here: { [unowned self] in self.app.navigationBars["Tonight"].exists })
    }

    func testTonightManual() {
        box.scenario("manual")
        box.settle()
        crawl("Tonight · manual", open: { launch(); tab("Tonight") },
              here: { [unowned self] in self.app.navigationBars["Tonight"].exists })
    }

    func testSleepTab() {
        crawl("Data", open: { launch(); tab("Data") },
              here: { [unowned self] in self.app.navigationBars["Data"].exists })
    }

    /// The Data tab's other sections, each on its own (their rows open detail screens).
    func testDataTrends() {
        crawl("Data · Trends", open: { [unowned self] in
            launch(); tab("Data"); tapChip("data.tab.trends", bar: "data.chips")
        }, here: { [unowned self] in self.exists("data.section.trends") })
    }

    func testDataBiomarkers() {
        crawl("Data · Biomarkers", open: { [unowned self] in
            launch(); tab("Data"); tapChip("data.tab.biomarkers", bar: "data.chips")
        }, here: { [unowned self] in self.exists("data.section.biomarkers") })
    }

    func testDataDrivers() {
        crawl("Data · What moves you", open: { [unowned self] in
            launch(); tab("Data"); tapChip("data.tab.drivers", bar: "data.chips")
        }, here: { [unowned self] in self.exists("data.section.drivers") })
    }

    /// Data > System: health, the Pod, learning; its checks and its nights list.
    func testSystem() {
        crawl("Data · System", open: { [unowned self] in
            launch(); tab("Data"); tapScrolling("data.system")
        }, here: { [unowned self] in self.app.navigationBars["System"].exists })
    }

    func testSystemNights() {
        crawl("Data · System · Nights", open: { [unowned self] in
            launch(); tab("Data"); tapScrolling("data.system"); tapScrolling("system.nights")
        }, here: { [unowned self] in self.app.navigationBars["Nights"].exists })
    }

    /// A night opened from the Data tab's list (the newest: seeded minute by minute): the
    /// aligned timeline, and each marker's row.
    func testNightTimeline() {
        crawl("Data · a night's timeline", open: { [unowned self] in
            launch(); tab("Data")
            if let row = self.firstNightRow() { self.tap(row) }
        }, here: { [unowned self] in self.exists("screen.nightDetail") })
    }

    /// The first night in the Data tab's "Recent nights" list.
    private func firstNightRow() -> Found? {
        for n in 0...8 {
            if let f = found().first(where: { $0.key.hasPrefix("night.row.") }) { return f }
            if n < 8 { app.swipeUp(); Thread.sleep(forTimeInterval: 0.4) }
        }
        return nil
    }

    func testToday() {
        crawl("Today", open: { launch(); tab("Today") },
              here: { [unowned self] in self.app.navigationBars["Today"].exists })
    }

    func testTravel() {
        crawl("Travel", open: { [unowned self] in
            launch(); tab("Today"); tapScrolling("Plan a trip or a schedule change")
        }, here: { [unowned self] in self.app.navigationBars["Travel"].exists })
    }

    func testExperiments() {
        crawl("Experiments", open: { [unowned self] in
            launch(); tab("Today"); tapScrolling("Your experiments")
        }, here: { [unowned self] in self.app.navigationBars["Experiments"].exists })
    }

    func testPulseCheck() {
        crawl("Pulse check", open: { [unowned self] in
            launch(); tab("Today"); tapScrolling("Pulse check (60 s, fingertip)")
        }, here: { [unowned self] in self.app.navigationBars["Pulse check"].exists })
    }

    func testHealth() {
        crawl("Health", open: { [unowned self] in
            launch(); tab("Today"); tapScrolling("Apple Health sync")
        }, here: { [unowned self] in self.app.navigationBars["Health"].exists })
    }

    func testSettings() {
        crawl("Settings", open: { launch(); tab("Settings") },
              here: { [unowned self] in self.app.navigationBars["Settings"].exists })
    }

    func testWebDashboard() {
        crawl("Dashboard (web)", open: { [unowned self] in
            launch(); tab("Settings"); tapScrolling("Full dashboard (web)")
        }, here: { [unowned self] in self.app.navigationBars["Dashboard"].exists })
    }
}

/// The flows that matter most, checked step by step: what the box received and what the screen
/// shows at each step.
final class PhoneFlowTests: CrawlTestCase {

    private func step(_ flow: String, _ what: String, _ ok: Bool, _ detail: String = "") {
        record(flow, what, Intent(does: what), ok ? "PASS" : "FAIL", detail)
    }

    private func nudges(since: Int) -> [FakeBox.Request] {
        box.requests(since: since).filter { $0.path == "/tonight/temp/nudge" }
    }

    /// +/- : the dial moves at once, quick taps go as one request, the bed takes it.
    func testDialTaps() {
        let flow = "Flow · dial +/-"
        launch(localHour: 13)
        tab("Home")
        let plus = app.buttons["dial.plus"], minus = app.buttons["dial.minus"]
        guard plus.waitForExistence(timeout: 20) else { return step(flow, "dial on Home", false) }
        _ = waitUntil(15) { plus.isEnabled }
        let r0 = box.requestMark, c0 = box.commandMark
        plus.doubleTap()      // two taps 0.1 s apart (two .tap() calls take a second each)
        // "+2 pending" lasts 0.7 s (then "Sending…"): on a slow simulator the first look can
        // come after it. Either label within 1.5 s shows the taps were taken at once; the
        // request check below says whether they went as one +2.
        let shows = waitUntil(1.5) {
            self.app.staticTexts["+2 pending"].exists || self.app.staticTexts["Sending…"].exists
        }
        step(flow, "two quick taps show at once", shows, shows ? "" : describeScreen())
        Thread.sleep(forTimeInterval: 3)
        let n = nudges(since: r0)
        step(flow, "two quick taps go as one request", n.count == 1,
             n.map { "\($0.line) \($0.body ?? "")" }.joined(separator: "; "))
        let applied = waitCall(Catalog.nudge, since: r0, cmdSince: c0)
        step(flow, "the bed's daemon applies it", applied == nil, applied ?? "")
        let r1 = box.requestMark
        minus.tap()
        Thread.sleep(forTimeInterval: 3)
        let m = nudges(since: r1)
        let delta = ((m.first?.body as? [String: Any])?["delta_f"] as? Double) ?? 0
        step(flow, "one tap cooler sends a negative change", m.count == 1 && delta < 0, "delta_f \(delta)")
        // twelve fast taps: the box's guard allows 7 °F in 30 s, the app says so instead of failing
        for _ in 0..<12 { plus.tap() }
        Thread.sleep(forTimeInterval: 4)
        step(flow, "twelve fast taps: no crash", app.state == .runningForeground)
    }

    /// The alarm from ringing to up: Snooze, Lights off, Alarm off, I'm awake.
    func testAlarmFromRingingToUp() {
        let flow = "Flow · alarm"
        box.scenario("ringing")
        let rang = box.waitStatus(timeout: 120) { s in
            ((s["wake_alert"] as? [String: Any])?["ringing"] as? Bool) == true
        }
        step(flow, "the simulated bed rings", rang)
        launch()
        tab("Home")
        let snooze = app.buttons["alarm.snooze"]
        guard snooze.waitForExistence(timeout: 20) else {
            return step(flow, "Home shows the alarm controls while it rings", false)
        }
        step(flow, "Home shows the alarm controls while it rings", true)
        step(flow, "it says it's time to get up", app.staticTexts["Time to get up"].exists)
        snooze.tap()
        let snoozed = box.waitStatus(timeout: 15) { s in
            ((s["wake_alert"] as? [String: Any])?["snoozed_until"] as? String) != nil
        }
        step(flow, "Snooze: the bed is snoozed", snoozed)
        let says = waitUntil(12) {
            app.staticTexts.matching(NSPredicate(format: "label BEGINSWITH 'Snoozed until'")).firstMatch.exists
        }
        step(flow, "Snooze: Home says until when", says, says ? "" : describeScreen()
             + " · box snoozed_until \((box.status()["wake_alert"] as? [String: Any])?["snoozed_until"] ?? "-")")
        step(flow, "Snooze: the button now says Snooze again",
             waitUntil(5) { app.buttons["alarm.snooze"].label == "Snooze again" })
        let r0 = box.requestMark, c0 = box.commandMark
        app.buttons["alarm.lightsOff"].tap()
        let lights = waitCall(Call(method: "POST", path: "/wake/light", command: "light_off",
                                   body: ["on": "false"]), since: r0, cmdSince: c0)
        step(flow, "Lights off: the lights go off", lights == nil, lights ?? "")
        step(flow, "Lights off: the button says they're off",
             waitUntil(5) { app.buttons["alarm.lightsOff"].label.contains("Lights are off") })
        let r1 = box.requestMark, c1 = box.commandMark
        app.buttons["alarm.off"].tap()
        let off = waitCall(Call(method: "POST", path: "/tonight/alarm-off", command: "alarm_off"),
                           since: r1, cmdSince: c1)
        step(flow, "Alarm off: the bed stops", off == nil, off ?? "")
        let quiet = box.waitStatus(timeout: 15) { s in
            let a = s["wake_alert"] as? [String: Any]
            return (a?["ringing"] as? Bool) != true && a?["snoozed_until"] as? String == nil
        }
        step(flow, "Alarm off: not ringing, not snoozed", quiet)
        // "Alarm off, keep sleeping": the night goes on, and with the next status Home goes back
        // to the dim night screen. Let it (the alarm card's own "I'm awake" disappears under a
        // tap aimed at it during the change), then use whichever "I'm awake" is showing.
        Thread.sleep(forTimeInterval: 3)
        let r2 = box.requestMark, c2 = box.commandMark
        _ = waitUntil(10) {
            self.app.buttons["alarm.awake"].exists || self.app.buttons["session.awake"].exists
                || self.app.buttons["night.awake"].exists
        }
        if app.buttons["night.awake"].exists {
            app.buttons["night.awake"].tap()
            let yes = app.sheets.buttons["I'm awake"].firstMatch
            if yes.waitForExistence(timeout: 5) { yes.tap() }
        } else if app.buttons["alarm.awake"].exists {
            app.buttons["alarm.awake"].tap()
        } else if app.buttons["session.awake"].exists {
            app.buttons["session.awake"].tap()
        }
        let up = waitCall(Call(method: "POST", path: "/tonight/wake-up", command: "woke_up"),
                          since: r2, cmdSince: c2)
        step(flow, "I'm awake: the night ends", up == nil, up == nil ? "" : (up ?? "") + "; " + describeScreen()
             + " · box state \(box.status()["state"] ?? "-")")
        step(flow, "I'm awake: Home offers the morning light off",
             app.buttons["morning.lightsOff"].waitForExistence(timeout: 15))
        step(flow, "no crash through the whole wake-up", app.state == .runningForeground)
    }

    /// Auto / Manual / View and power: the control shows the choice at once, the bed follows,
    /// Home follows.
    func testModeAndPower() {
        let flow = "Flow · who controls the bed"
        launch()
        tab("Tonight")
        guard app.navigationBars["Tonight"].waitForExistence(timeout: 20) else {
            return step(flow, "Tonight opens", false)
        }
        let manual = app.buttons["Manual"]
        _ = manual.waitForExistence(timeout: 10)
        manual.tap()
        step(flow, "Manual is selected at once", waitUntil(1.0) { manual.isSelected })
        step(flow, "the bed goes Manual", box.waitStatus(timeout: 15) { ($0["mode"] as? String) == "manual" })
        let apply = app.buttons["Apply"]
        step(flow, "Manual shows the temperature and Apply", apply.waitForExistence(timeout: 5))
        let inc = app.steppers.firstMatch.buttons.element(boundBy: 1)
        if inc.exists { inc.tap(); inc.tap() }
        let r0 = box.requestMark, c0 = box.commandMark
        if apply.exists { apply.tap() }
        let t = waitCall(Call(method: "POST", path: "/tonight/temp", command: "set_temp",
                              body: ["target_f": "*"]), since: r0, cmdSince: c0)
        step(flow, "Apply sets the temperature", t == nil, t ?? "")
        app.buttons["View"].tap()
        step(flow, "the bed goes View-only", box.waitStatus(timeout: 15) { ($0["mode"] as? String) == "view" })
        tab("Home")
        let plus = app.buttons["dial.plus"]
        step(flow, "View: Home's +/- are off", plus.waitForExistence(timeout: 10) && waitUntil(8) { !plus.isEnabled })
        tab("Tonight")
        app.buttons["Auto"].tap()
        step(flow, "back to Auto", box.waitStatus(timeout: 15) { ($0["mode"] as? String) == "auto" })
        let power = app.switches["Bed on"]
        guard power.waitForExistence(timeout: 10) else { return step(flow, "the power switch", false) }
        let r1 = box.requestMark
        power.coordinate(withNormalizedOffset: CGVector(dx: 0.93, dy: 0.5)).tap()
        step(flow, "Bed off shows at once", waitUntil(1.0) { (power.value as? String) == "0" })
        step(flow, "the bed turns off", box.waitStatus(timeout: 15) { ($0["power_on"] as? Bool) == false })
        step(flow, "it sent power-off",
             box.requests(since: r1).contains { $0.path == "/control/power-off" && $0.status < 400 })
        tab("Home")
        step(flow, "Home shows Off", app.staticTexts["Off"].waitForExistence(timeout: 10))
        tab("Tonight")
        power.coordinate(withNormalizedOffset: CGVector(dx: 0.93, dy: 0.5)).tap()
        step(flow, "the bed turns back on", box.waitStatus(timeout: 15) { ($0["power_on"] as? Bool) == true })
    }

    /// The morning check-in: every answer reaches the box.
    func testCheckin() {
        let flow = "Flow · morning check-in"
        box.scenario("checkin_due")
        launch(localHour: 7.5)
        tab("Home")
        guard app.buttons["checkin.rested.4"].waitForExistence(timeout: 25) else {
            return step(flow, "the check-in shows in the morning", false)
        }
        step(flow, "the check-in shows in the morning", true)
        let save = app.buttons["checkin.save"]
        step(flow, "Save waits for \"rested\"", save.exists && !save.isEnabled)
        for id in ["checkin.rested.4", "checkin.groggy.A bit", "checkin.wakes.1", "checkin.onset.normal",
                   "checkin.factor.stress"] {
            let b = app.buttons[id]
            if !b.isHittable { app.swipeUp() }
            b.tap()
        }
        if !save.isHittable { app.swipeUp() }
        let r0 = box.requestMark
        save.tap()
        var sent: [String: Any] = [:]
        let arrived = waitUntil(10) {
            if let r = box.requests(since: r0).first(where: { $0.path == "/checkin" && $0.method == "POST" }) {
                sent = r.body as? [String: Any] ?? [:]
                return r.status < 400
            }
            return false
        }
        step(flow, "Save sends it, accepted", arrived)
        let f = sent["factors"] as? [String: Any]
        step(flow, "rested 4 of 5 → 8 of 10", "\(sent["rested"] ?? "")" == "8" || "\(sent["rested"] ?? "")" == "8.0",
             "\(sent)")
        step(flow, "grogginess, wake-ups, onset, factors all sent",
             sent["grogginess"] != nil && "\(sent["awakenings_felt"] ?? "")" == "1"
                && (sent["onset_feel"] as? String) == "normal" && "\(f?["stress"] ?? "")" == "1")
        step(flow, "the card says it's saved",
             app.staticTexts["Saved. Your bed learns from every answer."].waitForExistence(timeout: 8))
    }
}
