import XCTest

/// When the phone asks its ten-second check-ins and what the buttons mean
/// (Shared/CheckinPlan.swift).
final class CheckinPlanTests: XCTestCase {
    private var cal: Calendar = {
        var c = Calendar(identifier: .gregorian)
        c.timeZone = TimeZone(identifier: "America/New_York")!
        return c
    }()

    private func at(_ h: Int, _ m: Int = 0, day: Int = 16) -> Date {
        cal.date(from: DateComponents(year: 2026, month: 12, day: day, hour: h, minute: m))!
    }

    private let off = QuietHours()
    private let night = QuietHours(enabled: true, start: "22:00", end: "07:00")

    // MARK: quiet hours

    func testQuietHoursRunOverMidnight() {
        XCTAssertTrue(night.contains(at(23), calendar: cal))
        XCTAssertTrue(night.contains(at(6, 59), calendar: cal))
        XCTAssertFalse(night.contains(at(7), calendar: cal))
        XCTAssertFalse(night.contains(at(21, 59), calendar: cal))
        XCTAssertFalse(off.contains(at(23), calendar: cal))          // switched off: never
    }

    func testFirstAllowedIsTheEndOfQuietHours() {
        XCTAssertEqual(night.firstAllowed(from: at(6, 30), calendar: cal), at(7))
        XCTAssertEqual(night.firstAllowed(from: at(23, 30), calendar: cal), at(7, day: 17))
        XCTAssertEqual(night.firstAllowed(from: at(12), calendar: cal), at(12))
        XCTAssertEqual(off.firstAllowed(from: at(3), calendar: cal), at(3))
    }

    func testLastStartOfQuietHours() {
        XCTAssertEqual(night.lastStart(before: at(23), calendar: cal), at(22))
        XCTAssertEqual(night.lastStart(before: at(2), calendar: cal), at(22, day: 15))
        XCTAssertNil(off.lastStart(before: at(23), calendar: cal))
    }

