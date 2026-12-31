import XCTest

final class EveningCheckTests: XCTestCase {
    private func check(_ json: String) throws -> EveningCheck {
        try JSON.decoder.decode(EveningCheck.self, from: Data(json.utf8))
    }

    private var utc: Calendar {
        var c = Calendar(identifier: .gregorian)
        c.timeZone = TimeZone(identifier: "America/New_York")!
        return c
    }

    private func moment(_ s: String) -> Date { Hypnogram.date(s)! }

    private let full = """
    {"checked_at": "2026-12-31T21:00:04-05:00", "ok": false, "next": "21:00",
     "items": [{"key": "watch", "title": "Watch", "state": "fail", "detail": "Not seen today.",
                "fix": "Put the Watch on."},
               {"key": "bed", "title": "Bed", "state": "ok", "detail": "Ready.", "fix": null}]}
    """

    func testDecodesTheContract() throws {
        let c = try check(full)
        XCTAssertTrue(c.shows)
        XCTAssertEqual(c.ok, false)
        XCTAssertEqual(c.next, "21:00")
        XCTAssertEqual(c.items?.count, 2)
        XCTAssertNotNil(c.checkedDate)
        XCTAssertNil(c.items?.last?.fix)
        XCTAssertEqual(EveningCheckText.spoken(c.items![0]),
                       "Watch: Problem, Not seen today., Fix: Put the Watch on.")
        XCTAssertEqual(EveningCheckText.word("unknown"), "Not known")
    }

    func testEmptyAndNulls() throws {
        let empty = try check("{}")
        XCTAssertFalse(empty.shows)
        XCTAssertFalse(empty.showsOnBed(now: Date()))
        let nulls = try check("{\"checked_at\": null, \"ok\": null, \"next\": \"21:00\", \"items\": []}")
        XCTAssertNil(nulls.ok)
        XCTAssertNil(nulls.checkedDate)
        XCTAssertTrue(nulls.shows)
        XCTAssertFalse(nulls.showsOnBed(now: Date()))
    }

    func testOnTheBedTabOnlyWhenTonightWentWrong() throws {
        let c = try check(full)
        let cal = utc
        XCTAssertTrue(c.showsOnBed(now: moment("2026-12-31T22:30:00-05:00"), calendar: cal))
        XCTAssertFalse(c.showsOnBed(now: moment("2027-01-01T21:30:00-05:00"), calendar: cal))
        let fine = try check("{\"checked_at\": \"2026-12-31T21:00:04-05:00\", \"ok\": true}")
        XCTAssertFalse(fine.showsOnBed(now: moment("2026-12-31T22:00:00-05:00"), calendar: cal))
        let morning = try check("{\"checked_at\": \"2026-12-31T08:00:00-05:00\", \"ok\": false}")
        XCTAssertFalse(morning.showsOnBed(now: moment("2026-12-31T22:00:00-05:00"), calendar: cal))
    }
}
