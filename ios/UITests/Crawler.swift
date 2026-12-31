import XCTest

/// Presses every button, switch and link a screen shows, one at a time, and checks each press:
/// the app is still running, every request it sent was accepted by the box, and what the
/// catalog says it is for happened (the request arrived, the daemon applied the command, the
/// screen opened). One result row per button goes to the box (`results.jsonl`), which CI turns
/// into the pass/fail list.
class CrawlTestCase: XCTestCase {
    let box = FakeBox.shared
    /// Tests that need more than the default 540 s (by test method name).
    static let longTests: [String: TimeInterval] = ["testHomeAlarmRinging": 900]

    var app: XCUIApplication!
    var rows: [[String: Any]] = []
    var platform: String { "iPhone" }
    var table: [String: Intent] { Catalog.phone }
    private var testMark = 0

    override func setUpWithError() throws {
        continueAfterFailure = true
        // XCTest reads the allowance before the test body runs: a longer one set inside a test
        // never applies (testHomeAlarmRinging was stopped at 610 s, 2026-12-16). Set it here.
        executionTimeAllowance = Self.longTests.first { name.contains($0.key) }?.value ?? 540
        try XCTSkipUnless(box.reachable, "the simulated box isn't running (ios/scripts/fake_box.py)")
        app = XCUIApplication()
        addUIInterruptionMonitor(withDescription: "permissions") { alert in
            for b in ["Allow", "Allow While Using App", "Allow Once", "OK", "Continue",
                      "Don’t Allow", "Don't Allow"] where alert.buttons[b].exists {
                alert.buttons[b].tap()
                return true
            }
            return false
        }
        box.scenario("clear")
        box.scenario("idle")
        if !box.settle() {
            let h = box.send("GET", "/__test__/health") as? [String: Any] ?? [:]
            record("(simulated box)", "daemon", nil, "FAIL",
                   "commands stayed pending: the box's daemon isn't applying them (\(h))")
        }
        testMark = box.requestMark
    }

    override func tearDownWithError() throws {
        // everything the app asked for during this test, the polling included
        var bad: [String: Int] = [:]
        for r in box.requests(since: testMark) where r.status >= 400 { bad[r.line, default: 0] += 1 }
        for (line, n) in bad.sorted(by: { $0.key < $1.key }) {
            record("(background)", line, nil, "FAIL", "refused \(n)× during this test")
        }
        box.report(rows)
        let fails = rows.filter { ($0["result"] as? String) == "FAIL" }
        if !fails.isEmpty {
            XCTFail("\(fails.count) failed: " + fails.map {
                "\($0["screen"] ?? "")/\($0["button"] ?? ""): \($0["detail"] ?? "")"
            }.joined(separator: " | "))
        }
        if app?.state != .notRunning { app?.terminate() }
    }

    /// The simulated bed rings again (the alarm a minute from now; it rings on the minute).
    func ringAgain() {
        box.scenario("ringing")
        _ = box.waitStatus(timeout: 130) { s in
            ((s["wake_alert"] as? [String: Any])?["ringing"] as? Bool) == true
        }
    }

    // MARK: launching

    func launch(localHour: Double? = nil, boxURL: String? = nil, extra: [String: String] = [:]) {
        if app.state != .notRunning { app.terminate() }
        var env = ["SLEEPCTL_UITEST_BOX": boxURL ?? box.base]
        if let h = localHour { env["TZ"] = Self.zone(localHour: h) }
        for (k, v) in extra { env[k] = v }
        app.launchEnvironment = env
        app.launch()
        _ = app.wait(for: .runningForeground, timeout: 20)
    }

    /// A fixed-offset time zone where it is about `h` o'clock now (morning, bedtime, ...).
    static func zone(localHour h: Double) -> String {
        var cal = Calendar(identifier: .gregorian)
        cal.timeZone = TimeZone(identifier: "UTC")!
        let now = Date()
        let utc = Double(cal.component(.hour, from: now)) + Double(cal.component(.minute, from: now)) / 60
        var off = Int((h - utc).rounded())
        off = ((off + 12) % 24 + 24) % 24 - 12
        if off == 0 { return "UTC" }
        return off > 0 ? "Etc/GMT-\(off)" : "Etc/GMT+\(-off)"   // the Etc/ sign is reversed
    }

    /// The tab the test is on: `backTo` returns to it when a button switched tabs (an insight's
    /// "see the trend" opens Data).
    private(set) var crawlTab: String?
    /// Whether the screen being crawled is showing (`tapScrolling`).
    private var crawlHere: (() -> Bool)?

