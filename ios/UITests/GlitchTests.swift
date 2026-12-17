import XCTest

/// "Is it glitchy?", measured on the simulator against the simulated bed (the real API and
/// daemon): how fast the app opens to a usable dial, whether a tap shows at once, whether every
/// tap of a quick burst reaches the bed during a night (the box used to drop a batch over 7 °F),
/// whether the dial ever snaps back or flickers while the app polls, and how fast tabs switch.
/// Thresholds are a person's for what the app does on its own (a tap shown within 1 s, the
/// main thread never stuck > 250 ms when left alone). Launch and tab switches are timed THROUGH
/// the test's own look at the screen on GitHub's shared Macs, which costs seconds by itself:
/// measured 8-14 s and 0.5-2.1 s on the fixed app (2026-12-15), against 126 s and 77 s with the
/// TimelineView stall. Their limits (20 s, 3 s) are set to catch that kind of regression, not
/// to time the simulator.
final class PhoneGlitchTests: CrawlTestCase {
    private let flow = "Glitch check"

    private func check(_ what: String, _ ok: Bool, _ detail: String = "") {
        record(flow, what, Intent(does: what), ok ? "PASS" : "FAIL", detail)
    }

    /// The dial's accessibility element ("Bed temperature", value "dial +3.0").
    private var dial: XCUIElement {
        app.descendants(matching: .any)
            .matching(NSPredicate(format: "label == %@", "Bed temperature")).firstMatch
    }

    private func dialNumber() -> Double? {
        guard let v = dial.value as? String else { return nil }
        let s = v.replacingOccurrences(of: "dial", with: "")
            .replacingOccurrences(of: "−", with: "-").replacingOccurrences(of: "+", with: "")
            .trimmingCharacters(in: .whitespaces)
        return Double(s)
    }

    /// The dial's value once it has held for 2 s (at most 12 s of looking), else the last read.
    private func steadyDial() -> Double? {
        var last = dialNumber()
        var since = Date()
        let end = Date().addingTimeInterval(12)
        while Date() < end {
            Thread.sleep(forTimeInterval: 0.4)
            let now = dialNumber()
            if now != last {
                last = now
                since = Date()
            } else if now != nil && Date().timeIntervalSince(since) >= 2 {
                return now
            }
        }
        return last
    }

    /// The dial as the screen shows it, for a failure's detail ("dial -1.9", "off", "no dial").
    private func dialReading() -> String {
        dial.exists ? "dial value: \((dial.value as? String) ?? "?")" : "no dial"
    }

    /// What the app measured about itself (debug builds; App/PerfProbe.swift): main-thread
    /// stalls and the views that re-rendered most. Recorded as an information row.
    private func perfRow(_ label: String) {
        Thread.sleep(forTimeInterval: 6)          // one more report from the app
        let p = box.send("GET", "/__test__/perf") as? [String: Any] ?? [:]
        let renders = (p["renders"] as? [String: Int] ?? [:]).sorted { $0.value > $1.value }
        let top = renders.prefix(12).map { "\($0.key) \($0.value)" }.joined(separator: ", ")
        let pings = p["pings"] as? Int ?? 0
        let busy = p["main_busy_ms"] as? Int ?? 0
        record(flow, "measured: \(label)", nil, "PASS",
               "main thread: \(p["stalls_over_100ms"] ?? "?") stalls >100 ms, longest \(p["max_stall_ms"] ?? "?") ms, "
               + "avg answer \(pings > 0 ? busy / pings : 0) ms over \(pings) checks | renders: \(top)")
        stuckRows(label, p)
    }

    /// Where the main thread was each time it was stuck > 0.7 s (the app samples its own stack).
    private func stuckRows(_ label: String, _ p: [String: Any]) {
        let where_ = (p["stuck_in"] as? [String: Int] ?? [:]).sorted { $0.value > $1.value }
        guard !where_.isEmpty else { return }
        record(flow, "stuck in (\(label))", nil, "PASS",
               where_.prefix(8).map { "\($0.value)× \($0.key)" }.joined(separator: " || "))
        let stacks = p["stacks"] as? [[String]] ?? []
        for (i, st) in stacks.suffix(3).enumerated() {
            record(flow, "stuck stack \(i + 1) (\(label))", nil, "PASS", st.joined(separator: " <- "))
        }
    }

