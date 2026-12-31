import XCTest

final class ScorecardTests: XCTestCase {
    private func card(_ json: String) throws -> Scorecard {
        try JSON.decoder.decode(Scorecard.self, from: Data(json.utf8))
    }

    private let full = """
    {"available": true, "headline": "Fewer hand changes than usual.",
     "week": {"from": "2026-12-25", "to": "2026-12-31", "nights": 6},
     "items": [
       {"key": "bed_obeyed", "label": "Bed did what you asked", "value": 92.0, "unit": "%",
        "text": "11 of 12 changes", "before": 85.0, "change": "better", "nights": 6},
       {"key": "hand_changes", "label": "Hand changes", "value": 0.8, "unit": "a night",
        "before": 1.4, "change": "better", "nights": 6},
       {"key": "sleep_min", "label": "Sleep", "value": 425, "unit": "min", "before": null,
        "change": "new"},
       {"key": "rested", "label": "How rested", "value": null, "unit": "/10", "before": null}],
     "weeks": [{"from": "2026-11-06", "values": {"bed_obeyed": 88.0, "hand_changes": 1.4}},
               {"from": "2026-11-13", "values": {"bed_obeyed": null, "hand_changes": 0.7}}],
     "freeze": {"from": "2027-01-02", "to": "2027-01-16", "text": "No new features until 16 January."},
     "changes": [{"date": "2026-12-31", "text": "Bed software updated"}]}
    """

    func testDecodesTheContract() throws {
        let s = try card(full)
        XCTAssertTrue(s.shows)
        XCTAssertEqual(s.headline, "Fewer hand changes than usual.")
        XCTAssertEqual(s.week?.nights, 6)
        XCTAssertEqual(s.items?.count, 4)
        XCTAssertEqual(s.weeks?.count, 2)
        XCTAssertEqual(s.weeks?.first?.values[DCKey.norm("bed_obeyed")], 88)
        XCTAssertNil(s.weeks?.last?.values[DCKey.norm("bed_obeyed")])
        XCTAssertEqual(s.freeze?.text, "No new features until 16 January.")
        XCTAssertEqual(s.changes?.first?.text, "Bed software updated")
        XCTAssertEqual(ScorecardText.spanLine(s.week), "25 Dec to 31 Dec · 6 nights")
    }

    func testAnEmptyReplyShowsNothing() throws {
        let s = try card("{}")
        XCTAssertNil(s.items)
        XCTAssertNil(s.freeze)
        XCTAssertFalse(s.shows)
        XCTAssertFalse(try card("{\"available\": false, \"headline\": \"x\"}").shows)
    }

    func testNullsAndWrongTypes() throws {
        let s = try card("""
        {"available": null, "headline": null, "week": null, "freeze": null, "weeks": [{"values": null}, 3],
         "items": [{"key": "rested", "value": null, "before": null, "change": null}, 7], "changes": null}
        """)
        XCTAssertTrue(s.shows)
        XCTAssertEqual(s.items?.count, 1)
        XCTAssertNil(s.items?.first?.value)
        XCTAssertNil(s.freeze)
        XCTAssertEqual(s.items?.first?.displayLabel, "Rested")
        XCTAssertEqual(ScorecardText.valueText(s.items![0]), "Not enough nights yet")
        XCTAssertNil(ScorecardText.beforeText(s.items![0]))
    }

    func testWords() throws {
        let items = try card(full).items!
        XCTAssertEqual(ScorecardText.valueText(items[0]), "92%")
        XCTAssertEqual(ScorecardText.beforeText(items[0]), "was 85%")
        XCTAssertEqual(ScorecardText.valueText(items[1]), "0.8 a night")
        XCTAssertEqual(ScorecardText.beforeText(items[1]), "was 1.4 a night")
        XCTAssertEqual(ScorecardText.valueText(items[2]), "7 h 5 min")
        XCTAssertEqual(ScorecardText.value(7.25, unit: "/10"), "7.3/10")
        XCTAssertEqual(ScorecardText.spoken(items[0]),
                       "Bed did what you asked: 92 percent, Better, was 85 percent, 11 of 12 changes")
        XCTAssertEqual(ScorecardText.spoken(items[3]), "How rested: Not enough nights yet")
        XCTAssertEqual(ScorecardText.changeWord("same"), "Same")
        XCTAssertNil(ScorecardText.changeWord("odd"))
        XCTAssertEqual(ScorecardText.day("2026-12-31"), "31 Dec")
    }

    func testBars() throws {
        let s = try card(full)
        let bed = ScorecardText.bars(s.weeks ?? [], item: s.items![0])
        XCTAssertEqual(bed.count, 8)
        XCTAssertEqual(bed[6], 0.88)
        XCTAssertNil(bed[7])
        XCTAssertNil(bed[0])
        let hands = ScorecardText.bars(s.weeks ?? [], item: s.items![1])
        XCTAssertEqual(hands[6], 1)
        XCTAssertEqual(hands[7], 0.5)
        XCTAssertEqual(ScorecardText.bars([], item: s.items![0]).count, 8)
    }
}