    /// Goes to a tab: Bed, Data, Today, Settings. The app opens on Bed, and during a night Bed
    /// is the black night screen with no tab bar: then there is nothing to tap.
    func tab(_ name: String) {
        crawlTab = name
        let b = app.tabBars.buttons[name]
        let night = app.buttons["night.plus"]
        _ = waitUntil(15) { b.exists || (name == "Bed" && night.exists) }
        // already there (a tap on a tab bar that the night screen is about to hide is lost).
        // Read the tab through a snapshot, which throws instead of failing the test: the night
        // screen can hide the tab bar between `exists` and `isSelected` (testCantSleep, 2026-12-18).
        if name == "Bed" {
            if night.exists { return }
            guard let snap = try? b.snapshot(), !snap.isSelected else { return }
        }
        if b.exists { b.tap() }
    }

    func waitUntil(_ seconds: TimeInterval, _ cond: () -> Bool) -> Bool {
        let end = Date().addingTimeInterval(seconds)
        while Date() < end {
            if cond() { return true }
            Thread.sleep(forTimeInterval: 0.3)
        }
        return cond()
    }

    func exists(_ idOrTitle: String) -> Bool {
        #if os(watchOS)
        if app.staticTexts[idOrTitle].exists { return true }   // a title on the Watch
        #endif
        return app.navigationBars[idOrTitle].exists
            || app.descendants(matching: .any).matching(identifier: idOrTitle).firstMatch.exists
    }

    // MARK: what is on screen (one snapshot: fast)

    struct Found {
        let key: String
        let label: String
        let type: XCUIElement.ElementType
        let frame: CGRect
        let enabled: Bool
        let inBar: Bool
        var selected = false
        var element: XCUIElement? = nil
    }

    #if os(iOS)
    func found() -> [Found] {
        guard let snap = try? app.snapshot() else { return [] }
        let screen = snap.frame
        var tabTop = screen.maxY
        func findTab(_ s: XCUIElementSnapshot) {
            if s.elementType == .tabBar { tabTop = min(tabTop, s.frame.minY) }
            for c in s.children { findTab(c) }
        }
        findTab(snap)
        var out: [Found] = []
        var seen = Set<String>()
        func walk(_ s: XCUIElementSnapshot, bar: Bool, stepper: Bool) {
            let t = s.elementType
            if t == .tabBar || t == .keyboard || t == .statusBar { return }
            let inBar = bar || t == .navigationBar || t == .toolbar
            let inStepper = stepper || t == .stepper
            if t == .button || t == .switch || t == .link {
                var key = s.identifier.isEmpty ? s.label : s.identifier
                if inStepper && t == .button {
                    // "5 minutes, Increment": the value is part of the label
                    key = "Stepper:" + (s.label.hasSuffix("Increment") ? "Increment"
                                        : s.label.hasSuffix("Decrement") ? "Decrement" : s.label)
                } else if s.identifier.isEmpty, let r = s.label.range(of: ", "),
                          Catalog.intent(String(s.label[..<r.lowerBound]), in: table)?.menu == true {
                    key = String(s.label[..<r.lowerBound])     // "Smart window, 30 min"
                }
                let f = s.frame
                // clear of the tab bar by a margin: iOS 26's floating tab bar (and its edge
                // effect) covers more than its frame, so a tap just above it can land on it
                // and clear of the status bar: a tap on a row scrolled under the clock goes to the
                // clock ("Split sides" tapped at y 51 stayed on, 2026-12-25)
                let top: CGFloat = inBar ? 1 : Self.statusBarHeight
                let visible = f.width > 1 && f.height > 1 && f.midY > screen.minY + top
                    && f.midY < tabTop - 24 && f.midX > 0 && f.midX < screen.maxX
                if visible && !key.isEmpty && !seen.contains(key) {
                    seen.insert(key)
                    out.append(Found(key: key, label: s.label, type: t, frame: f, enabled: s.isEnabled,
                                     inBar: inBar, selected: s.isSelected))
                }
            }
            for c in s.children { walk(c, bar: inBar, stepper: inStepper) }
        }
        walk(snap, bar: false, stepper: false)
        return out
    }

