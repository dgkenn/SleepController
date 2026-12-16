import XCTest

/// The screens behind Settings (Your data, Notifications, Home and rooms), crawled button by
/// button, and the one-tap logging bar's log-then-undo, step by step.
final class SettingsScreensTests: CrawlTestCase {

    func testYourData() {
        crawl("Settings · Your data", open: { [unowned self] in
            launch(); tab("Settings"); tapScrolling("settings.yourData")
        }, here: { [unowned self] in self.app.navigationBars["Your data"].exists })
    }

    func testNotificationCentre() {
        crawl("Settings · Notifications", open: { [unowned self] in
            launch(); tab("Settings"); tapScrolling("settings.notifications")
        }, here: { [unowned self] in self.app.navigationBars["Notifications"].exists })
    }

    func testHomeAndRooms() {
        crawl("Settings · Home and rooms", open: { [unowned self] in
            launch(); tab("Settings"); tapScrolling("settings.rooms")
        }, here: { [unowned self] in self.app.navigationBars["Home and rooms"].exists })
    }
}

final class QuickLogFlowTests: CrawlTestCase {

    private func step(_ flow: String, _ what: String, _ ok: Bool, _ detail: String = "") {
        record(flow, what, Intent(does: what), ok ? "PASS" : "FAIL", detail)
    }

    /// Meal, then Undo within its few seconds: the box gets the meal, then takes it back.
    func testLogAMealAndUndo() {
        let flow = "Flow · one-tap log and undo"
        launch(localHour: 13)
        tab("Today")
        let meal = app.descendants(matching: .any).matching(identifier: "log.meal").firstMatch
        guard meal.waitForExistence(timeout: 20) else {
            return step(flow, "the logging bar is at the top of Today", false, describeScreen())
        }
        step(flow, "the logging bar is at the top of Today", true)
        let r0 = box.requestMark
        meal.tap()
        let logged = waitCall(Call(method: "POST", path: "/meal", body: ["kind": "meal"]),
                              since: r0, cmdSince: box.commandMark)
        step(flow, "one tap logs the meal", logged == nil, logged ?? "")
        step(flow, "the bar says so", app.staticTexts["Meal logged"].waitForExistence(timeout: 5))
        let undo = app.buttons["log.undo"]
        guard undo.waitForExistence(timeout: 3) else {
            return step(flow, "Undo is offered", false, describeScreen())
        }
        step(flow, "Undo is offered", true)
        let r1 = box.requestMark
        undo.tap()
        let undone = waitCall(Call(method: "DELETE", path: "/meal/last"), since: r1,
                              cmdSince: box.commandMark)
        step(flow, "Undo takes the meal back", undone == nil, undone ?? "")
        step(flow, "the bar says it is removed", app.staticTexts["Meal removed"].waitForExistence(timeout: 5))
        step(flow, "Undo goes away", waitUntil(3) { !self.app.buttons["log.undo"].exists })
    }

    /// A notification-centre switch reaches the box and stays as set.
    func testNotificationSwitchReachesTheBox() {
        let flow = "Flow · notification switch"
        launch()
        tab("Settings")
        guard tapScrolling("settings.notifications"),
              app.navigationBars["Notifications"].waitForExistence(timeout: 10) else {
            return step(flow, "Notifications opens from Settings", false, describeScreen())
        }
        step(flow, "Notifications opens from Settings", true)
        let quiet = app.switches["notify.quiet"]
        guard quiet.waitForExistence(timeout: 10) else {
            return step(flow, "quiet hours has a switch", false, describeScreen())
        }
        let before = (quiet.value as? String) ?? "0"
        let r0 = box.requestMark
        quiet.coordinate(withNormalizedOffset: CGVector(dx: 0.93, dy: 0.5)).tap()
        let sent = waitCall(Call(method: "PUT", path: "/notifications/prefs", body: ["quiet": "*"]),
                            since: r0, cmdSince: box.commandMark)
        step(flow, "the switch sends the change", sent == nil, sent ?? "")
        let prefs = box.send("GET", "/notifications/prefs") as? [String: Any]
        let on = ((prefs?["quiet"] as? [String: Any])?["enabled"] as? Bool) ?? false
        step(flow, "the box has it", on == (before == "0"), "enabled \(on), was \(before)")
        // put it back for the tests after this one
        quiet.coordinate(withNormalizedOffset: CGVector(dx: 0.93, dy: 0.5)).tap()
        Thread.sleep(forTimeInterval: 1.5)
    }
}
