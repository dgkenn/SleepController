import XCTest

/// Which reads may take longer than the usual 8 s (APIClient.patience).
final class APIClientPatienceTests: XCTestCase {
    func testTheDataTabsReadsWaitLonger() {
        for path in ["/datacenter/summary", "/datacenter/last-night?date=2026-12-16", "/biomarkers",
                     "/biomarkers/hrv_night?days=90", "/reports/monthly", "/review/weekly",
                     "/fitness/trend", "/outcomes/disruptors", "/insights/feed?limit=3", "/nights"] {
            XCTAssertEqual(APIClient.patience(method: "GET", path: path), 20, path)
        }
    }

    func testTheBedAndItsButtonsKeepTheShortTimeout() {
        for path in ["/status", "/watch/today", "/alerts/active", "/checkin/status", "/insights/now"] {
            XCTAssertNil(APIClient.patience(method: "GET", path: path), path)
        }
        XCTAssertNil(APIClient.patience(method: "POST", path: "/datacenter/summary"))
        XCTAssertNil(APIClient.patience(method: "POST", path: "/tonight/temp/nudge"))
    }

    /// The box had closed the connection: a press is sent once more when repeating it is harmless.
    func testAPressOnAClosedConnectionIsSentAgain() {
        let lost = NSError(domain: NSURLErrorDomain, code: NSURLErrorNetworkConnectionLost)
        for path in ["/tonight/snooze", "/tonight/alarm-off", "/tonight/wake-up", "/control/power-off",
                     "/tonight/temp/nudge", "/bed/prep", "/wake/light"] {
            XCTAssertTrue(SendAgain.allowed(method: "POST", path: path, error: lost), path)
        }
        XCTAssertTrue(SendAgain.allowed(method: "GET", path: "/status", error: lost))
        XCTAssertTrue(SendAgain.allowed(method: "PUT", path: "/settings", error: lost))
        XCTAssertTrue(SendAgain.allowed(method: "DELETE", path: "/tonight/wake", error: lost))
        // twice would count twice, or start something twice
        for path in ["/meal", "/log/undo", "/breathing", "/night/awake", "/checkin/evening", "/tonight/induce"] {
            XCTAssertFalse(SendAgain.allowed(method: "POST", path: path, error: lost), path)
        }
        XCTAssertFalse(SendAgain.allowed(method: "DELETE", path: "/meal/last", error: lost))
        // the box is away or slow: the app says so instead
        for code in [NSURLErrorTimedOut, NSURLErrorCannotConnectToHost] {
            XCTAssertFalse(SendAgain.allowed(method: "POST", path: "/tonight/snooze",
                                             error: NSError(domain: NSURLErrorDomain, code: code)))
        }
        XCTAssertFalse(SendAgain.allowed(method: "POST", path: "/tonight/snooze", error: APIError.unauthorized))
    }
}