    func tap(_ f: Found) {
        // a switch flips on its knob, at the row's right end
        let x = f.type == .switch && f.frame.width > 120 ? f.frame.maxX - 30 : f.frame.midX
        app.coordinate(withNormalizedOffset: CGVector(dx: 0, dy: 0))
            .withOffset(CGVector(dx: x, dy: f.frame.midY)).tap()
    }
    #else
    /// watchOS: element queries (a small screen, a few buttons).
    func found() -> [Found] {
        var out: [Found] = []
        var seen = Set<String>()
        let screen = app.frame
        let queries: [(XCUIElementQuery, XCUIElement.ElementType)] = [(app.buttons, .button), (app.switches, .switch)]
        for (q, t) in queries {
            for e in q.allElementsBoundByIndex where e.exists {
                let key = e.identifier.isEmpty ? e.label : e.identifier
                guard !key.isEmpty, !seen.contains(key) else { continue }
                let f = e.frame
                guard f.width > 1, f.height > 1, f.midY > screen.minY, f.midY < screen.maxY,
                      e.isHittable else { continue }
                seen.insert(key)
                out.append(Found(key: key, label: e.label, type: t, frame: f, enabled: e.isEnabled,
                                 inBar: false, selected: e.isSelected, element: e))
            }
        }
        return out
    }

    func tap(_ f: Found) { f.element?.tap() }
    #endif

