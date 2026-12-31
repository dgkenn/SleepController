import XCTest

/// Every screen of the Watch app, in each part of the day and night, crawled button by button
/// against the simulated box (ios/scripts/fake_box.py); then the 3 a.m. and alarm flows.
final class WatchScreensTests: CrawlTestCase {
    override var platform: String { "Apple Watch" }
    override var table: [String: Intent] { Catalog.watch }

    private var onDial: () -> Bool { { [unowned self] in self.app.buttons["watch.dial.plus"].exists } }

    func testWatchDay() {
        crawl("Watch · day", open: { launch(localHour: 13) }, here: onDial)
    }

    func testWatchMoreToday() {
        crawl("Watch · more today", open: { [unowned self] in
            launch(localHour: 13)
            let more = self.app.buttons["watch.more.today"]
            _ = more.waitForExistence(timeout: 20)
            for _ in 0..<5 where !more.isHittable { self.app.swipeUp() }
            if more.exists { more.tap() }
        }, here: { [unowned self] in self.app.buttons["watch.day.breathe"].exists })
    }

    func testWatchMorning() {
        crawl("Watch · morning", open: { launch(localHour: 7.5) }, here: onDial)
    }

    func testWatchEvening() {
        crawl("Watch · evening", open: { launch(localHour: 20) }, here: onDial)
    }

    func testWatchBedtime() {
        crawl("Watch · bedtime", open: { launch(localHour: 22.75) }, here: onDial)
    }

    func testWatchNight() {
        box.scenario("night")
        box.settle()
        crawl("Watch · 3 a.m.", open: { launch() },
              here: { [unowned self] in self.app.buttons["watch.night.hot"].exists })
    }

    func testWatchWhyAwake() {
        box.scenario("night")
        box.settle()
        crawl("Watch · why awake", open: { [unowned self] in
            launch()
            if self.app.buttons["watch.night.awake"].waitForExistence(timeout: 20) {
                self.app.buttons["watch.night.awake"].tap()
            }
        }, here: { [unowned self] in self.app.buttons["watch.why.noise"].exists })
    }

    func testWatchAlarm() {
        executionTimeAllowance = 900     // the bed rings again before each ending press
        box.scenario("ringing")
        let rang = box.waitStatus(timeout: 120) { s in
            ((s["wake_alert"] as? [String: Any])?["ringing"] as? Bool) == true
        }
        if !rang { record("Watch · alarm", "(setup)", nil, "FAIL", "the simulated bed never rang") }
        crawl("Watch · alarm", reset: { [unowned self] in self.ringAgain() }, open: { launch() },
              here: { [unowned self] in self.app.buttons["watch.alarm.snooze"].exists })
    }

    func testWatchBreathe() {
        crawl("Watch · breathe", open: { [unowned self] in
            launch(localHour: 20)
            for _ in 0..<5 where !self.app.buttons["Breathe"].isHittable { self.app.swipeUp() }
            if self.app.buttons["Breathe"].exists { self.app.buttons["Breathe"].tap() }
        }, here: { [unowned self] in self.app.staticTexts["Breathe"].exists && self.app.switches["Warm the bed"].exists })
    }
}

/// The night on the wrist, step by step.
final class WatchFlowTests: CrawlTestCase {
    override var platform: String { "Apple Watch" }
    override var table: [String: Intent] { Catalog.watch }

    private func step(_ flow: String, _ what: String, _ ok: Bool, _ detail: String = "") {
        record(flow, what, Intent(does: what), ok ? "PASS" : "FAIL", detail)
    }

    /// An alarm made in the Eight Sleep app: the row, Turn off, confirmed.
    func testAlarmFromTheEightSleepAppTurnsOff() {
        let flow = "Watch flow · another app's alarm"
        box.scenario("foreign_alarm")
        launch(localHour: 13)
        let row = app.buttons["watch.alarm.row"]
        guard row.waitForExistence(timeout: 25) else { return step(flow, "the alarm row shows", false) }
        for _ in 0..<8 where !row.isHittable { app.swipeUp() }
        row.tap()
        let off = app.buttons["watch.alarm.turnoff"]
        guard off.waitForExistence(timeout: 15) else {
            return step(flow, "the sheet offers to turn it off", false, describeScreen())
        }
        let r0 = box.requestMark, c0 = box.commandMark
        for _ in 0..<4 where !off.isHittable { app.swipeUp() }
        off.tap()
        let sent = waitCall(Call(method: "DELETE", path: "/tonight/wake", command: "clear_wake"),
                            since: r0, cmdSince: c0)
        step(flow, "Turn off tonight's alarm reaches the bed", sent == nil, sent ?? "")
        let state = app.staticTexts["watch.alarm.state"]
        step(flow, "the sheet says it is off",
             waitUntil(20) { state.exists && state.label.contains("off tonight") },
             state.exists ? state.label : describeScreen())
    }

    private func reveal(_ e: XCUIElement) {
        for _ in 0..<10 where !(e.exists && e.isHittable) { app.swipeUp() }
    }

