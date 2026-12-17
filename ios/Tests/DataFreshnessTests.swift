import XCTest

final class DataFreshnessTests: XCTestCase {
    private var cal: Calendar {
        var c = Calendar(identifier: .gregorian)
        c.timeZone = TimeZone(identifier: "UTC")!
        return c
    }

    private func at(_ y: Int, _ mo: Int, _ d: Int, _ h: Int, _ mi: Int = 0) -> Date {
        cal.date(from: DateComponents(year: y, month: mo, day: d, hour: h, minute: mi))!
    }

    func testSameDay() {
        let now = at(2026, 12, 17, 9, 5)
        XCTAssertEqual(DataFreshness.line(updated: "2026-12-17T07:42", from: "Watch + bed", now: now,
                                          calendar: cal), "Updated 07:42 · Watch + bed")
    }

    func testYesterday() {
        let now = at(2026, 12, 17, 0, 30)
        XCTAssertEqual(DataFreshness.line(updated: "2026-12-16T22:10", from: "Watch + bed", now: now,
                                          calendar: cal), "Updated yesterday 22:10 · Watch + bed")
    }

    func testYesterdayAcrossMonthAndYear() {
        let now = at(2027, 1, 1, 8)
        XCTAssertEqual(DataFreshness.line(updated: "2026-12-31T23:59", from: nil, now: now,
                                          calendar: cal), "Updated yesterday 23:59")
    }

    func testOlder() {
        let now = at(2026, 12, 17, 9)
        XCTAssertEqual(DataFreshness.line(updated: "2026-12-14T22:10", from: "Health", now: now,
                                          calendar: cal), "Updated 14 Dec 22:10 · Health")
        XCTAssertEqual(DataFreshness.line(updated: "2026-03-02T05:07", from: nil, now: now,
                                          calendar: cal), "Updated 2 Mar 05:07")
    }

    func testNoSourceMeansNoSeparator() {
        let now = at(2026, 12, 17, 9)
        XCTAssertEqual(DataFreshness.line(updated: "2026-12-17T07:42", from: nil, now: now, calendar: cal),
                       "Updated 07:42")
        XCTAssertEqual(DataFreshness.line(updated: "2026-12-17T07:42", from: "  ", now: now, calendar: cal),
                       "Updated 07:42")
    }

    func testNilAndBadStrings() {
        let now = at(2026, 12, 17, 9)
        XCTAssertNil(DataFreshness.line(updated: nil, from: "Watch", now: now, calendar: cal))
        XCTAssertNil(DataFreshness.line(updated: "", from: "Watch", now: now, calendar: cal))
        XCTAssertNil(DataFreshness.line(updated: "yesterday", from: nil, now: now, calendar: cal))
        XCTAssertNil(DataFreshness.line(updated: "2026-12-17", from: nil, now: now, calendar: cal))
        XCTAssertNil(DataFreshness.line(updated: "2026-13-17T07:42", from: nil, now: now, calendar: cal))
        XCTAssertNil(DataFreshness.line(updated: "2026-02-31T07:42", from: nil, now: now, calendar: cal))
        XCTAssertNil(DataFreshness.line(updated: "2026-12-17T25:00", from: nil, now: now, calendar: cal))
        XCTAssertNil(DataFreshness.line(updated: "2026-1x-17T07:42", from: nil, now: now, calendar: cal))
    }

    func testSecondsAndSpaceSeparatorAreRead() {
        let now = at(2026, 12, 17, 9)
        XCTAssertEqual(DataFreshness.line(updated: "2026-12-17T07:42:33", from: nil, now: now, calendar: cal),
                       "Updated 07:42")
        XCTAssertEqual(DataFreshness.line(updated: "2026-12-17 07:42", from: nil, now: now, calendar: cal),
                       "Updated 07:42")
    }

    func testFutureDayShowsDate() {
        let now = at(2026, 12, 17, 9)
        XCTAssertEqual(DataFreshness.line(updated: "2026-12-18T01:00", from: nil, now: now, calendar: cal),
                       "Updated 18 Dec 01:00")
    }
}