    /// Not pressed by the crawler (a reason), or nil.
    func denied(_ f: Found) -> String? {
        if f.inBar && Catalog.intent(f.key, in: table) == nil { return "nav" }   // back buttons
        #if os(watchOS)
        if ["Back", "Close", "Cancel", "Done"].contains(f.label) && Catalog.intent(f.key, in: table) == nil {
            return "nav"
        }
        #endif
        if ["PopoverDismissRegion", "dismiss popup"].contains(f.key) { return "nav" }
        if f.key == "Time Picker" || f.key == "Date Picker"
            || f.key.range(of: #"^\d{1,2}:\d{2}"#, options: .regularExpression) != nil
            || f.key.range(of: #"^[A-Z][a-z]{2} \d{1,2}, \d{4}$"#, options: .regularExpression) != nil {
            return "date picker (set in the alarm test)"
        }
        return nil
    }

    /// Scrolls the page up by about half a screen. Not `app.swipeUp()`: that starts mid-screen,
    /// which on the Bed tab is the temperature control and on Data a night's timeline, both
    /// with a drag gesture of their own, so the page never moved and nothing below them could
    /// be reached (2026-12-16). This drags along the right margin, outside every card.
    func scrollUp() {
        #if os(iOS)
        let from = app.coordinate(withNormalizedOffset: CGVector(dx: 0.97, dy: 0.78))
        let to = app.coordinate(withNormalizedOffset: CGVector(dx: 0.97, dy: 0.30))
        from.press(forDuration: 0.05, thenDragTo: to)
        #else
        app.swipeUp()
        #endif
    }

    func scrollTo(_ key: String, swipes: Int = 8) -> Found? {
        for n in 0...swipes {
            if let f = found().first(where: { $0.key == key }) { return f }
            if n < swipes {
                if isAboveTheTop(key) { scrollDown() } else { scrollUp() }
                Thread.sleep(forTimeInterval: 0.4)
            }
        }
        return nil
    }

    /// The iPhone's status bar, the clock and the island (62 points on the simulators used here).
    static let statusBarHeight: CGFloat = 62

    /// Scrolled past: on the page, but under the status bar or higher.
    private func isAboveTheTop(_ key: String) -> Bool {
        #if os(iOS)
        guard let snap = try? app.snapshot() else { return false }
        let limit: CGFloat = snap.frame.minY + Self.statusBarHeight
        func above(_ s: XCUIElementSnapshot) -> Bool {
            let named: Bool = (s.identifier.isEmpty ? s.label : s.identifier) == key
            if named && s.frame.height > 1 && s.frame.midY <= limit { return true }
            return s.children.contains { above($0) }
        }
        return above(snap)
        #else
        return false
        #endif
    }

    /// The page back by about a quarter of a screen.
    private func scrollDown() {
        #if os(iOS)
        let from = app.coordinate(withNormalizedOffset: CGVector(dx: 0.97, dy: 0.40))
        let to = app.coordinate(withNormalizedOffset: CGVector(dx: 0.97, dy: 0.65))
        from.press(forDuration: 0.05, thenDragTo: to)
        #else
        app.swipeDown()
        #endif
    }

    /// A chip in a horizontal bar (the Data tab's sections): swipes the bar sideways until the
    /// chip is on screen. `tapScrolling` scrolls the page up and down, which never reaches it.
    @discardableResult
    func tapChip(_ key: String, bar: String) -> Bool {
        let chip = app.buttons[key]
        guard chip.waitForExistence(timeout: 15) else { return false }
        #if !os(iOS)
        let strip = app.scrollViews[bar]
        for _ in 0..<5 where !chip.isHittable {
            if strip.exists { strip.swipeLeft() } else { break }
            Thread.sleep(forTimeInterval: 0.4)
        }
        #endif
        #if os(iOS)
        // `swipeLeft()` on the strip did not move it (five swipes, "Biomarkers" still off the
        // right edge, 2026-12-17): drag along the row of chips itself, as a finger would.
        let y: CGFloat = chip.frame.midY
        let w: CGFloat = app.frame.width
        for _ in 0..<5 where !chip.isHittable && y > 0 {
            let from = app.coordinate(withNormalizedOffset: CGVector(dx: 0, dy: 0))
                .withOffset(CGVector(dx: w * 0.85, dy: y))
            let to = app.coordinate(withNormalizedOffset: CGVector(dx: 0, dy: 0))
                .withOffset(CGVector(dx: w * 0.25, dy: y))
            from.press(forDuration: 0.05, thenDragTo: to)
            Thread.sleep(forTimeInterval: 0.5)
        }
        #endif
        guard chip.isHittable else { return false }
        chip.tap()
        return true
    }

    /// Waits until the screen stops changing (the same buttons at the same places for `quiet`
    /// seconds), at most `timeout`. Right after a launch the hero, the morning-light row and the
    /// insight feed arrive in turn and push the rows under them down.
    func waitQuiet(_ quiet: TimeInterval = 1.0, timeout: TimeInterval = 10) {
        #if os(iOS)
        func look() -> String { found().map { "\($0.key)@\(Int($0.frame.midY))" }.joined(separator: "|") }
        var last = look()
        var since = Date()
        let end = Date().addingTimeInterval(timeout)
        while Date() < end {
            Thread.sleep(forTimeInterval: 0.25)
            let now = look()
            if now != last {
                last = now
                since = Date()
            } else if Date().timeIntervalSince(since) >= quiet {
                return
            }
        }
        #endif
    }

    /// Scrolls to a button and taps it once it has stopped moving. Used to open a screen right
    /// after a launch: tapping a place taken from a snapshot while the screen is still filling
    /// in hit a neighbour (15 tests "didn't open" their screen, 2026-12-16).
    @discardableResult
    func tapScrolling(_ key: String, opened: (() -> Bool)? = nil) -> Bool {
        // the row a crawl opens its screen with is the last thing it taps: its screen tells
        let opened: (() -> Bool)? = opened ?? crawlHere
        waitQuiet()
        // 14 swipes to open a screen: the daily brief on top of Today left "Apple Health sync",
        // its last row, just past 8 (testHealth, 2026-12-19)
        guard scrollTo(key, swipes: 14) != nil else { return false }
        // The scroll brought new cards on screen and they fill in as their reads arrive: with
        // weeks of history the Today tab kept growing for seconds, and the row moved a row
        // down between the look and the tap ("Your experiments" opened Travel, 2026-12-17).
        // With `opened`, a tap that changed nothing is tried again from a fresh look: the
        // Today tab's "Apple Health sync" row stayed unopened after two launches
        // (2026-12-17), a tap taken by the list as the end of its scroll.
        for attempt in 0..<3 {
            waitQuiet(1.5, timeout: 12)
            if attempt > 0, let opened, opened() { return true }     // it was only slow
            guard let f = scrollTo(key, swipes: 14) else { return attempt > 0 }
            // the row moved away as it was about to be tapped: not tapped, look again
            if !tapNow(settled(f)) { continue }
            guard let opened else { return true }
            if waitUntil(8, opened) {
                // kept in the results: rows that often need a second tap are the app's fault
                if attempt > 0 { record("(second tap)", key, nil, "SKIP", "opened on tap \(attempt + 1)") }
                return true
            }
        }
        return true
    }

    /// Taps a button at its place, looked up afresh just before the tap. False if it is no
    /// longer on screen (the screen refreshed and another button took its place). Not
    /// `XCUIElement.tap()`: that left "system.advanced" unopened twice (2026-12-17).
    @discardableResult
    func tapNow(_ f: Found) -> Bool {
        #if os(iOS)
        guard let now = found().first(where: { $0.key == f.key && $0.type == f.type }) else { return false }
        tap(now)
        return true
        #else
        tap(f)
        return true
        #endif
    }

    // MARK: results

    func record(_ screen: String, _ key: String, _ intent: Intent?, _ result: String, _ detail: String,
                requests: [FakeBox.Request] = []) {
        let sent = requests.filter { !($0.method == "GET" && $0.path == "/status") }
            .map(\.detail)
        rows.append(["platform": platform, "screen": screen, "button": key,
                     "does": intent?.does ?? "(not in the catalog)", "result": result,
                     "detail": detail, "requests": Array(sent.prefix(6)),
                     "test": name, "t": Date().timeIntervalSince1970])
    }

    // MARK: checking one press

    func matches(_ r: FakeBox.Request, _ c: Call) -> Bool {
        guard r.method == c.method else { return false }
        if c.path.hasSuffix("*") {
            guard r.path.hasPrefix(String(c.path.dropLast())) else { return false }
        } else if r.path != c.path { return false }
        let body = r.body as? [String: Any] ?? [:]
        for (k, v) in c.body {
            guard let got = body[k] else { return false }
            let g = "\(got)"
            if v == "*" || g == v || (v == "false" && g == "0") || (v == "true" && g == "1") { continue }
            return false
        }
        return true
    }

    /// nil when the call arrived, was accepted and (if it queues one) its command was applied.
    func waitCall(_ c: Call, since: Int, cmdSince: Int) -> String? {
        var hit: FakeBox.Request?
        // The watchOS simulator's first requests are slow (its network comes up late): the
        // same Watch taps failed at 8 s on the code from before 2026-12-15 as after it.
        _ = waitUntil(platform == "Apple Watch" ? 20 : 8) {
            hit = box.requests(since: since).first { matches($0, c) }
            return hit != nil
        }
        guard let h = hit else {
            return "no \(c.method) \(c.path)\(c.body.isEmpty ? "" : " \(c.body)") arrived"
        }
        if h.status >= 400 { return "refused: \(h.line)" }
        guard let cmd = c.command else { return nil }
        var outcome: String?
        _ = waitUntil(15) {
            let cs = box.commands(since: cmdSince).filter { ($0["type"] as? String) == cmd }
            if let x = cs.first(where: { ($0["status"] as? String) != "pending" }) {
                outcome = x["status"] as? String ?? "?"
            }
            return outcome != nil
        }
        guard let o = outcome else { return "the bed's daemon never applied \(cmd)" }
        return o == "applied" ? nil : "the bed's daemon marked \(cmd) \(o)"
    }

    /// After a press: alive, accepted, intended job done. Returns false if the app crashed.
    @discardableResult
    func verify(_ screen: String, _ key: String, _ intent: Intent?, since req0: Int, cmdSince cmd0: Int,
                extra: String = "") -> Bool {
        Thread.sleep(forTimeInterval: 0.6)
        let state = app.state
        if state == .notRunning || state == .unknown {
            record(screen, key, intent, "FAIL", "the app crashed on this tap",
                   requests: box.requests(since: req0))
            return false
        }
        var notes: [String] = extra.isEmpty ? [] : [extra]
        var ok = true
        if offline, let i = intent, !i.calls.isEmpty {
            notes.append("box offline on purpose: nothing could arrive; the app stayed up")
        } else if let i = intent {
            if i.leavesApp { _ = waitUntil(2.5) { app.state != .runningForeground } }
            for c in i.calls {
                if let miss = waitCall(c, since: req0, cmdSince: cmd0) {
                    ok = false
                    notes.append(miss)
                    if miss.hasPrefix("no ") { notes.append(describeScreen()) }
                }
            }
            if let o = i.opens, !waitUntil(6, { exists(o) }) {
                ok = false
                notes.append("did not open \(o)")
                notes.append(describeScreen())
            }
            if i.leavesApp && app.state == .runningForeground { notes.append("stayed in the app") }
        }
        let reqs = box.requests(since: req0)
        let bad = reqs.filter { $0.status >= 400 }
        if !bad.isEmpty { ok = false; notes.append("refused: " + bad.map(\.line).joined(separator: "; ")) }
        if intent == nil { notes.append("not in the catalog: pressed, nothing broke") }
        record(screen, key, intent, ok ? "PASS" : "FAIL", notes.joined(separator: "; "), requests: reqs)
        return true
    }

    /// The element where it is NOW, once it has stopped moving. The iPhone crawler taps a
    /// point, and a card arriving above (the day's plan, an alert, a check-in) moves everything
    /// under it: the tap then lands on a neighbour or on nothing ("no POST ... arrived", with
    /// only the screen's own GETs sent). Waits for two looks 0.25 s apart to agree.
    func settled(_ f: Found) -> Found {
        #if os(iOS)
        var last = f
        for _ in 0..<6 {
            Thread.sleep(forTimeInterval: 0.25)
            guard let now = found().first(where: { $0.key == f.key && $0.type == f.type }) else { return last }
            // under half a point: a list still gliding takes the tap as "stop" (a notification
            // switch pressed right after a scroll sent nothing, 2026-12-31)
            if abs(now.frame.midY - last.frame.midY) < 0.5 && abs(now.frame.midX - last.frame.midX) < 0.5 {
                return now
            }
            last = now
        }
        return last
        #else
        return f
        #endif
    }

    /// Taps a button and checks it; a confirmation it raises has its buttons pressed too.
    @discardableResult
    func press(_ seen: Found, screen: String) -> Bool {
        let f = settled(seen)
        let intent = Catalog.intent(f.key, in: table)
        // what a menu adds to the screen is told from what was there
        let before: Set<String> = intent?.menu == true ? Set(found().map(\.key)) : []
        let req0 = box.requestMark, cmd0 = box.commandMark
        if intent?.opens != nil {
            // The Bed tab's main button changes as the morning's reads arrive (check-in, then
            // last night, then today's plan). A tap at the old button's place pressed its
            // replacement: "hero.lastNight did not open screen.nightDetail" (2026-12-17).
            if !tapNow(f) {
                record(screen, f.key, intent, "SKIP", "gone before it could be pressed (the screen refreshed)")
                return true
            }
        } else {
            tap(f)
        }
        #if os(iOS)
        if intent?.dialog == true {
            let sheet = app.sheets.firstMatch.exists ? app.sheets.firstMatch : app.alerts.firstMatch
            guard app.sheets.firstMatch.waitForExistence(timeout: 4) || app.alerts.firstMatch.exists else {
                record(screen, f.key, intent, "FAIL", "no confirmation appeared")
                return app.state != .notRunning
            }
            let dlg = app.sheets.firstMatch.exists ? app.sheets.firstMatch : sheet
            let labels = dlg.buttons.allElementsBoundByIndex.map(\.label).filter { !$0.isEmpty }
            record(screen, f.key, intent, labels.isEmpty ? "FAIL" : "PASS",
                   "asks first: " + labels.joined(separator: " / "))
            // Cancel first, then each action, opening the question again in between
            for (n, l) in labels.sorted(by: { a, _ in a == "Cancel" }).enumerated() {
                if n > 0 {
                    guard let again = found().first(where: { $0.key == f.key }) else { break }
                    tap(again)
                    guard app.sheets.firstMatch.waitForExistence(timeout: 4)
                        || app.alerts.firstMatch.exists else { break }
                }
                let d = app.sheets.firstMatch.exists ? app.sheets.firstMatch : app.alerts.firstMatch
                let r0 = box.requestMark, c0 = box.commandMark
                d.buttons[l].firstMatch.tap()
                let k = "dialog:" + l
                if !verify(screen, k, Catalog.intent(k, in: table), since: r0, cmdSince: c0) { return false }
            }
            return true
        }
        #endif
        if intent?.menu == true {
            // a picker's menu: choose the last option
            // (a menu that did not open left the bed's "Right" side as the last button: it was
            // pressed as the choice, 2026-12-31)
            var options: [Found] = []
            for attempt in 0..<2 {
                if attempt > 0 { _ = tapNow(settled(f)) }
                _ = waitUntil(2.5) {
                    options = found().filter {
                        !before.contains($0.key) && $0.key != f.key && $0.type == .button && $0.frame.minY > 0
                    }
                    return !options.isEmpty
                }
                if !options.isEmpty { break }
            }
            if let pick = options.last {
                tap(pick)
                return verify(screen, f.key, intent, since: req0, cmdSince: cmd0, extra: "chose \(pick.label)")
            }
        }
        return verify(screen, f.key, intent, since: req0, cmdSince: cmd0)
    }

    /// What is showing (for a screen that didn't open): titles, alerts, the first buttons.
    func describeScreen() -> String {
        var out: [String] = ["app \(app.state.rawValue)"]
        #if os(iOS)
        if let snap = try? app.snapshot() {
            func walk(_ s: XCUIElementSnapshot) {
                if out.count > 16 { return }
                switch s.elementType {
                case .navigationBar, .alert, .sheet:
                    out.append("\(s.elementType == .navigationBar ? "title" : "dialog"):\(s.identifier.isEmpty ? s.label : s.identifier)")
                case .button where !s.label.isEmpty || !s.identifier.isEmpty:
                    out.append(s.identifier.isEmpty ? s.label : s.identifier)
                default: break
                }
                for c in s.children { walk(c) }
            }
            walk(snap)
        }
        let sb = XCUIApplication(bundleIdentifier: "com.apple.springboard")
        if sb.alerts.firstMatch.exists { out.append("system alert: \(sb.alerts.firstMatch.label)") }
        #else
        for e in app.buttons.allElementsBoundByIndex.prefix(10) { out.append(e.identifier.isEmpty ? e.label : e.identifier) }
        #endif
        return "on screen: " + out.joined(separator: ", ")
    }

    // MARK: getting back to the screen

    func clearSystemAlerts() {
        #if os(iOS)
        let sb = XCUIApplication(bundleIdentifier: "com.apple.springboard")
        for _ in 0..<3 where sb.alerts.firstMatch.exists {
            let a = sb.alerts.firstMatch
            let pick = ["Allow", "Allow While Using App", "Allow Once", "OK", "Don’t Allow", "Don't Allow"]
                .first { a.buttons[$0].exists }
            if let p = pick { a.buttons[p].tap() } else { a.buttons.firstMatch.tap() }
            Thread.sleep(forTimeInterval: 0.5)
        }
        #endif
    }

    func backTo(_ here: () -> Bool, reopen: () -> Void) {
        if here() { return }
        clearSystemAlerts()
        if app.state != .runningForeground {
            app.activate()
            _ = app.wait(for: .runningForeground, timeout: 10)
            Thread.sleep(forTimeInterval: 0.8)
        }
        if here() { return }
        // a button that opened another tab: back to the test's own
        if let name = crawlTab {
            let t = app.tabBars.buttons[name]
            if t.exists && !t.isSelected {
                t.tap()
                Thread.sleep(forTimeInterval: 0.8)
                if here() { return }
            }
        }
        if app.alerts.firstMatch.exists { app.alerts.firstMatch.buttons.firstMatch.tap() }
        for b in ["Close", "Done", "Cancel", "Don’t Allow", "Don't Allow"] {
            let e = app.buttons[b].firstMatch
            if e.exists && e.isHittable {
                e.tap()
                Thread.sleep(forTimeInterval: 0.6)
                if here() { return }
            }
        }
        #if os(iOS)
        let back = app.navigationBars.buttons.element(boundBy: 0)
        if back.exists && back.isHittable {
            back.tap()
            Thread.sleep(forTimeInterval: 0.8)
            if here() { return }
        }
        app.swipeDown(velocity: .fast)
        #else
        if app.buttons["Back"].exists { app.buttons["Back"].tap() } else { app.swipeRight() }
        #endif
        Thread.sleep(forTimeInterval: 0.8)
        if here() { return }
        reopen()
    }

    // MARK: the crawl

    /// Presses everything on one screen. `open` gets there from a fresh launch; `here` says
    /// whether it is still showing.
    /// Calls are not expected to arrive (the box is unreachable on purpose).
    var offline = false
    private var lastPressed: String?

    /// `reset` puts the box back in the screen's state before each press that ends it (the alarm
    /// rings again before "I'm up", which "Alarm off" had stopped).
    func crawl(_ screen: String, budget: TimeInterval = 240, reset: (() -> Void)? = nil,
               open: () -> Void, here: @escaping () -> Bool) {
        crawlHere = here
        defer { crawlHere = nil }
        let started = Date()
        let deadline = started.addingTimeInterval(budget)
        open()
        // what is on screen first is replaced as the box answers: press what stays
        waitQuiet()
        if !waitUntil(20, here) {
            clearSystemAlerts()
            if waitUntil(5, here) {
                record(screen, "(screen)", nil, "FAIL", "a system alert covered the screen at launch")
            } else {
                // once more from the start: a tap that landed on a neighbour is the test's
                // miss, not the app's. A screen that still does not open is a failure.
                let first = describeScreen()
                open()
                if !waitUntil(20, here) {
                    record(screen, "(screen)", nil, "FAIL", "the screen didn't open; " + describeScreen())
                    return
                }
                record(screen, "(opened on the second try)", nil, "SKIP", "first try: " + first)
            }
        }
        var done = Set<String>()
        var disabled: [String: Intent?] = [:]
        var selectedOnly: [String: Intent?] = [:]
        var lastOnes: [String] = []
        var prevKeys: [String] = []
        var pressed = 0
        var outOfTime = false
        for _ in 0..<160 {
            if Date() > deadline {
                outOfTime = true
                break
            }
            if app.state == .notRunning, let k = lastPressed {
                // it quit after the last press had already been recorded: a delayed crash
                record(screen, k, Catalog.intent(k, in: table), "FAIL",
                       "the app quit a moment after this press (a delayed crash)")
                lastPressed = nil
                open()
                _ = waitUntil(20, here)
            }
            if !here() {
                backTo(here, reopen: open)
                if !waitUntil(15, here) {
                    record(screen, "(screen)", nil, "FAIL", "couldn't get back to the screen; " + describeScreen())
                    break
                }
            }
            let seen = found()
            // The alarm editor's "Smart window" picker shows its value as a button, and that
            // value can be "Auto": the same name as the Control sheet's Auto mode. It was
            // pressed as the mode and failed ("no POST /tonight/mode", 2026-12-17). It is left
            // out of `all`: skipping it only while sorting the buttons was not enough, because
            // the choice of the next button to press reads `all` too. The picker itself is
            // pressed as "Smart window".
            let inAlarmEditor: Bool = seen.contains { $0.key.hasPrefix("Smart window") }
                || app.navigationBars["Alarm"].exists
            let all: [Found] = inAlarmEditor ? seen.filter { $0.key != "Auto" } : seen
            for f in all where !done.contains(f.key) {
                let i = Catalog.intent(f.key, in: table)
                if let why = denied(f) {
                    done.insert(f.key)
                    if why != "nav" { record(screen, f.key, i, "SKIP", why) }
                } else if let s = i?.skip {
                    done.insert(f.key)
                    record(screen, f.key, i, "SKIP", s)
                } else if i?.last == true {
                    done.insert(f.key)
                    lastOnes.append(f.key)
                } else if !f.enabled {
                    disabled[f.key] = i
                } else if f.selected {
                    // already chosen (a segment): pressing it sends nothing; pressed once another is
                    selectedOnly[f.key] = i
                }
            }
            guard let next = all.first(where: { !done.contains($0.key) && $0.enabled && !$0.selected }) else {
                let keys = all.map(\.key)
                if keys == prevKeys { break }          // scrolled to the bottom
                prevKeys = keys
                scrollUp()
                Thread.sleep(forTimeInterval: 0.5)
                continue
            }
            done.insert(next.key)
            lastPressed = next.key
            disabled.removeValue(forKey: next.key)
            selectedOnly.removeValue(forKey: next.key)
            pressed += 1
            if !press(next, screen: screen) {
                open()
                _ = waitUntil(20, here)
            }
        }
        if outOfTime {
            let left = Set(found().map(\.key)).subtracting(done)
            for k in left.sorted() {
                record(screen, k, Catalog.intent(k, in: table), "SKIP", "this screen's time ran out first")
            }
        }
        // the presses that change the screen for good, each on a fresh one
        for k in lastOnes {
            // a screen whose state is reset before each (the alarm rings again) gets longer
            if Date() > deadline.addingTimeInterval(reset == nil ? 120 : 420) {
                record(screen, k, Catalog.intent(k, in: table), "SKIP", "this screen's time ran out first")
                continue
            }
            reset?()
            open()
            guard waitUntil(20, here), let f = scrollTo(k) else {
                record(screen, k, Catalog.intent(k, in: table), "SKIP", "not on the screen after reopening it")
                continue
            }
            if !f.enabled {
                record(screen, k, Catalog.intent(k, in: table), "SKIP", "disabled here")
                continue
            }
            pressed += 1
            press(f, screen: screen)
        }
        for (k, i) in disabled where !done.contains(k) {
            record(screen, k, i, "SKIP", "disabled here (needs input first)")
        }
        for (k, i) in selectedOnly where !done.contains(k) {
            record(screen, k, i, "SKIP", "already selected the whole time (nothing to send)")
        }
        record(screen, "(screen)", nil, "PASS", pressed == 0 ? "opened; nothing on it to press"
               : "pressed \(pressed) in \(Int(Date().timeIntervalSince(started))) s")
    }
}
