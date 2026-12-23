import XCTest

final class WatchBatteryPlanTests: XCTestCase {
    private let t0 = Date(timeIntervalSince1970: 1_800_000_000)

    func testFirstReportGoesOut() {
        XCTAssertTrue(WatchBatteryPlan.due(now: t0, lastReport: nil, level: 0.5, streaming: false))
    }

    func testNotTwiceInsideTheGap() {
        XCTAssertFalse(WatchBatteryPlan.due(now: t0.addingTimeInterval(10 * 60), lastReport: t0,
                                            level: 0.5, streaming: false))
        XCTAssertTrue(WatchBatteryPlan.due(now: t0.addingTimeInterval(26 * 60), lastReport: t0,
                                           level: 0.5, streaming: false))
    }

    func testNotWhileTheNightStreamsOrWhenUnknown() {
        XCTAssertFalse(WatchBatteryPlan.due(now: t0, lastReport: nil, level: 0.5, streaming: true))
        XCTAssertFalse(WatchBatteryPlan.due(now: t0, lastReport: nil, level: -1, streaming: false))
    }

    func testAClockThatWentBackwardsReports() {
        XCTAssertTrue(WatchBatteryPlan.due(now: t0, lastReport: t0.addingTimeInterval(3600),
                                           level: 0.4, streaming: false))
    }

    func testPercentIsOneDecimalAndClamped() {
        XCTAssertEqual(WatchBatteryPlan.percent(0.734), 73.4, accuracy: 0.01)
        XCTAssertEqual(WatchBatteryPlan.percent(1.7), 100, accuracy: 0.01)
    }
}
