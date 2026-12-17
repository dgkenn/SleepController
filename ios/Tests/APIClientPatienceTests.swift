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
}