    func testQuietHoursDecodeWithMissingFields() throws {
        let q = try JSON.decoder.decode(QuietHours.self, from: Data(#"{"enabled": true}"#.utf8))
        XCTAssertEqual(q, QuietHours(enabled: true, start: "22:00", end: "07:00"))
        let full = try JSON.decoder.decode(QuietHours.self,
                                           from: Data(#"{"enabled": false, "start": "21:30", "end": "06:15"}"#.utf8))
        XCTAssertEqual(full.start, "21:30")
        XCTAssertEqual(full.end, "06:15")
    }

    // MARK: morning

    func testMorningIsPlannedAheadSilentlyWhileTheNightRuns() {
        let p = CheckinPlan.morning(now: at(23, day: 15), wake: at(7), sessionRunning: true,
                                    checkinDue: false, lastAsked: nil, pending: nil, quiet: off,
                                    calendar: cal)
        XCTAssertEqual(p, PlannedPrompt(at: at(7, 30), silent: true))
    }

    func testNoMorningPromptWithoutAWakeTimeDuringTheNight() {
        XCTAssertNil(CheckinPlan.morning(now: at(2), wake: nil, sessionRunning: true, checkinDue: false,
                                         lastAsked: nil, pending: nil, quiet: off, calendar: cal))
        // still in bed half an hour past the alarm: not now
        XCTAssertNil(CheckinPlan.morning(now: at(7, 45), wake: at(7), sessionRunning: true,
                                         checkinDue: false, lastAsked: nil, pending: nil, quiet: off,
                                         calendar: cal))
    }

    func testMorningWaitsForQuietHoursToEnd() {
        let p = CheckinPlan.morning(now: at(1), wake: at(6), sessionRunning: true, checkinDue: false,
                                    lastAsked: nil, pending: nil, quiet: night, calendar: cal)
        XCTAssertEqual(p?.at, at(7))
    }

    func testMorningWithSoundOnceTheNightHasEnded() {
        let p = CheckinPlan.morning(now: at(6, 45), wake: at(7), sessionRunning: false,
                                    checkinDue: true, lastAsked: nil,
                                    pending: PlannedPrompt(at: at(7, 30), silent: true), quiet: off,
                                    calendar: cal)
        XCTAssertEqual(p, PlannedPrompt(at: at(7), silent: false))
    }

    func testMorningNotAskedTwiceNorWhenAnswered() {
        XCTAssertNil(CheckinPlan.morning(now: at(8), wake: nil, sessionRunning: false, checkinDue: true,
                                         lastAsked: at(7, 30), pending: nil, quiet: off, calendar: cal))
        XCTAssertNil(CheckinPlan.morning(now: at(8), wake: nil, sessionRunning: false, checkinDue: false,
                                         lastAsked: nil, pending: nil, quiet: off, calendar: cal))
        // yesterday's prompt doesn't count
        XCTAssertNotNil(CheckinPlan.morning(now: at(8), wake: nil, sessionRunning: false,
                                            checkinDue: true, lastAsked: at(7, 30, day: 15),
                                            pending: nil, quiet: off, calendar: cal))
    }

    func testMorningOnlyInTheMorning() {
        XCTAssertNil(CheckinPlan.morning(now: at(14), wake: nil, sessionRunning: false, checkinDue: true,
                                         lastAsked: nil, pending: nil, quiet: off, calendar: cal))
        XCTAssertNil(CheckinPlan.morning(now: at(3), wake: nil, sessionRunning: false, checkinDue: true,
                                         lastAsked: nil, pending: nil, quiet: off, calendar: cal))
    }

    func testMorningTimeDoesNotSlideOnEveryRefresh() {
        let pending = PlannedPrompt(at: at(7, 10), silent: false)
        let p = CheckinPlan.morning(now: at(7, 5), wake: nil, sessionRunning: false, checkinDue: true,
                                    lastAsked: nil, pending: pending, quiet: off, calendar: cal)
        XCTAssertEqual(p, pending)
    }

    // MARK: evening

    func testEveningIsTwoHoursBeforeBed() {
        XCTAssertEqual(CheckinPlan.evening(now: at(15), inBedBy: "22:30", sessionRunning: false,
                                           lastAsked: nil, pending: nil, quiet: off, calendar: cal),
                       at(20, 30))
        // planned from the morning too, and with no plan from the box (22:30 assumed)
        XCTAssertEqual(CheckinPlan.evening(now: at(9), inBedBy: nil, sessionRunning: false,
                                           lastAsked: nil, pending: nil, quiet: off, calendar: cal),
                       at(20, 30))
    }

    func testEveningBeforeABedtimeAfterMidnight() {
        XCTAssertEqual(CheckinPlan.evening(now: at(20), inBedBy: "00:30", sessionRunning: false,
                                           lastAsked: nil, pending: nil, quiet: off, calendar: cal),
                       at(22, 30))
    }

    func testNoEveningPromptDuringANight() {
        XCTAssertNil(CheckinPlan.evening(now: at(20), inBedBy: "22:30", sessionRunning: true,
                                         lastAsked: nil, pending: nil, quiet: off, calendar: cal))
    }

    func testEveningOnlyOnceAnEvening() {
        XCTAssertNil(CheckinPlan.evening(now: at(21), inBedBy: "22:30", sessionRunning: false,
                                         lastAsked: at(20, 30), pending: nil, quiet: off, calendar: cal))
        // last evening's doesn't block tonight's
        XCTAssertEqual(CheckinPlan.evening(now: at(15), inBedBy: "22:30", sessionRunning: false,
                                           lastAsked: at(20, 30, day: 15), pending: nil, quiet: off,
                                           calendar: cal), at(20, 30))
        // after midnight, still up: the next one is tomorrow evening's
        XCTAssertEqual(CheckinPlan.evening(now: at(0, 10, day: 17), inBedBy: "22:30",
                                           sessionRunning: false, lastAsked: at(20, 30), pending: nil,
                                           quiet: off, calendar: cal), at(20, 30, day: 17))
    }

    func testEveningMovesAheadOfQuietHours() {
        let early = QuietHours(enabled: true, start: "20:00", end: "07:00")
        XCTAssertEqual(CheckinPlan.evening(now: at(15), inBedBy: "22:30", sessionRunning: false,
                                           lastAsked: nil, pending: nil, quiet: early, calendar: cal),
                       at(19, 45))
        // already inside them: skipped, not sent late
        XCTAssertNil(CheckinPlan.evening(now: at(20, 10), inBedBy: "22:30", sessionRunning: false,
                                         lastAsked: nil, pending: nil, quiet: early, calendar: cal))
    }

    func testEveningCatchesUpWhenTheAppOpensLate() {
        XCTAssertEqual(CheckinPlan.evening(now: at(21), inBedBy: "22:30", sessionRunning: false,
                                           lastAsked: nil, pending: nil, quiet: off, calendar: cal),
                       at(21, 5))
        // ...keeps that time on the next refresh
        XCTAssertEqual(CheckinPlan.evening(now: at(21, 2), inBedBy: "22:30", sessionRunning: false,
                                           lastAsked: nil, pending: at(21, 5), quiet: off, calendar: cal),
                       at(21, 5))
        // half an hour before bed is too late to ask
        XCTAssertNil(CheckinPlan.evening(now: at(22), inBedBy: "22:30", sessionRunning: false,
                                         lastAsked: nil, pending: nil, quiet: off, calendar: cal))
    }

    // MARK: buttons

    func testEveryButtonRoundTripsThroughItsIdentifier() {
        var seen = Set<String>()
        for q in CheckinQuestion.allCases {
            XCTAssertFalse(q.title.isEmpty)
            XCTAssertFalse(q.body.isEmpty)
            XCTAssertTrue((2...3).contains(q.answers.count), "\(q): a notification shows a few buttons")
            for choice in q.answers {
                let id = choice.action.identifier
                XCTAssertTrue(id.hasPrefix(CheckinAction.prefix))
                XCTAssertTrue(seen.insert(id).inserted, "duplicate \(id)")
                XCTAssertEqual(CheckinAction.parse(id), choice.action)
                XCTAssertEqual(choice.action.question, q)
                XCTAssertFalse(choice.action.thanks.isEmpty)
            }
        }
        XCTAssertEqual(Set(CheckinQuestion.allCases.map(\.category)).count, CheckinQuestion.allCases.count)
    }

    func testTheBedIsAskedFirstAndNotTwice() {
        XCTAssertEqual(CheckinQuestion.morningFirst(bedAnswered: false), .temperature)
        XCTAssertEqual(CheckinQuestion.morningFirst(bedAnswered: true), .rested)
        XCTAssertEqual(CheckinQuestion.temperature.answers.map(\.title),
                       ["Too cold", "Just right", "Too warm"])
    }

    func testOtherIdentifiersAreNotCheckins() {
        XCTAssertNil(CheckinAction.parse("SLEEPCTL_SNOOZE"))
        XCTAssertNil(CheckinAction.parse("SLEEPCTL_A.rested.superb"))
        XCTAssertNil(CheckinAction.parse("SLEEPCTL_A.drinks.7"))
        XCTAssertNil(CheckinAction.parse("SLEEPCTL_A.stress"))
        XCTAssertNil(CheckinAction.parse("com.apple.UNNotificationDefaultActionIdentifier"))
    }

    func testAnswersOnTheBoxsScales() {
        XCTAssertEqual(CheckinAction.restedScore("poor"), 3)
        XCTAssertEqual(CheckinAction.restedScore("ok"), 6)
        XCTAssertEqual(CheckinAction.restedScore("great"), 9)
        XCTAssertNil(CheckinAction.restedScore("meh"))
        XCTAssertEqual(CheckinAction.boxTemperature("cold"), "too_cold")
        XCTAssertEqual(CheckinAction.boxTemperature("right"), "right")
        XCTAssertEqual(CheckinAction.boxTemperature("warm"), "too_warm")
    }

    func testTheQuestionsFollowEachOther() {
        // the order was swapped on purpose: asked second, "How was the bed?" was rarely answered
        XCTAssertEqual(CheckinQuestion.temperature.next, .rested)
        XCTAssertNil(CheckinQuestion.rested.next)
        XCTAssertEqual(CheckinQuestion.drinks.next, .meal)
        XCTAssertEqual(CheckinQuestion.meal.next, .stress)
        XCTAssertNil(CheckinQuestion.stress.next)
        XCTAssertNil(CheckinQuestion.coffee.next)
    }
}