    /// 20 s in which the test does not touch the app (every look at the screen walks the app's
    /// accessibility tree on its main thread): what the app's main thread does on its own.
    private func quietRow(_ label: String) {
        let t0 = Date().timeIntervalSince1970
        Thread.sleep(forTimeInterval: 26)
        let t1 = Date().timeIntervalSince1970
        let p = box.send("GET", "/__test__/perf") as? [String: Any] ?? [:]
        let w = (p["windows"] as? [[Double]] ?? []).filter { $0.count == 5 && $0[0] > t0 + 5 && $0[0] <= t1 + 1 }
        let checks = w.reduce(0) { $0 + $1[1] }, stalls = w.reduce(0) { $0 + $1[2] }
        let longest = w.map { $0[3] }.max() ?? 0, total = w.reduce(0) { $0 + $1[4] }
        let avg = checks > 0 ? total / checks : 0
        check("quiet 20 s (\(label)): the main thread answers fast on its own",
              !w.isEmpty && longest < 250 && avg < 60,
              String(format: "%d windows: %.0f stalls >100 ms, longest %.0f ms, avg %.0f ms over %.0f checks",
                     w.count, stalls, longest, avg, checks))
        if longest >= 250 { stuckRows(label, p) }
    }

    private func nudges(since: Int) -> [FakeBox.Request] {
        box.requests(since: since).filter { $0.path == "/tonight/temp/nudge" }
    }

    /// The full Bed tab during a night ("Full app" on the black night screen).
    private func openNightHome() -> Bool {
        box.scenario("night")
        box.settle()
        launch()
        tab("Bed")
        if app.buttons["Full app"].waitForExistence(timeout: 15) { app.buttons["Full app"].tap() }
        let plus = app.buttons["dial.plus"]
        return plus.waitForExistence(timeout: 20) && waitUntil(15) { plus.isEnabled }
    }

    func testOpensFast() {
        let t0 = Date()
        launch(localHour: 13)
        tab("Bed")
        let plus = app.buttons["dial.plus"]
        let ok = plus.waitForExistence(timeout: 20) && waitUntil(10) { plus.isEnabled }
        let s = Date().timeIntervalSince(t0)
        check("opens with a usable dial within 20 s (CI simulator, cold)", ok && s < 20,
              String(format: "%.1f s", s))
        perfRow("after launch")
        quietRow("Bed, day")
        tab("Data")
        quietRow("Data tab")
        tab("Today")
        quietRow("Today tab")
    }

    /// The layout never jumps: from the moment the temperature control is on screen, through
    /// the hero and the feed arriving and 20 s of polling, Hotter stays exactly where it is.
    func testTemperatureControlNeverMoves() {
        launch(localHour: 13)
        tab("Bed")
        let plus = app.buttons["dial.plus"]
        guard plus.waitForExistence(timeout: 20) else {
            return check("Bed with the temperature control", false, describeScreen())
        }
        var ys: [CGFloat] = []
        var heights: [CGFloat] = []
        let end = Date().addingTimeInterval(20)
        while Date() < end {
            let f = plus.frame
            ys.append(f.minY)
            heights.append(f.height)
            Thread.sleep(forTimeInterval: 0.5)
        }
        let moved = (ys.max() ?? 0) - (ys.min() ?? 0)
        check("Hotter does not move while the hero and the feed load (20 s)", moved < 1.5,
              String(format: "moved %.1f pt over %d looks (y %.0f … %.0f)", moved, ys.count, ys.min() ?? 0, ys.max() ?? 0))
        check("Hotter is on the first screen, no scrolling", (ys.first ?? 9999) < app.frame.height * 0.8,
              String(format: "top at %.0f of %.0f pt", ys.first ?? 0, app.frame.height))
        check("Colder / Hotter are big (at least 60 pt high)", (heights.min() ?? 0) >= 60,
              String(format: "%.0f pt", heights.min() ?? 0))
        // a tap moves the number, not the layout
        let y0 = plus.frame.minY
        plus.doubleTap()
        Thread.sleep(forTimeInterval: 4)
        check("a tap changes the number, not the layout", abs(plus.frame.minY - y0) < 1.5,
              String(format: "moved %.1f pt", abs(plus.frame.minY - y0)))
    }

