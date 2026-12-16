import XCTest

/// Settings > Your data (Shared/Coverage.swift, Shared/PlainWords.swift): the box's coverage
/// report, the meter, "Finish setup (n left)", and the sentences cards lead with.
final class CoverageTests: XCTestCase {
    /// What `GET /coverage` sends (dashboard/api/app/coverage.py).
    private let boxJSON = """
    {"window_days": 7, "generated": "2026-12-16T09:00:00", "pct": 62,
     "feeds": {"fed": 3, "total": 5, "items": [
        {"key": "sleep_stages", "source": "watch", "label": "Sleep stages", "unlocks": "your nights' stages", "has_data": true, "last": "2026-12-16"},
        {"key": "wrist_temperature", "source": "watch", "label": "Wrist temperature", "unlocks": "a nightly temperature trend", "has_data": false, "last": null},
        {"key": "watch_stream", "source": "watch", "label": "Heart rate through the night", "unlocks": "the bed steering by your heart rate", "has_data": true, "last": "2026-12-16"},
        {"key": "room", "source": "homekit", "label": "Bedroom temperature and humidity", "unlocks": "the bed knowing the room", "has_data": false, "last": null},
        {"key": "meals", "source": "logs", "label": "Meals you log", "unlocks": "the effect of late dinners", "has_data": true, "last": "2026-12-15"}]},
     "sources": [{"key": "watch", "fed": 2, "total": 3}],
     "biomarkers": {"total": 15, "with_data": 9, "waiting": [
        {"key": "dfa_alpha1", "name": "DFA alpha1", "reason": "needs a 5-min run of clean beats"}]}}
    """

    private func report() throws -> CoverageReport {
        try JSON.decoder.decode(CoverageReport.self, from: Data(boxJSON.utf8))
    }

    private func source(_ id: String, _ state: SourceState, essential: Bool = true,
                        feeds: String? = nil) -> DataSource {
        DataSource(id: id, title: id, symbol: "circle", unlocks: "x", state: state,
                   essential: essential, feedSource: feeds)
    }

    func testTheReportDecodes() throws {
        let r = try report()
        XCTAssertEqual(r.windowDays, 7)
        XCTAssertEqual(r.pct, 62)
        XCTAssertEqual(r.feeds?.fed, 3)
        XCTAssertEqual(r.items(from: "watch").map(\.id), ["sleep_stages", "wrist_temperature", "watch_stream"])
        XCTAssertEqual(r.items(from: "watch")[1].hasData, false)
        XCTAssertEqual(r.biomarkers?.withData, 9)
        XCTAssertEqual(r.biomarkers?.waiting?.first?.reason, "needs a 5-min run of clean beats")
        let empty = try JSON.decoder.decode(CoverageReport.self, from: Data("{}".utf8))
        XCTAssertNil(empty.pct)
        XCTAssertTrue(empty.items(from: "watch").isEmpty)
    }

    func testTheMeter() throws {
        XCTAssertNil(CoverageMath.meter(nil))
        XCTAssertEqual(CoverageMath.meter(try report()) ?? 0, 0.62, accuracy: 0.001)
        var r = try report()
        r.pct = 140
        XCTAssertEqual(CoverageMath.meter(r), 1)
    }

    func testSentenceFirstThenTheNumbers() throws {
        XCTAssertEqual(CoverageMath.headline(nil), "Checking what your bed's computer has received…")
        XCTAssertEqual(CoverageMath.headline(try report()), "Your bed is learning from 62% of what it can use.")
        var r = try report()
        r.pct = 95
        XCTAssertEqual(CoverageMath.headline(r), "Your bed is learning from almost everything it can: 95%.")
        r.pct = 30
        XCTAssertTrue(CoverageMath.headline(r).hasSuffix("The rows below add more."))
        XCTAssertEqual(CoverageMath.counts(try report()),
                       "3 of 5 kinds of data arrived this week · 9 of 15 biomarkers have a value")
        XCTAssertNil(CoverageMath.counts(nil))
    }

