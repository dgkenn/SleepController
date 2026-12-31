import XCTest

/// Every screen of the iPhone app, in each state it has (day, morning, evening, bedtime, a night
/// running, the alarm ringing, the box offline), crawled button by button against the simulated
/// box; then the flows that matter most, step by step with what the screen must show.
final class PhoneScreensTests: CrawlTestCase {

    // MARK: Bed through the day

    private var onHome: () -> Bool { { [unowned self] in self.app.buttons["dial.plus"].exists } }

    func testHomeDay() {
        crawl("Bed · day", open: { launch(localHour: 13); tab("Bed") }, here: onHome)
    }

    func testHomeMorning() {
        box.scenario("checkin_due")
        box.scenario("alert")
        crawl("Bed · morning (check-in due, a bed alert)", open: { launch(localHour: 7.5); tab("Bed") },
              here: onHome)
    }

    func testHomeEvening() {
        crawl("Bed · evening", open: { launch(localHour: 20); tab("Bed") }, here: onHome)
    }

    func testHomeBedtime() {
        // The app opens on the status it saved last: one saved while the previous test's alarm
        // rang still shows Snooze for a moment (it is believed for 3 min, so a phone opened from
        // a ringing alarm shows it at once). Wait for the box's own answer before pressing.
        crawl("Bed · bedtime", open: { [unowned self] in
            launch(localHour: 22.75); tab("Bed")
            _ = waitUntil(15) { !self.app.buttons["alarm.snooze"].exists }
        }, here: onHome)
    }

    func testHomeNight() {
        box.scenario("night")
        box.settle()
        crawl("Bed · night (black screen)", open: { launch(); tab("Bed") },
              here: { [unowned self] in self.app.buttons["night.plus"].exists })
    }

    func testHomeNightFull() {
        box.scenario("night")
        box.settle()
        crawl("Bed · night, full app", open: { [unowned self] in
            launch(); tab("Bed")
            if app.buttons["Full app"].waitForExistence(timeout: 15) { app.buttons["Full app"].tap() }
        }, here: onHome)
    }

    func testHomeAlarmRinging() {
        // 900 s (CrawlTestCase.longTests): the bed rings again before each ending press
        box.scenario("ringing")
        let ringing = box.waitStatus(timeout: 120) { s in
            ((s["wake_alert"] as? [String: Any])?["ringing"] as? Bool) == true
        }
        if !ringing { record("Bed · alarm ringing", "(setup)", nil, "FAIL", "the simulated bed never rang") }
        crawl("Bed · alarm ringing", reset: { [unowned self] in self.ringAgain() }, open: { launch(); tab("Bed") },
              here: { [unowned self] in self.app.buttons["alarm.snooze"].exists || self.app.buttons["dial.plus"].exists })
    }

    func testHomeOffline() {
        // a box address that answers nothing: the offline card after a few missed polls
        offline = true
        crawl("Bed · bed computer offline", open: { [unowned self] in
            launch(boxURL: "http://localhost:9")
            tab("Bed")
            _ = app.buttons["Open the Eight Sleep app"].waitForExistence(timeout: 40)
        }, here: { [unowned self] in self.app.buttons["Open the Eight Sleep app"].exists })
    }

    func testCantSleep() {
        box.scenario("night")
        box.settle()
        crawl("Can't sleep", open: { [unowned self] in
            launch(); tab("Bed")
            if app.buttons["Can't sleep?"].waitForExistence(timeout: 15) { app.buttons["Can't sleep?"].tap() }
        }, here: { [unowned self] in self.app.navigationBars["Can't sleep"].exists })
    }

    func testBreathe() {
        crawl("Breathe", open: { [unowned self] in
            launch(localHour: 20); tab("Bed")
            tapScrolling("more.breathe")
        }, here: { [unowned self] in self.app.navigationBars["Breathe"].exists })
    }

    func testAlarmEditor() {
        crawl("Alarm editor", open: { [unowned self] in
            launch(localHour: 13); tab("Bed")
            tapScrolling("home.alarmCard")
        }, here: { [unowned self] in self.app.navigationBars["Alarm"].exists })
    }

    func testLastNight() {
        crawl("Last night", open: { [unowned self] in
            launch(localHour: 7.5); tab("Bed")
            tapScrolling("home.lastNight")
        }, here: { [unowned self] in self.exists("screen.nightDetail") })
    }

    func testBedReport() {
        crawl("Last night's bed", open: { [unowned self] in
            launch(localHour: 7.5); tab("Bed")
            _ = app.buttons["more.bedReport"].waitForExistence(timeout: 25)
            tapScrolling("more.bedReport")
        }, here: { [unowned self] in self.app.navigationBars["Last night's bed"].exists })
    }

    // MARK: Bed's sheets and the screens behind "More"