    /// True night mode: two very large targets, no tab bar, and a tap is confirmed on the line.
    func testNightScreenIsBigAndBare() {
        box.scenario("night")
        box.settle()
        launch()
        tab("Bed")
        let hot = app.buttons["night.plus"], cold = app.buttons["night.minus"]
        guard hot.waitForExistence(timeout: 25) else {
            return check("the night screen shows during a night", false, describeScreen())
        }
        check("the night screen shows during a night", true)
        check("Colder and Hotter are at least 88 pt high and wide",
              min(hot.frame.height, cold.frame.height) >= 88 && min(hot.frame.width, cold.frame.width) >= 88,
              String(format: "Hotter %.0f×%.0f, Colder %.0f×%.0f", hot.frame.width, hot.frame.height,
                     cold.frame.width, cold.frame.height))
        let dataTab = app.tabBars.buttons["Data"]
        check("no tab bar on the night screen", !(dataTab.exists && dataTab.isHittable))
        check("no dial of the day screen behind it", !app.buttons["dial.plus"].exists)
        // the screen can show a beat before the first status poll lands (the buttons are
        // disabled until the bed is known to be on): wait for it, as openNightHome does
        let usable = waitUntil(15) { cold.isEnabled && hot.isEnabled }
        check("Colder and Hotter are enabled during a night", usable,
              usable ? "" : "\(dialReading()) | \(describeScreen())")
        // the step before can leave the bed at an end of the dial (testBigChangeIsNotLimited
        // runs first): a tap past the end rightly sends nothing, so tap the way there is room
        let level = dialNumber() ?? 0
        let toward = level <= -9 ? hot : cold
        let r0 = box.requestMark
        toward.tap()
        let line = app.staticTexts.matching(NSPredicate(
            format: "label CONTAINS %@ OR label == %@ OR label CONTAINS %@", "Sending", "Sent", "applied")).firstMatch
        check("a tap is confirmed on the line under the number", waitUntil(2.5) { line.exists },
              "\(dialReading()) | \(describeScreen())")
        Thread.sleep(forTimeInterval: 3)
        let n = nudges(since: r0)
        check("the tap reaches the bed", n.count == 1 && n.allSatisfy { $0.status < 300 },
              n.map { "\($0.line)" }.joined(separator: "; "))
        app.buttons["night.awake"].tap()
        let sheet = app.sheets.firstMatch
        let asked = sheet.waitForExistence(timeout: 5)
        check("\"I'm awake\" asks first", asked, asked ? "" : describeScreen())
        if asked {
            // iOS 26 can show a confirmation dialog without its Cancel button (a tap outside
            // closes it): tap Cancel when it is there, else outside, on the status text
            let cancel = sheet.buttons["Cancel"].firstMatch
            if cancel.exists && cancel.isHittable {
                cancel.tap()
            } else {
                app.coordinate(withNormalizedOffset: CGVector(dx: 0.15, dy: 0.04)).tap()
            }
        }
        check("still on the night screen after Cancel", hot.waitForExistence(timeout: 5))
    }

    /// The bug from 2026-12-14: quick taps in the night were dropped whole, the dial showed the
    /// new number for 12 s, then snapped back. Five quick Hotter taps must all land and stay.
    func testQuickTapsAtNightAllLandAndStay() {
        guard openNightHome() else { return check("night Bed (full app) with the dial", false, describeScreen()) }
        let plus = app.buttons["dial.plus"]
        // the dial can show the last known level for a moment before a fresh status replaces
        // it (2026-12-16: read -3.0, then the bed's -1.9 arrived and five taps ended on 3.1):
        // start from a value that has held for 2 s
        guard let before = steadyDial() else {
            return check("the dial's value is readable", false, describeScreen())
        }
        let steps = Double(max(1, min(5, Int((10 - before).rounded(.down)))))
        let target = before + steps
        let r0 = box.requestMark, c0 = box.commandMark
        plus.doubleTap()
        let fast = waitUntil(1.0) { (self.dialNumber() ?? before) > before + 0.5 }
        check("a tap shows on the dial within 1 s", fast,
              "before \(before), now \(dialNumber().map { "\($0)" } ?? "?")")
        var left = Int(steps) - 2
        while left >= 2 { plus.doubleTap(); left -= 2 }
        if left == 1 { plus.tap() }
        // 20 s of the dial, sampled 4× a second: it reaches the target and never falls back
        var samples: [Double] = []
        let end = Date().addingTimeInterval(20)
        while Date() < end {
            if let v = dialNumber() { samples.append(v) }
            Thread.sleep(forTimeInterval: 0.25)
        }
        let reachedAt = samples.firstIndex { abs($0 - target) <= 0.6 }
        let snapped = reachedAt.map { i in samples[i...].contains { $0 < target - 0.6 } } ?? false
        let distinct = samples.reduce(into: [Double]()) { if $0.last != $1 { $0.append($1) } }
        check("the dial reaches +\(Int(steps)) steps and never snaps back",
              reachedAt != nil && !snapped && abs((samples.last ?? -99) - target) <= 0.6,
              "from \(before) to \(target): " + distinct.map { String(format: "%.1f", $0) }.joined(separator: " → "))
        let n = nudges(since: r0)
        let total = n.compactMap { ($0.body as? [String: Any])?["delta_f"] as? Double }.reduce(0, +)
        check("every tap reaches the bed: accepted, none ignored",
              !n.isEmpty && n.allSatisfy { $0.status < 300 } && total > 0,
              n.map { "\($0.line) → \($0.status) \($0.body ?? "")" }.joined(separator: "; "))
        let applied = waitCall(Catalog.nudge, since: r0, cmdSince: c0)
        check("the bed's daemon applies the whole change", applied == nil, applied ?? "")
        let note = app.staticTexts.matching(NSPredicate(format: "label CONTAINS[c] %@",
                                                          "didn't take")).firstMatch.exists
        check("no \"the bed didn't take that change\"", !note)
    }

