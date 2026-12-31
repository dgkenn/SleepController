import XCTest

final class UsageCountsTests: XCTestCase {
    func testNames() {
        XCTAssertTrue(UsageCounter.valid("tab.data"))
        XCTAssertTrue(UsageCounter.valid(String(repeating: "a", count: 40)))
        for bad in ["", "Tab", "a b", "night_detail", "é", String(repeating: "a", count: 41)] {
            XCTAssertFalse(UsageCounter.valid(bad), bad)
        }
    }

    func testAddAndCap() {
        var c = UsageCounter()
        c.add("tab.data", day: "2026-12-31")
        c.add("tab.data", day: "2026-12-31", count: 2)
        c.add("BAD", day: "2026-12-31")
        c.add("tab.data", day: "2026-12-31", count: 0)
        XCTAssertEqual(c.days, ["2026-12-31": ["tab.data": 3]])
        for i in 0..<100 { c.add("s\(i)", day: "2026-12-31") }
        XCTAssertEqual(c.days["2026-12-31"]?.count, 60)
        c.add("tab.data", day: "2026-12-31")          // a known name still counts when full
        XCTAssertEqual(c.days["2026-12-31"]?["tab.data"], 4)
    }

    func testDaysKeptAreLimited() {
        var c = UsageCounter()
        for d in 1...20 { c.add("system", day: String(format: "2026-12-%02d", d)) }
        XCTAssertEqual(c.days.count, UsageCounter.maxDays)
        XCTAssertNil(c.days["2026-12-01"])
        XCTAssertNotNil(c.days["2026-12-20"])
    }

    func testLocalDay() {
        var cal = Calendar(identifier: .gregorian)
        cal.timeZone = TimeZone(identifier: "America/New_York")!
        let late = Date(timeIntervalSince1970: 1_798_770_600)     // 2027-01-01 02:30 UTC
        XCTAssertEqual(UsageCounter.day(late, calendar: cal), "2026-12-31")
        cal.timeZone = TimeZone(identifier: "UTC")!
        XCTAssertEqual(UsageCounter.day(late, calendar: cal), "2027-01-01")
    }

    func testMergeTakeAndPutBack() throws {
        var a = UsageCounter()
        a.add("tab.bed", day: "2026-12-31")
        var b = UsageCounter()
        b.add("tab.bed", day: "2026-12-31", count: 2)
        b.add("night.detail", day: "2026-12-30")
        a.merge(b)
        XCTAssertEqual(a.days["2026-12-31"]?["tab.bed"], 3)

        let batches = a.takeForSending()
        XCTAssertTrue(a.isEmpty)
        XCTAssertEqual(batches.map { (x: UsageBatch) -> String in x.day }, ["2026-12-30", "2026-12-31"])
        XCTAssertEqual(batches.last?.body["day"] as? String, "2026-12-31")
        XCTAssertEqual(batches.last?.body["counts"] as? [String: Int], ["tab.bed": 3])

        a.add("tab.bed", day: "2026-12-31")           // counted while sending
        a.putBack(batches)
        XCTAssertEqual(a.days["2026-12-31"]?["tab.bed"], 4)
        XCTAssertEqual(a.days["2026-12-30"]?["night.detail"], 1)
        let again = try JSONDecoder().decode(UsageCounter.self, from: JSONEncoder().encode(a))
        XCTAssertEqual(again, a)
    }

    func testWhenToSend() {
        let launched = Date(timeIntervalSince1970: 1_000_000)
        let soon = launched.addingTimeInterval(30)
        let later = launched.addingTimeInterval(90)
        XCTAssertFalse(UsageSchedule.due(now: soon, launched: launched, lastSent: nil))
        XCTAssertEqual(UsageSchedule.wait(now: soon, launched: launched), 30)
        XCTAssertEqual(UsageSchedule.wait(now: later, launched: launched), 0)
        XCTAssertTrue(UsageSchedule.due(now: later, launched: launched, lastSent: nil))
        XCTAssertFalse(UsageSchedule.due(now: later, launched: launched,
                                         lastSent: later.addingTimeInterval(-3600)))
        XCTAssertTrue(UsageSchedule.due(now: later, launched: launched,
                                        lastSent: later.addingTimeInterval(-6 * 3600)))
        XCTAssertTrue(UsageSchedule.due(now: later, launched: launched,
                                        lastSent: later.addingTimeInterval(3600)))
    }
}