    /// Control (it was the Tonight tab): Auto / Manual / View and power.
    func testBedControl() {
        crawl("Bed · Control", open: { [unowned self] in
            launch(); tab("Bed"); tapScrolling("bed.control")
        }, here: { [unowned self] in self.app.navigationBars["Control"].exists })
    }

    func testBedControlManual() {
        box.scenario("manual")
        box.settle()
        crawl("Bed · Control, manual", open: { [unowned self] in
            launch(); tab("Bed"); tapScrolling("bed.control")
        }, here: { [unowned self] in self.app.navigationBars["Control"].exists })
    }

    func testBedSession() {
        crawl("Bed · Tonight (going to sleep)", open: { [unowned self] in
            launch(localHour: 20); tab("Bed"); tapScrolling("more.session")
        }, here: { [unowned self] in self.app.navigationBars["Tonight"].exists })
    }

    func testBedSessionNight() {
        box.scenario("night")
        box.settle()
        crawl("Bed · Tonight (a night running)", open: { [unowned self] in
            launch(); tab("Bed")
            if app.buttons["Full app"].waitForExistence(timeout: 15) { app.buttons["Full app"].tap() }
            tapScrolling("more.session")
        }, here: { [unowned self] in self.app.navigationBars["Tonight"].exists })
    }

    func testBedWindDown() {
        crawl("Bed · Wind down", open: { [unowned self] in
            launch(localHour: 20); tab("Bed"); tapScrolling("more.windDown")
        }, here: { [unowned self] in self.app.navigationBars["Wind down"].exists })
    }

    func testBedPlan() {
        crawl("Bed · Today's plan", open: { [unowned self] in
            launch(localHour: 9); tab("Bed"); tapScrolling("more.plan")
        }, here: { [unowned self] in self.app.navigationBars["Today's plan"].exists })
    }

    func testBedCheckin() {
        box.scenario("checkin_due")
        crawl("Bed · Check-in", open: { [unowned self] in
            launch(localHour: 7.5); tab("Bed")
            _ = app.buttons["more.checkin"].waitForExistence(timeout: 25)
            tapScrolling("more.checkin")
        }, here: { [unowned self] in self.app.navigationBars["Check-in"].exists })
    }

    func testBedSetup() {
        crawl("Bed · Set up", open: { [unowned self] in
            launch(localHour: 13); tab("Bed")
            _ = app.buttons["more.setup"].waitForExistence(timeout: 15)
            tapScrolling("more.setup")
        }, here: { [unowned self] in self.app.navigationBars["Set up"].exists })
    }