    /// Ten Colder taps in a row (a big change on purpose): all accepted, none refused.
    func testBigChangeIsNotLimited() {
        guard openNightHome() else { return check("night Bed (full app) with the dial", false, describeScreen()) }
        let minus = app.buttons["dial.minus"]
        let r0 = box.requestMark
        for _ in 0..<5 { minus.doubleTap() }
        Thread.sleep(forTimeInterval: 4)
        let refusedNote = app.staticTexts.matching(NSPredicate(format: "label CONTAINS[c] %@",
                                                                 "as far as")).firstMatch.exists
        check("ten quick Colder taps: no \"that's as far as it goes\"", !refusedNote)
        let n = nudges(since: r0)
        let total = n.compactMap { ($0.body as? [String: Any])?["delta_f"] as? Double }.reduce(0, +)
        check("ten quick Colder taps: sent and accepted", n.allSatisfy { $0.status < 300 } && total < -10,
              String(format: "total %.1f °F in %d request(s)", total, n.count))
    }

    /// While the app polls every 5 s: the dial holds still, no banner flashes, tabs switch fast.
    func testStableWhileIdleAndTabsAreQuick() {
        launch(localHour: 13)
        tab("Bed")
        guard app.buttons["dial.plus"].waitForExistence(timeout: 20) else {
            return check("Bed with the dial", false, describeScreen())
        }
        var values: [String] = []
        var banners = 0
        let end = Date().addingTimeInterval(20)
        while Date() < end {
            values.append((dial.value as? String) ?? "?")
            if app.staticTexts.matching(NSPredicate(format: "label CONTAINS[c] %@",
                                                      "can't reach")).firstMatch.exists { banners += 1 }
            Thread.sleep(forTimeInterval: 0.5)
        }
        let changes = zip(values, values.dropFirst()).filter { $0 != $1 }.count
        check("idle 20 s: the dial holds still (no flicker)", changes <= 1,
              "\(changes) change(s): \(Array(Set(values)).joined(separator: ", "))")
        check("idle 20 s: no error banner flashes", banners == 0, "\(banners) sample(s) with a banner")
        var slow: [String] = []
        var times: [Double] = []
        for name in ["Data", "Bed", "Today", "Bed", "Settings", "Bed"] {
            let b = app.tabBars.buttons[name]
            guard b.waitForExistence(timeout: 5) else { slow.append("\(name) missing"); continue }
            let t0 = Date()
            b.tap()
            _ = waitUntil(5) { b.isSelected && (name != "Bed" || self.app.buttons["dial.plus"].exists) }
            let s = Date().timeIntervalSince(t0)
            times.append(s)
            if s > 3.0 { slow.append(String(format: "%@ %.1f s", name, s)) }
        }
        check("tabs switch within 3 s while polling (CI simulator)", slow.isEmpty,
              times.map { String(format: "%.1f", $0) }.joined(separator: " / ") + (slow.isEmpty ? "" : " slow: " + slow.joined(separator: ", ")))
        perfRow("after 20 s idle + 6 tab switches")
    }
}
