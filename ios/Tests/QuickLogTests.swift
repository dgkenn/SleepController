import XCTest

/// One-tap logging (Shared/QuickLog.swift): what a tap logs, the Undo window, today's journal,
/// the evening check-in's drinks, and the box's replies.
final class QuickLogTests: XCTestCase {
    private var cal: Calendar = {
        var c = Calendar(identifier: .gregorian)
        c.timeZone = TimeZone(identifier: "America/New_York")!
        return c
    }()

    private func at(_ h: Int, _ m: Int = 0, day: Int = 16) -> Date {
        cal.date(from: DateComponents(year: 2026, month: 12, day: day, hour: h, minute: m))!
    }

    private func entry(_ item: QuickLogItem, _ when: Date, undone: Bool? = nil) -> QuickLogEntry {
        QuickLogEntry(item: item.id, target: item.target, amount: item.amount, at: when, undone: undone)
    }

    func testAPlainTapLogsTheFirstOfEachList() {
        XCTAssertEqual(QuickLog.caffeine.first, QuickLog.coffee)
        XCTAssertEqual(QuickLog.coffee.amount, 95)
        XCTAssertEqual(QuickLog.alcohol.first?.amount, 1)
        XCTAssertEqual(QuickLog.food.first?.id, "meal")
        XCTAssertEqual(QuickLog.moods.count, 5)
        XCTAssertEqual(QuickLog.moods.first?.amount, -1)
        XCTAssertEqual(QuickLog.moods.last?.amount, 1)
    }

    func testEveryItemHasItsOwnID() {
        let ids = QuickLog.all.map(\.id)
        XCTAssertEqual(Set(ids).count, ids.count)
        XCTAssertEqual(QuickLog.item("tea"), QuickLog.tea)
        XCTAssertNil(QuickLog.item("whisky"))
    }

    func testWhatTheBarSays() {
        XCTAssertEqual(QuickLog.doneText(QuickLog.coffee), "Coffee logged")
        XCTAssertEqual(QuickLog.doneText(QuickLog.twoDrinks), "Two drinks logged")
        XCTAssertEqual(QuickLog.doneText(QuickLog.moods[3]), "Mood saved")
        XCTAssertEqual(QuickLog.undoneText(QuickLog.meal), "Meal removed")
        XCTAssertEqual(QuickLog.undoneText(QuickLog.moods[0]), "Mood removed")
    }

    func testUndoGoesToHealthOrTheBox() {
        XCTAssertEqual(QuickLog.undoKind(.caffeine), "caffeine")
        XCTAssertEqual(QuickLog.undoKind(.alcohol), "alcohol")
        XCTAssertEqual(QuickLog.undoKind(.mood), "mood")
        XCTAssertNil(QuickLog.undoKind(.meal))          // a meal is the box's own: DELETE /meal/last
    }

    func testUndoIsOfferedForSixSeconds() {
        let e = entry(QuickLog.coffee, at(9))
        XCTAssertTrue(QuickLogJournal.canUndo(e, now: at(9)))
        XCTAssertTrue(QuickLogJournal.canUndo(e, now: at(9).addingTimeInterval(6)))
        XCTAssertFalse(QuickLogJournal.canUndo(e, now: at(9).addingTimeInterval(6.5)))
        XCTAssertFalse(QuickLogJournal.canUndo(entry(QuickLog.coffee, at(9), undone: true), now: at(9)))
    }

    func testTodaysTotalsLeaveOutUndoneAndYesterday() {
        let list = [entry(QuickLog.coffee, at(8)), entry(QuickLog.tea, at(10)),
                    entry(QuickLog.espresso, at(11), undone: true),
                    entry(QuickLog.coffee, at(15, day: 15)),
                    entry(QuickLog.drink, at(19)), entry(QuickLog.twoDrinks, at(20))]
        XCTAssertEqual(QuickLogJournal.total(list, target: .caffeine, now: at(21), calendar: cal), 142)
        XCTAssertEqual(QuickLogJournal.total(list, target: .alcohol, now: at(21), calendar: cal), 3)
        XCTAssertEqual(QuickLogJournal.today(list, now: at(21), calendar: cal).count, 4)
        XCTAssertEqual(QuickLogJournal.total(list, target: .alcohol, now: at(9, day: 17), calendar: cal), 0)
    }

    func testOldEntriesAreForgotten() {
        let list = [entry(QuickLog.coffee, at(8, day: 12)), entry(QuickLog.coffee, at(8, day: 15))]
        XCTAssertEqual(QuickLogJournal.pruned(list, now: at(9)).count, 1)
    }

    func testEveningDrinksAddOnlyWhatIsMissing() {
        XCTAssertEqual(QuickLogJournal.drinksToAdd(answer: 2, alreadyLogged: 0), 2)
        XCTAssertEqual(QuickLogJournal.drinksToAdd(answer: 2, alreadyLogged: 1), 1)
        XCTAssertEqual(QuickLogJournal.drinksToAdd(answer: 1, alreadyLogged: 1), 0)
        XCTAssertEqual(QuickLogJournal.drinksToAdd(answer: 1, alreadyLogged: 3), 0)   // never negative
        XCTAssertEqual(QuickLogJournal.drinksToAdd(answer: 0, alreadyLogged: 0), 0)
    }

    func testTheStampIsAWholeSecondInUTC() {
        let d = Date(timeIntervalSince1970: 1_797_426_309.73)
        let whole = QuickLog.wholeSecond(d)
        XCTAssertEqual(whole.timeIntervalSince1970, 1_797_426_309, accuracy: 0.001)
        let stamp = QuickLog.stamp(whole)
        XCTAssertTrue(stamp.hasSuffix("Z"))
        XCTAssertFalse(stamp.contains("."))
        let f = ISO8601DateFormatter()
        f.formatOptions = [.withInternetDateTime]
        XCTAssertEqual(f.date(from: stamp), whole)
    }

    func testTheJournalSurvivesEncoding() throws {
        let e = QuickLogEntry(item: "coffee", target: .caffeine, amount: 95, at: at(9), healthID: "ABC")
        let back = try JSONDecoder().decode([QuickLogEntry].self, from: JSONEncoder().encode([e]))
        XCTAssertEqual(back, [e])
    }

    func testEveningCheckinReply() throws {
        let json = Data("""
        {"ok": true, "date": "2026-12-16", "answers": {"drinks": 2, "last_meal_done": true},
         "missing": ["stress"], "done": false}
        """.utf8)
        let r = try JSON.decoder.decode(EveningCheckin.self, from: json)
        XCTAssertEqual(r.answers?.drinks, 2)
        XCTAssertEqual(r.answers?.lastMealDone, true)
        XCTAssertNil(r.answers?.stress)
        XCTAssertEqual(r.missing, ["stress"])
        XCTAssertEqual(r.done, false)
        let empty = try JSON.decoder.decode(EveningCheckin.self, from: Data("{}".utf8))
        XCTAssertNil(empty.answers)
    }
}