    // MARK: the other tabs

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
            launch(); tab("Data")
            // a tap taken while the Data tab was still filling in left System or Nights unopened
            // (2026-12-19, twice): try again from a fresh look when the screen didn't change
            tapScrolling("data.system", opened: { self.app.navigationBars["System"].exists })
            tapScrolling("system.nights", opened: { self.app.navigationBars["Nights"].exists })
        }, here: { [unowned self] in self.app.navigationBars["Nights"].exists })
    }

    /// A night opened from the Data tab's list (the newest: seeded minute by minute): the
    /// aligned timeline, and each marker's row.
    func testNightTimeline() {
        crawl("Data · a night's timeline", open: { [unowned self] in
            launch(); tab("Data")
            // the tab opens on Summary; the recent nights are in Last night
            tapChip("data.tab.lastNight", bar: "data.chips")
            self.waitQuiet()
            if let row = self.firstNightRow() { self.tap(self.settled(row)) }
        }, here: { [unowned self] in self.exists("screen.nightDetail") })
    }

    /// The first night in the Data tab's "Recent nights" list.
    private func firstNightRow() -> Found? {
        for n in 0...8 {
            if let f = found().first(where: { $0.key.hasPrefix("night.row.") }) { return f }
            if n < 8 { scrollUp(); Thread.sleep(forTimeInterval: 0.4) }
        }
        return nil
    }

    func testToday() {
        crawl("Today", open: { launch(); tab("Today") },
              here: { [unowned self] in self.app.navigationBars["Today"].exists })
    }

    private func crawlToday(_ row: String, _ title: String) {
        crawl(title, open: { [unowned self] in
            launch(); tab("Today")
            tapScrolling(row, opened: { self.app.navigationBars[title].exists })
        }, here: { [unowned self] in self.app.navigationBars[title].exists })
    }

    func testTodayYourDay() { crawlToday("today.day", "Your day") }
    func testTodayIntake() { crawlToday("today.intake", "Coffee, light and meals") }
    func testTodayMove() { crawlToday("today.move", "Movement and training") }
    func testTodayRest() { crawlToday("today.rest", "Nap, shower and air") }
    func testTodayClock() { crawlToday("today.clock", "Body clock") }

    /// The Right now card says something at every part of the day.
    func testRightNowThroughTheDay() {
        for h in [8.0, 13.0, 19.0, 22.0] {
            launch(localHour: h)
            tab("Today")
            let title = app.descendants(matching: .any).matching(identifier: "now.title").firstMatch
            XCTAssertTrue(title.waitForExistence(timeout: 40), "\(h): " + describeScreen())
        }
    }

    func testTravel() {
        crawl("Travel", open: { [unowned self] in
            launch(); tab("Today")
            tapScrolling("Plan a trip or a schedule change", opened: { self.app.navigationBars["Travel"].exists })
        }, here: { [unowned self] in self.app.navigationBars["Travel"].exists })
    }

    func testExperiments() {
        crawl("Experiments", open: { [unowned self] in
            launch(); tab("Today")
            tapScrolling("Your experiments", opened: { self.app.navigationBars["Experiments"].exists })
        }, here: { [unowned self] in self.app.navigationBars["Experiments"].exists })
    }

    func testPulseCheck() {
        crawl("Pulse check", open: { [unowned self] in
            launch(); tab("Today")
            tapScrolling("Pulse check (60 s, fingertip)", opened: { self.app.navigationBars["Pulse check"].exists })
        }, here: { [unowned self] in self.app.navigationBars["Pulse check"].exists })
    }

    func testHealth() {
        crawl("Health", open: { [unowned self] in
            launch(); tab("Today")
            tapScrolling("Apple Health sync", opened: { self.app.navigationBars["Health"].exists })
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

    /// The Data tab on a box with weeks of history (the iPhone lane seeds 60 synthetic nights:
    /// ios/scripts/seed_history.py): every section loads with no error banner and no
    /// "Collecting data", and the sections built from rows show rows. What the owner saw as
    /// "everything unavailable" fails here.
    func testDataTabEverySectionLoads() {
        let flow = "Flow · Data tab with history"
        launch()
        tab("Data")
        // Summary is the section the tab opens on; Records sit at the bottom of Trends.
        // `rows`: identifier prefixes that must show; `either`: one of these must show instead
        // (the summary has a verdict, or says what is waiting; Trends has its Patterns grid).
        let sections: [(chip: String, rows: [String], either: [String])] = [
            ("summary", [], ["data.summary.verdict", "data.summary.waiting"]),
            ("lastNight", ["night.row."], []), ("rhythms", [], ["data.rhythm.chart"]),
            ("trends", ["data.trend.", "data.record."], ["data.patterns.grid"]),
            ("biomarkers", ["data.biomarker."], []), ("drivers", [], [])]
        for (chip, rows, either) in sections {
            let name = "data.section." + chip
            if chip != "summary" {
                _ = tapChip("data.tab." + chip, bar: "data.chips")
            }
            guard waitUntil(20, { self.exists(name) }) else {
                step(flow, "\(chip): the section opens", false, describeScreen())
                continue
            }
            let errors = app.descendants(matching: .any).matching(identifier: "error.banner")
            let collecting = app.descendants(matching: .any).matching(identifier: "data.collecting")
            // loaded: a row shows, or (sections without rows) the spinner has gone
            _ = waitUntil(25) {
                if errors.count > 0 || collecting.count > 0 { return true }
                if !either.isEmpty { return either.contains { self.exists($0) } }
                if let r = rows.first { return self.found().contains { $0.key.hasPrefix(r) } }
                return self.app.activityIndicators.count == 0
            }
            Thread.sleep(forTimeInterval: 1.0)
            // the banner is an icon ("Warning") and its text: report the text
            let why: String = errors.count > 0
                ? errors.allElementsBoundByIndex.map(\.label).filter { $0 != "Warning" && !$0.isEmpty }
                    .joined(separator: " | ")
                : ""
            step(flow, "\(chip): no error", errors.count == 0, why)
            step(flow, "\(chip): not \"Collecting data\"", collecting.count == 0,
                 collecting.count > 0 ? collecting.firstMatch.label : "")
            if !either.isEmpty {
                var seen = either.contains { self.exists($0) }
                var n = 0
                while !seen && n < 5 {
                    scrollUp(); Thread.sleep(forTimeInterval: 0.4)
                    seen = either.contains { self.exists($0) }
                    n += 1
                }
                step(flow, "\(chip): shows \(either.joined(separator: " or "))", seen, seen ? "" : describeScreen())
            }
            for r in rows {
                var seen = found().contains { $0.key.hasPrefix(r) }
                var n = 0
                // Trends is long (patterns, every measure, the week, the month, the nights'
                // charts): its records are at the very bottom
                while !seen && n < 40 {
                    scrollUp(); Thread.sleep(forTimeInterval: 0.4)
                    seen = found().contains { $0.key.hasPrefix(r) }
                    n += 1
                }
                step(flow, "\(chip): shows its rows (\(r))", seen, seen ? "" : describeScreen())
            }
            // back to the chips at the top for the next section
            for _ in 0..<14 where !app.descendants(matching: .any)["data.chips"].isHittable {
                app.swipeDown()
            }
        }
    }

    /// Preheat, the line with its Stop, then stopped.
    func testPreheatAndStop() {
        let flow = "Flow · preheat"
        launch(localHour: 13)
        tab("Bed")
        guard app.buttons["bed.prep.warm"].waitForExistence(timeout: 25) else {
            return step(flow, "Preheat on the Bed tab", false, describeScreen())
        }
        let r0 = box.requestMark, c0 = box.commandMark
        step(flow, "Preheat +3 is tapped", tapScrolling("bed.prep.warm"))
        let on = waitCall(Call(method: "POST", path: "/bed/prep", body: ["dial": "3"]),
                          since: r0, cmdSince: c0)
        step(flow, "Preheat +3 reaches the bed", on == nil, on ?? "")
        step(flow, "a Stop button shows while it is on",
             app.buttons["bed.prep.stop"].waitForExistence(timeout: 20))
        let r1 = box.requestMark, c1 = box.commandMark
        step(flow, "Stop is tapped", tapScrolling("bed.prep.stop"))
        let off = waitCall(Call(method: "POST", path: "/bed/prep/stop"), since: r1, cmdSince: c1)
        step(flow, "Stop reaches the bed", off == nil, off ?? "")
        step(flow, "the Stop button goes", waitUntil(20) { !self.app.buttons["bed.prep.stop"].exists })
    }

    /// +/- : the dial moves at once, quick taps go as one request, the bed takes it.
    func testDialTaps() {
        let flow = "Flow · dial +/-"
        launch(localHour: 13)
        tab("Bed")
        let plus = app.buttons["dial.plus"], minus = app.buttons["dial.minus"]
        guard plus.waitForExistence(timeout: 20) else { return step(flow, "dial on Bed", false) }
        _ = waitUntil(15) { plus.isEnabled }
        let r0 = box.requestMark, c0 = box.commandMark
        plus.doubleTap()      // two taps 0.1 s apart (two .tap() calls take a second each)
        // The line under the buttons: "+2 · Sending…" for 0.7 s, "Sending…", "Sent", then
        // "Bed applied ✓". On a slow simulator the first look can come after the first ones:
        // any of them within 1.5 s shows the taps were taken at once; the request check below
        // says whether they went as one +2.
        let line = app.staticTexts.matching(NSPredicate(
            format: "label CONTAINS %@ OR label == %@ OR label CONTAINS %@", "Sending", "Sent", "applied")).firstMatch
        let shows = waitUntil(1.5) { line.exists }
        step(flow, "two quick taps show at once", shows, shows ? "" : describeScreen())
        let applied = app.staticTexts.matching(NSPredicate(format: "label CONTAINS %@", "Bed applied")).firstMatch
        let confirmed = waitUntil(12) { applied.exists }
        step(flow, "the line ends on \"Bed applied ✓\"", confirmed, confirmed ? "" : dialLine() + " | " + describeScreen())
        Thread.sleep(forTimeInterval: 3)
        let n = nudges(since: r0)
        step(flow, "two quick taps go as one request", n.count == 1,
             n.map { "\($0.line) \($0.body ?? "")" }.joined(separator: "; "))
        let daemon = waitCall(Catalog.nudge, since: r0, cmdSince: c0)
        step(flow, "the bed's daemon applies it", daemon == nil, daemon ?? "")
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

    /// A dial change shows the held temperature: "Setting 84°F…", then "Holding 84°F until
    /// 11:40 pm" (the box's `app_hold`: the dial does not snap back, the line says what the bed
    /// is doing). The simulated bed's daemon is the real one, so the box reports it.
    func testDialChangeShowsTheHoldingLine() {
        let flow = "Flow · held temperature"
        box.scenario("idle")
        box.settle()
        launch(localHour: 13)
        tab("Bed")
        let plus = app.buttons["dial.plus"]
        guard plus.waitForExistence(timeout: 20) else { return step(flow, "dial on Bed", false) }
        _ = waitUntil(15) { plus.isEnabled }
        plus.tap()
        let owner = app.descendants(matching: .any).matching(identifier: "bed.owner").firstMatch
        let words = ["Holding", "Setting", "On its way", "isn't taking it yet"]
        let shown = waitUntil(40) {
            owner.exists && words.contains { owner.label.contains($0) }
        }
        step(flow, "the line says what the bed is doing with it", shown,
             "owner line: \(owner.exists ? owner.label : "(none)"); " + dialLine())
        // the dial stays where it was taken: no "didn't take that", no Retry
        Thread.sleep(forTimeInterval: 15)
        let notTaken = app.staticTexts.matching(NSPredicate(format: "label CONTAINS %@", "didn't take that")).firstMatch
        step(flow, "the dial does not snap back after 12 s", !notTaken.exists, dialLine())
        // the simulated Pod's water level moves slowly (or not at all): "On its way to … · held
        // until …" is as good as "Holding … until …" there; both name the end of the window
        let held = waitUntil(30) {
            owner.exists && owner.label.contains("until")
                && (owner.label.contains("Holding") || owner.label.contains("On its way"))
        }
        let state = (box.status()["app_hold"] as? [String: Any])?["state"] as? String ?? "none"
        step(flow, "it ends on a line with the end of the window (box app_hold: \(state))", held,
             "owner line: \(owner.exists ? owner.label : "(none)")")
    }

    /// Split sides: the switch is on the Bed tab; turned on, it asks which side you sleep on,
    /// the other side's temperature is stored on the box, and the state is said in words (the
    /// simulated bed has one side, so the other side waits for its own profile).
    func testSplitSidesStoresTheOtherSidesTemperature() {
        let flow = "Flow · split sides"
        launch(localHour: 13)
        tab("Bed")
        guard app.buttons["dial.plus"].waitForExistence(timeout: 20) else {
            return step(flow, "Bed opens", false, describeScreen())
        }
        let r0 = box.requestMark, c0 = box.commandMark
        guard tapScrolling("sides.split") else {
            return step(flow, "the Split sides switch is on the Bed tab", false, describeScreen())
        }
        step(flow, "the Split sides switch is on the Bed tab", true)
        let split = app.switches["sides.split"]
        step(flow, "Split sides shows on at once", waitUntil(2) { (split.value as? String) == "1" })
        let put = waitCall(Call(method: "PUT", path: "/bed/sides", command: "set_sides", body: ["split": "*"]),
                           since: r0, cmdSince: c0)
        step(flow, "turning it on reaches the box", put == nil, put ?? "")
        step(flow, "the box stored split on", box.waitSides { ($0["split"] as? Bool) == true }, "\(box.sides())")
        // the side you sleep on is asked, never guessed
        let left = app.buttons["sides.side.left"]
        step(flow, "it asks which side you sleep on", left.waitForExistence(timeout: 10), describeScreen())
        left.tap()
        step(flow, "the box stored left as yours", box.waitSides { ($0["chosen_side"] as? String) == "left" },
             "\(box.sides())")
        // the other side's temperature, on the dial's own steps
        _ = scrollTo("sides.on", swipes: 8)
        scrollUp()
        let before = (box.sides()["temp_f"] as? Double) ?? 0
        let stepper = app.steppers["sides.temp"]
        guard stepper.waitForExistence(timeout: 10) else {
            return step(flow, "the other side has a temperature control", false, describeScreen())
        }
        let warmer = before < 100
        stepper.buttons.element(boundBy: warmer ? 1 : 0).tap()
        let stored = box.waitSides { s in
            guard let t = s["temp_f"] as? Double else { return false }
            return warmer ? t > before + 0.5 : t < before - 0.5
        }
        step(flow, "the box stored the other side's new temperature", stored,
             "was \(before), now \((box.sides()["temp_f"] as? Double) ?? -1)")
        let state = app.descendants(matching: .any).matching(identifier: "sides.state").firstMatch
        step(flow, "the card says in words what that side is doing",
             state.exists && state.label.trimmingCharacters(in: .whitespaces).count > 10,
             state.exists ? state.label : describeScreen())
        // put it back: the other tests share this bed
        if tapScrolling("sides.split") {
            step(flow, "Split off again: the box follows", box.waitSides { ($0["split"] as? Bool) == false })
        }
    }

    /// One Eight Sleep account on both sides: the card says so and how to fix it, and offers no
    /// temperature that would go nowhere (2026-12-26).
    func testSplitSidesSaysWhatToSetUpFirst() {
        box.scenario("sides_setup")
        launch(localHour: 13)
        tab("Bed")
        XCTAssertTrue(app.buttons["dial.plus"].waitForExistence(timeout: 20), describeScreen())
        XCTAssertTrue(tapScrolling("sides.split"), describeScreen())
        XCTAssertTrue(app.staticTexts["sides.setup"].waitForExistence(timeout: 10), describeScreen())
        XCTAssertFalse(app.steppers["sides.temp"].exists, "a temperature that can't be sent")
        XCTAssertFalse(app.switches["sides.on"].exists)
        // put it back: the other tests share this bed
        _ = tapScrolling("sides.split")
        XCTAssertTrue(box.waitSides { ($0["split"] as? Bool) == false }, "\(box.sides())")
    }

    /// An alarm made in the Eight Sleep app (this app set none): the alarm sheet turns it off.
    func testAlarmFromTheEightSleepAppTurnsOff() {
        let flow = "Flow · another app's alarm"
        box.scenario("foreign_alarm")
        launch(localHour: 13)
        tab("Bed")
        let row = app.buttons["home.alarmCard"]
        step(flow, "the Alarm row says where it is from",
             waitUntil(25) { row.exists && row.label.contains("Eight Sleep") }, row.exists ? row.label : "")
        tapScrolling("home.alarmCard", opened: { self.app.navigationBars["Alarm"].exists })
        let off = app.buttons["alarm.turnOff"]
        guard off.waitForExistence(timeout: 15) else {
            return step(flow, "the sheet offers to turn it off", false, describeScreen())
        }
        let r0 = box.requestMark, c0 = box.commandMark
        off.tap()
        let sent = waitCall(Call(method: "DELETE", path: "/tonight/wake", command: "clear_wake"),
                            since: r0, cmdSince: c0)
        step(flow, "Turn off tonight's alarm reaches the bed", sent == nil, sent ?? "")
        step(flow, "the Alarm row says it is off",
             waitUntil(25) { row.exists && row.label.contains("Alarm off tonight") },
             row.exists ? row.label : "")
    }

    /// The bed buzzing for an alarm this app never set: Alarm off is there and works.
    func testAlarmOffWithNothingArmed() {
        let flow = "Flow · buzzing, nothing armed"
        box.scenario("foreign_ringing")
        launch(localHour: 13)
        tab("Bed")
        let off = app.buttons["alarm.off"]
        guard off.waitForExistence(timeout: 25) else {
            return step(flow, "Bed shows Alarm off", false, describeScreen())
        }
        step(flow, "Bed shows Alarm off", true)
        let r0 = box.requestMark, c0 = box.commandMark
        off.tap()
        let sent = waitCall(Call(method: "POST", path: "/tonight/alarm-off", command: "alarm_off"),
                            since: r0, cmdSince: c0)
        step(flow, "Alarm off reaches the bed", sent == nil, sent ?? "")
        step(flow, "the alarm card goes away", waitUntil(20) { !off.exists })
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
        tab("Bed")
        let snooze = app.buttons["alarm.snooze"]
        guard snooze.waitForExistence(timeout: 20) else {
            return step(flow, "Bed shows the alarm controls while it rings", false)
        }
        step(flow, "Bed shows the alarm controls while it rings", true)
        step(flow, "it says it's time to get up", app.staticTexts["Time to get up"].exists)
        snooze.tap()
        let snoozed = box.waitStatus(timeout: 15) { s in
            ((s["wake_alert"] as? [String: Any])?["snoozed_until"] as? String) != nil
        }
        step(flow, "Snooze: the bed is snoozed", snoozed)
        let says = waitUntil(12) {
            app.staticTexts.matching(NSPredicate(format: "label BEGINSWITH 'Snoozed until'")).firstMatch.exists
        }
        step(flow, "Snooze: Bed says until when", says, says ? "" : describeScreen()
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
        // "Alarm off, keep sleeping": the night goes on, and with the next status Bed goes back
        // to the black night screen. Let it (the alarm card's own "I'm awake" disappears under a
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
        step(flow, "I'm awake: Bed offers the morning light off",
             app.buttons["morning.lightsOff"].waitForExistence(timeout: 15))
        step(flow, "no crash through the whole wake-up", app.state == .runningForeground)
    }

    /// The dial's accessibility element ("Bed temperature", value "dial +3.0" or "off").
    private var dial: XCUIElement {
        app.descendants(matching: .any)
            .matching(NSPredicate(format: "label == %@", "Bed temperature")).firstMatch
    }

    /// The dial and the line under it, for a failure's detail: was it refused, or still on its way?
    private func dialLine() -> String {
        let value = dial.exists ? ((dial.value as? String) ?? "?") : "no dial"
        let words = ["Sending", "Sent", "applied", "reach", "take", "Retry"]
        let lines = app.staticTexts.allElementsBoundByIndex.prefix(60).map(\.label)
            .filter { (l: String) in words.contains { l.contains($0) } }
        return "dial \(value); line: " + (lines.isEmpty ? "(none)" : lines.joined(separator: " / "))
    }

    private func openControl() -> Bool {
        tapScrolling("bed.control")
        return app.navigationBars["Control"].waitForExistence(timeout: 10)
    }

    private func closeControl() {
        let done = app.buttons["Done"]
        if done.exists { done.tap() }
        _ = waitUntil(5) { !self.app.navigationBars["Control"].exists }
    }

    /// Auto / Manual / View and power, in Bed's Control sheet: the control shows the choice at
    /// once, its line confirms it, the bed follows, the Bed tab follows.
    func testModeAndPower() {
        let flow = "Flow · who controls the bed"
        launch()
        tab("Bed")
        guard app.buttons["dial.plus"].waitForExistence(timeout: 20), openControl() else {
            return step(flow, "Control opens from the Bed tab", false, describeScreen())
        }
        step(flow, "Control opens from the Bed tab", true)
        let manual = app.buttons["Manual"]
        _ = manual.waitForExistence(timeout: 10)
        manual.tap()
        step(flow, "Manual is selected at once", waitUntil(1.0) { manual.isSelected })
        step(flow, "the bed goes Manual", box.waitStatus(timeout: 15) { ($0["mode"] as? String) == "manual" })
        let applied = app.staticTexts.matching(NSPredicate(format: "label CONTAINS %@", "Bed applied")).firstMatch
        step(flow, "its line says \"Bed applied ✓\"", waitUntil(12) { applied.exists },
             applied.exists ? "" : describeScreen())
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
        closeControl()
        let plus = app.buttons["dial.plus"]
        step(flow, "View: Bed's Colder / Hotter are off", plus.waitForExistence(timeout: 10) && waitUntil(8) { !plus.isEnabled })
        guard openControl() else { return step(flow, "Control opens again", false, describeScreen()) }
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
        closeControl()
        step(flow, "Bed shows Off", waitUntil(10) { (self.dial.value as? String) == "off" },
             "dial value \((dial.value as? String) ?? "?")")
        step(flow, "Off: Colder / Hotter are off", waitUntil(5) { !plus.isEnabled })
        guard openControl() else { return step(flow, "Control opens a third time", false, describeScreen()) }
        power.coordinate(withNormalizedOffset: CGVector(dx: 0.93, dy: 0.5)).tap()
        step(flow, "the bed turns back on", box.waitStatus(timeout: 15) { ($0["power_on"] as? Bool) == true })
    }

    /// The insight feed: "Why?" opens, the ✕ dismisses and tells the box, the row goes.
    /// Skipped (as rows saying so) when the box has nothing in its feed.
    func testInsightFeed() {
        let flow = "Flow · insight feed"
        launch(localHour: 13)
        tab("Bed")
        guard app.buttons["dial.plus"].waitForExistence(timeout: 20) else {
            return step(flow, "Bed opens", false, describeScreen())
        }
        let anyDismiss = app.buttons.matching(NSPredicate(format: "identifier BEGINSWITH %@", "insight.dismiss.")).firstMatch
        guard anyDismiss.waitForExistence(timeout: 15) else {
            return record(flow, "(feed)", nil, "SKIP", "the box's feed is empty or it has none")
        }
        let id = String(anyDismiss.identifier.dropFirst("insight.dismiss.".count))
        let why = app.buttons["insight.why." + id]
        if why.exists {
            _ = scrollTo("insight.why." + id)
            why.tap()
            step(flow, "Why? opens the reason", waitUntil(3) { why.label == "Hide why" }, "label \(why.label)")
        }
        let r0 = box.requestMark
        guard let x = scrollTo("insight.dismiss." + id) else {
            return step(flow, "the ✕ is on screen", false, describeScreen())
        }
        tap(x)
        let week = app.buttons["Hide for a week"]
        guard week.waitForExistence(timeout: 5) else {
            return step(flow, "✕ offers tomorrow / a week / for good", false, describeScreen())
        }
        step(flow, "✕ offers tomorrow / a week / for good", app.buttons["Don't show this again"].exists)
        week.tap()
        var sent: [String: Any] = [:]
        let arrived = waitUntil(8) {
            if let r = self.box.requests(since: r0).first(where: {
                $0.method == "POST" && $0.path.hasPrefix("/insights/feed/") && $0.path.hasSuffix("/dismiss")
            }) {
                sent = r.body as? [String: Any] ?? [:]
                return r.status < 400
            }
            return false
        }
        step(flow, "the box is told, with a week's snooze", arrived && "\(sent["snooze_days"] ?? "")" == "7", "\(sent)")
        step(flow, "the row goes", waitUntil(5) { !self.app.buttons["insight.dismiss." + id].exists })
        Thread.sleep(forTimeInterval: 1)
        step(flow, "no crash", app.state == .runningForeground)
    }

    /// The morning check-in: every answer reaches the box.
    /// Last night's bed: the row's one line, then alerts and one card per asked temperature.
    func testBedReportShowsEachAsk() {
        // the sample night with a missed ask, not what the tests before this one asked for
        box.scenario("bed_report")
        launch(localHour: 7.5)
        tab("Bed")
        let row = app.buttons["more.bedReport"]
        XCTAssertTrue(row.waitForExistence(timeout: 25), describeScreen())
        XCTAssertTrue(tapScrolling("more.bedReport", opened: { [unowned self] in
            self.app.navigationBars["Last night's bed"].exists
        }), describeScreen())
        XCTAssertTrue(app.staticTexts["bedReport.summary"].waitForExistence(timeout: 15), describeScreen())
        let missed = app.descendants(matching: .any)
            .matching(NSPredicate(format: "label CONTAINS %@", "Missed")).firstMatch
        XCTAssertTrue(missed.exists, describeScreen())
    }

    /// Control's "Never warmer than": switched off, the box is told and the value goes.
    func testAutoLimitSwitch() {
        launch(localHour: 13)
        tab("Bed")
        XCTAssertTrue(tapScrolling("bed.control", opened: { [unowned self] in
            self.app.navigationBars["Control"].exists
        }), describeScreen())
        let toggle = app.switches["control.autoMax"]
        XCTAssertTrue(toggle.waitForExistence(timeout: 15), describeScreen())
        // under Power: the half-height sheet is pulled up to it
        XCTAssertNotNil(scrollTo("control.autoMax"), describeScreen())
        let mark = box.requestMark
        // a switch flips on its knob, at the row's right end
        toggle.coordinate(withNormalizedOffset: CGVector(dx: 0.93, dy: 0.5)).tap()
        XCTAssertTrue(waitUntil(10) {
            box.requests(since: mark).contains { $0.path == "/settings" && $0.status < 400 }
        }, describeScreen())
        XCTAssertTrue(waitUntil(10) {
            ((box.status()["auto_limit"] as? [String: Any])?["on"] as? Bool) == false
        }, "the box shows the limit off")
    }

    /// Control's second limit, "Toward morning": one step up reaches the box and is shown.
    func testMorningLimitStepper() {
        launch(localHour: 13)
        tab("Bed")
        XCTAssertTrue(tapScrolling("bed.control", opened: { [unowned self] in
            self.app.navigationBars["Control"].exists
        }), describeScreen())
        // `scrollTo` calls every stepper's button "Stepper:Increment": this one by its element
        XCTAssertNotNil(scrollTo("control.autoMax"), describeScreen())
        let plus = app.steppers["control.morningMax"].buttons.element(boundBy: 1)
        XCTAssertTrue(plus.waitForExistence(timeout: 10), describeScreen())
        for _ in 0..<6 where !plus.isHittable { scrollUp() }
        waitQuiet()
        XCTAssertTrue(plus.isHittable, describeScreen())
        let before = (box.status()["auto_limit"] as? [String: Any])?["morning_max_f"] as? Double ?? 0
        XCTAssertGreaterThan(before, 0, "the box has a morning limit")
        plus.tap()
        XCTAssertTrue(waitUntil(10) {
            let now = (box.status()["auto_limit"] as? [String: Any])?["morning_max_f"] as? Double ?? 0
            return now == before + 1
        }, "one degree more on the box")
    }

    /// Switched off while the bed does not answer: the screen does not claim it is off.
    func testAnUnconfirmedSwitchOffIsSaid() {
        box.scenario("off_pending")
        box.settle()
        launch(localHour: 13)
        tab("Bed")
        let line = app.descendants(matching: .any)
            .matching(NSPredicate(format: "label CONTAINS %@", "Switching off")).firstMatch
        XCTAssertTrue(line.waitForExistence(timeout: 25), describeScreen())
    }

    /// The night screen's "I was awake": one tap reaches the bed and the night goes on.
    func testIWasAwakeIsOneTap() {
        box.scenario("night")
        box.settle()
        launch()
        tab("Bed")
        let button = app.buttons["night.wasAwake"]
        XCTAssertTrue(button.waitForExistence(timeout: 25), describeScreen())
        let mark = box.requestMark
        button.tap()
        XCTAssertTrue(waitUntil(10) {
            box.requests(since: mark).contains { $0.path == "/night/awake" && $0.status < 300 }
        }, describeScreen())
        XCTAssertFalse(box.requests(since: mark).contains { $0.path == "/tonight/wake-up" })
        XCTAssertTrue(app.buttons["night.plus"].exists, "still on the night screen")
    }

    func testCheckin() {
        let flow = "Flow · morning check-in"
        box.scenario("checkin_due")
        launch(localHour: 7.5)
        tab("Bed")
        // the check-in is one row away: "Morning check-in · due" at the top of More
        _ = app.buttons["more.checkin"].waitForExistence(timeout: 25)
        tapScrolling("more.checkin")
        guard app.buttons["checkin.rested.4"].waitForExistence(timeout: 10) else {
            return step(flow, "the check-in opens from the Bed tab in the morning", false, describeScreen())
        }
        step(flow, "the check-in opens from the Bed tab in the morning", true)
        let save = app.buttons["checkin.save"]
        step(flow, "Save waits for \"rested\"", save.exists && !save.isEnabled)
        let bed = app.buttons["checkin.bed.right"]
        if bed.waitForExistence(timeout: 10) {
            let c0 = box.requestMark
            bed.tap()
            step(flow, "the bed question is first and saves on the tap", waitUntil(10) {
                box.requests(since: c0).contains { $0.path == "/checkin/comfort" && $0.status < 400 }
            })
        } else {
            step(flow, "the bed question is first", false, describeScreen())
        }
        for id in ["checkin.rested.4", "checkin.groggy.A bit", "checkin.wakes.1", "checkin.onset.normal",
                   "checkin.factor.stress"] {
            let b = app.buttons[id]
            if !b.isHittable { scrollUp() }
            b.tap()
        }
        if !save.isHittable { scrollUp() }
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