    func testWhatHasArrivedFromASource() throws {
        let r = try report()
        XCTAssertEqual(CoverageMath.arriving(source("watch", .on, feeds: "watch"), report: r),
                       "2 of 3 arriving · missing: Wrist temperature")
        XCTAssertEqual(CoverageMath.arriving(source("homekit", .off, feeds: "homekit"), report: r),
                       "Nothing in the last 7 days")
        XCTAssertEqual(CoverageMath.arriving(source("logs", .on, feeds: "logs"), report: r), "Arriving")
        XCTAssertNil(CoverageMath.arriving(source("notifications", .on), report: r))   // no feed
        XCTAssertNil(CoverageMath.arriving(source("watch", .on, feeds: "watch"), report: nil))
        XCTAssertNil(CoverageMath.arriving(source("home", .on, feeds: "home"), report: r))  // not in the reply
    }

    func testFinishSetupCountsOnlyWhatMattersAndCanBeSwitchedOn() {
        let rows = [source("health", .off), source("notifications", .blocked), source("watch", .unavailable),
                    source("eight", .on), source("microphone", .off, essential: false)]
        XCTAssertEqual(CoverageMath.left(rows), 2)
        XCTAssertEqual(CoverageMath.setupTitle(left: 2), "Finish setup (2 left)")
        XCTAssertEqual(CoverageMath.setupTitle(left: 0), "Setup complete")
        XCTAssertEqual(CoverageMath.left([]), 0)
        XCTAssertEqual(CoverageMath.stateWord(.blocked), "Blocked")
        XCTAssertEqual(CoverageMath.stateWord(.on), "On")
    }

    // MARK: plain words

    func testMovementInOneSentence() {
        XCTAssertEqual(PlainWords.movement(pace: "done"), "Today's steps are done.")
        XCTAssertEqual(PlainWords.movement(pace: "on pace"), "You're on pace for today's steps.")
        XCTAssertTrue(PlainWords.movement(pace: "behind").contains("your usual"))
        XCTAssertEqual(PlainWords.movement(pace: "early"), "The day has just started.")
        XCTAssertTrue(PlainWords.steps(soFar: 4210, target: 8800).hasSuffix("steps"))
        XCTAssertTrue(PlainWords.steps(soFar: 4210, target: 8800).contains(" of "))
    }

    func testCaffeineInOneSentence() {
        XCTAssertEqual(PlainWords.caffeine(totalMg: 190, budgetSpent: false, lastCoffeeBy: "14:00",
                                           overAtBedtime: false), "Coffee is fine until 14:00.")
        XCTAssertTrue(PlainWords.caffeine(totalMg: 400, budgetSpent: true, lastCoffeeBy: "14:00",
                                          overAtBedtime: nil).hasPrefix("Enough caffeine for today"))
        XCTAssertEqual(PlainWords.caffeine(totalMg: nil, budgetSpent: nil, lastCoffeeBy: nil,
                                           overAtBedtime: nil), "No caffeine logged today.")
        XCTAssertEqual(PlainWords.caffeineNumbers(totalMg: 190.4, nowMg: 119.6),
                       "190 mg today · 120 mg still in you")
        XCTAssertNil(PlainWords.caffeineNumbers(totalMg: 0, nowMg: 0))
    }

    func testBodyClockWithoutTheJargon() {
        let line = PlainWords.bodyClock(sleepyFrom: "22:40", naturalWake: "07:05")
        XCTAssertEqual(line, "Your body gets sleepy from about 22:40 and wakes by itself around 07:05.")
        XCTAssertFalse((line ?? "").contains("DLMO"))
        XCTAssertNil(PlainWords.bodyClock(sleepyFrom: nil, naturalWake: nil))
        XCTAssertEqual(PlainWords.lastMeal(finishBy: "19:30", late: false),
                       "Finish eating by 19:30 for an easier night.")
        XCTAssertNil(PlainWords.lastMeal(finishBy: nil, late: true))
    }

    func testTheSameWordsEverywhere() {
        XCTAssertEqual(PlainWords.colder, "Colder")
        XCTAssertEqual(PlainWords.hotter, "Hotter")
    }
}