    /// Preheat, switch to pre-cool, stop: each reaches the bed and the line follows.
    func testPreheatAndPreCool() {
        let flow = "Watch flow · preheat"
        launch(localHour: 13)
        let warm = app.buttons["watch.prep.warm"]
        guard warm.waitForExistence(timeout: 30) else {
            return step(flow, "Preheat shows at home", false, describeScreen())
        }
        reveal(warm)
        let r0 = box.requestMark, c0 = box.commandMark
        warm.tap()
        let on = waitCall(Call(method: "POST", path: "/bed/prep", body: ["dial": "3"]),
                          since: r0, cmdSince: c0)
        step(flow, "Preheat +3 reaches the bed", on == nil, on ?? "")
        let stop = app.buttons["watch.prep.stop"]
        step(flow, "a Stop button shows while it is on", stop.waitForExistence(timeout: 20))
        let cool = app.buttons["watch.prep.cool"]
        reveal(cool)
        let r1 = box.requestMark, c1 = box.commandMark
        cool.tap()
        let over = waitCall(Call(method: "POST", path: "/bed/prep", body: ["dial": "-3"]),
                            since: r1, cmdSince: c1)
        step(flow, "Pre-cool switches over", over == nil, over ?? "")
        _ = stop.waitForExistence(timeout: 10)
        reveal(stop)
        let r2 = box.requestMark, c2 = box.commandMark
        stop.tap()
        let off = waitCall(Call(method: "POST", path: "/bed/prep/stop"), since: r2, cmdSince: c2)
        step(flow, "Stop reaches the bed", off == nil, off ?? "")
    }

    /// Away: no dial and no preheat on the face; the bed stays behind "Bed at home".
    func testAwayHidesTheBed() {
        let flow = "Watch flow · away"
        box.scenario("away")
        launch(localHour: 13)
        let link = app.buttons["Bed at home"]
        guard link.waitForExistence(timeout: 30) else {
            return step(flow, "the away face shows", false, describeScreen())
        }
        step(flow, "the away face shows", true)
        step(flow, "no dial on the away face", !app.buttons["watch.dial.plus"].exists)
        step(flow, "no preheat on the away face", !app.buttons["watch.prep.warm"].exists)
        reveal(link)
        link.tap()
        step(flow, "Bed at home has the dial",
             app.buttons["watch.dial.plus"].waitForExistence(timeout: 10), describeScreen())
    }

    /// A box without preheat: no buttons.
    func testOlderBoxHasNoPreheat() {
        let flow = "Watch flow · older box"
        box.scenario("prep_old")
        launch(localHour: 13)
        let dial = app.buttons["watch.dial.plus"]
        guard dial.waitForExistence(timeout: 30) else {
            return step(flow, "the day face shows", false, describeScreen())
        }
        step(flow, "no preheat buttons", !app.buttons["watch.prep.warm"].waitForExistence(timeout: 8))
    }

    /// The bed buzzing with nothing armed here: the alarm screen shows and Alarm off works.
    func testBuzzingWithNothingArmed() {
        let flow = "Watch flow · buzzing, nothing armed"
        box.scenario("foreign_ringing")
        launch()
        let off = app.buttons["watch.alarm.off"]
        guard off.waitForExistence(timeout: 30) else {
            return step(flow, "the alarm screen shows", false, describeScreen())
        }
        step(flow, "the alarm screen shows", true)
        let r0 = box.requestMark, c0 = box.commandMark
        for _ in 0..<4 where !off.isHittable { app.swipeUp() }
        off.tap()
        let sent = waitCall(Call(method: "POST", path: "/tonight/alarm-off", command: "alarm_off"),
                            since: r0, cmdSince: c0)
        step(flow, "Alarm off reaches the bed", sent == nil, sent ?? "")
    }

    /// 3 a.m.: too hot twice, the Crown, why awake, hold to end the night.
    func testThreeAM() {
        let flow = "Watch flow · 3 a.m."
        box.scenario("night")
        box.settle()
        launch()
        let hot = app.buttons["watch.night.hot"]
        guard hot.waitForExistence(timeout: 25) else { return step(flow, "the night screen shows", false) }
        step(flow, "the night screen shows while a night runs", true)
        let r0 = box.requestMark, c0 = box.commandMark
        hot.tap()
        hot.tap()
        Thread.sleep(forTimeInterval: 3)
        let n = box.requests(since: r0).filter { $0.path == "/tonight/temp/nudge" }
        let delta = ((n.first?.body as? [String: Any])?["delta_f"] as? Double) ?? 0
        step(flow, "Too hot ×2: one cooler request", n.count == 1 && delta < 0, "delta_f \(delta)")
        let applied = waitCall(Catalog.nudge, since: r0, cmdSince: c0)
        step(flow, "the bed takes it", applied == nil, applied ?? "")
        let r1 = box.requestMark
        XCUIDevice.shared.rotateDigitalCrown(delta: 0.5)
        Thread.sleep(forTimeInterval: 3)
        let crown = box.requests(since: r1).filter { $0.path == "/tonight/temp/nudge" }
        step(flow, "the Digital Crown moves the bed", !crown.isEmpty, crown.map(\.line).joined(separator: "; "))
        app.buttons["watch.night.awake"].tap()
        let why = app.buttons["watch.why.bathroom"]
        step(flow, "I'm awake asks why", why.waitForExistence(timeout: 8))
        let r2 = box.requestMark, c2 = box.commandMark
        if why.exists { why.tap() }
        let said = waitCall(Call(method: "POST", path: "/night/awake", command: "declared_awake",
                                 body: ["reason": "bathroom"]), since: r2, cmdSince: c2)
        step(flow, "Bathroom: counted, the night goes on", said == nil, said ?? "")
        step(flow, "back on the night screen", hot.waitForExistence(timeout: 8))
        let stillNight = box.status()["session_mode"] as? String
        step(flow, "the night is still running", stillNight != nil, "session_mode \(stillNight ?? "none")")
        let r3 = box.requestMark, c3 = box.commandMark
        let hold = app.descendants(matching: .any).matching(identifier: "watch.night.hold").firstMatch
        if hold.exists { hold.press(forDuration: 1.4) }
        let ended = waitCall(Call(method: "POST", path: "/tonight/wake-up", command: "woke_up"),
                             since: r3, cmdSince: c3)
        step(flow, "holding 1 s ends the night", ended == nil, ended ?? "")
        step(flow, "no crash at 3 a.m.", app.state == .runningForeground)
    }
}
