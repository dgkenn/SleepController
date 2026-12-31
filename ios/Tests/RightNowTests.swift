import XCTest

final class RightNowTests: XCTestCase {
    private var cal: Calendar = {
        var c = Calendar(identifier: .gregorian)
        c.timeZone = TimeZone(identifier: "America/New_York")!
        return c
    }()

    private func at(_ h: Int, _ m: Int = 0, day: Int = 14) -> Date {
        cal.date(from: DateComponents(year: 2026, month: 12, day: day, hour: h, minute: m))!
    }

    private func today(_ more: String = "") throws -> WatchToday {
        let s = """
        {"tonight": {"in_bed_by": "23:00", "wake": "07:00"}, "caffeine_cutoff": "14:00",
         "daylight_min": 40, "daylight_goal_min": 60,
         "day_plan": {"call": "MAINTAIN", "headline": "Maintain: train as planned", "bed": "23:00",
                      "actions": ["Last caffeine by 14:00."],
                      "load": {"level": "steady", "text": "About your usual."}}\(more)}
        """
        return try JSON.decoder.decode(WatchToday.self, from: Data(s.utf8))
    }

    private func bed(_ s: String = #"{"state": "idle", "bed_prep": {"available": true, "active": false}}"#) throws -> BedStatus {
        try JSON.decoder.decode(BedStatus.self, from: Data(s.utf8))
    }

    private func id(_ now: Date, _ t: WatchToday?, _ s: BedStatus?, away: Bool = false) -> String? {
        RightNow.card(now: now, today: t, status: s, away: away, calendar: cal)?.id
    }

    func testOneThingAtEachHour() throws {
        let b = try bed()
        let t = try today()
        XCTAssertEqual(id(at(8), t, b), "plan")
        XCTAssertEqual(id(at(12, 45), t, b), "coffee")
        XCTAssertEqual(id(at(14, 5), t, b), "plan")
        XCTAssertEqual(id(at(20), t, b), "recap")
        XCTAssertEqual(id(at(21, 40), t, b), "prep")
        XCTAssertEqual(id(at(22, 30), t, b), "sleep")
        XCTAssertNil(id(at(13), nil, b))
        let night = try bed(#"{"state": "maintain", "session_mode": "night"}"#)
        if night.isSessionRunning { XCTAssertNil(id(at(23, 30), t, night)) }
    }

    func testWhatMattersMoreComesFirst() throws {
        let b = try bed()
        let nap = try today(#", "nap": {"suggest": true, "reason": "5 h short"}"#)
        XCTAssertEqual(id(at(13), nap, b), "nap")
        XCTAssertEqual(id(at(13), nap, b, away: true), "coffee", "no nap on the bed when you are out")
        XCTAssertEqual(id(at(15, 30), nap, b), "plan")
        var dark = try today()
        dark.daylightMin = 5
        XCTAssertEqual(id(at(11), dark, b), "light")
        var focus = try today()
        focus.energy = EnergyBrief(summary: nil, bestStart: "10:00", bestEnd: "11:45", dip: nil, warnings: nil)
        XCTAssertEqual(id(at(11), focus, b), "focus")
        XCTAssertEqual(id(at(11, 50), focus, b), "plan")
        var hard = try today()
        hard.dayPlan?.load?.level = "high"
        XCTAssertEqual(id(at(16), hard, b), "load")
        hard.dayPlan?.illness = true
        XCTAssertEqual(id(at(16), hard, b), "ill")
    }

    func testAwayNeverOffersTheBed() throws {
        let b = try bed()
        let t = try today()
        for h in [8, 13, 20, 21, 22, 23] {
            let c = RightNow.card(now: at(h, 45), today: t, status: b, away: true, calendar: cal)
            XCTAssertEqual(c?.action, RightNowCard.Action.none, "\(h)")
        }
    }

    func testTheRecapsBedtimeIsTheOneUsed() throws {
        let t = try today(#", "recap": {"text": "Late caffeine today, so aim for bed at 23:30, not 23:00.", "bed": "23:30", "quiet": false}"#)
        let c = RightNow.card(now: at(20), today: t, status: try bed(), away: false, calendar: cal)
        XCTAssertEqual(c?.line, "Late caffeine today, so aim for bed at 23:30, not 23:00.")
        XCTAssertEqual(id(at(21, 40), t, try bed()), "recap", "23:30 is still 110 min away")
        let prepping = try bed(#"{"state": "idle", "bed_prep": {"available": true, "active": true, "dial": 3}}"#)
        XCTAssertEqual(id(at(21, 55), try today(), prepping), "recap", "already getting ready")
    }

    func testZonesLine() {
        var l = TrainingLoad()
        XCTAssertNil(l.zonesLine)
        l.easyMin = 80
        l.hardMin = 12
        XCTAssertEqual(l.zonesLine, "Easy 80 min · moderate 0 · hard 12")
    }

    // MARK: heading home

    private func offer(_ now: Date, left: Date?, last: Date? = nil, bed b: String? = "23:00",
                       _ s: BedStatus? = nil) -> Bool {
        HeadingHome.shouldOffer(now: now, leftAt: left, lastOffered: last, bed: b, status: s, calendar: cal)
    }

    func testHeadingHomeNearBedtimeOffersOnce() throws {
        let left = at(18)
        XCTAssertTrue(offer(at(22), left: left, try bed()))
        XCTAssertTrue(offer(at(0, 30, day: 15), left: left, try bed()))
        XCTAssertFalse(offer(at(19), left: left, try bed()), "hours too early")
        XCTAssertFalse(offer(at(3, 30, day: 15), left: left, try bed()))
        XCTAssertFalse(offer(at(22), left: at(21, 50), try bed()), "only took the bins out")
        XCTAssertFalse(offer(at(22), left: nil, try bed()))
        XCTAssertFalse(offer(at(22), left: left, last: at(21, 40), try bed()))
        XCTAssertTrue(offer(at(22), left: left, last: at(22, day: 13), try bed()))
    }

    func testNoOfferWhenTheBedIsAlreadyBusy() throws {
        let on = try bed(#"{"state": "idle", "bed_prep": {"available": true, "active": true, "dial": 3}}"#)
        XCTAssertFalse(offer(at(22), left: at(18), on))
        XCTAssertFalse(offer(at(22), left: at(18), try bed(#"{"state": "idle"}"#)), "an older box")
        XCTAssertTrue(offer(at(22), left: at(18), bed: nil, nil))
        XCTAssertFalse(offer(at(19), left: at(12), bed: nil, nil))
    }

    func testOnlyItsOwnButtons() {
        XCTAssertEqual(HeadingHome.dial(for: HeadingHome.warmAction), 3)
        XCTAssertEqual(HeadingHome.dial(for: HeadingHome.coolAction), -3)
        XCTAssertNil(HeadingHome.dial(for: "sleepctl.snooze"))
    }
}

/// Every quarter hour of a day, with random, missing and broken fields from the box: the card
/// never crashes, never offers the bed when it can't be used, and always has something to say.
final class RightNowRandomDayTests: XCTestCase {
    private struct Dice: RandomNumberGenerator {
        var s: UInt64
        mutating func next() -> UInt64 {
            s = s &* 6364136223846793005 &+ 1442695040888963407
            return s ^ (s >> 29)
        }
    }

    func testRandomDays() throws {
        var cal = Calendar(identifier: .gregorian)
        cal.timeZone = TimeZone(identifier: "America/New_York")!
        var d = Dice(s: 20261231)
        let clocks: [String] = ["null", "\"23:00\"", "\"00:30\"", "\"21:15\"", "\"junk\"", "\"\"", "\"25:99\""]
        let numbers: [String] = ["null", "0", "35", "-4", "1e12"]
        let flags: [String] = ["null", "true", "false"]
        let levels: [String] = ["null", "\"high\"", "\"steady\"", "\"new_word\""]
        var seen = Set<String>()
        for _ in 0..<400 {
            let bed: String = clocks.randomElement(using: &d)!
            let best: String = clocks.randomElement(using: &d)!
            let light: String = numbers.randomElement(using: &d)!
            let goal: String = numbers.randomElement(using: &d)!
            let nap: String = flags.randomElement(using: &d)!
            let ill: String = flags.randomElement(using: &d)!
            let load: String = levels.randomElement(using: &d)!
            let recap: String = Bool.random(using: &d) ? "null" : "{\"text\": \"Late caffeine today.\", \"bed\": \(clocks.randomElement(using: &d)!), \"quiet\": false}"
            let json = """
            {"tonight": {"in_bed_by": \(bed), "wake": "07:00"}, "caffeine_cutoff": \(best),
             "daylight_min": \(light), "daylight_goal_min": \(goal), "recap": \(recap),
             "nap": {"suggest": \(nap)}, "energy": {"best_start": \(best), "best_end": "11:00"},
             "day_plan": {"headline": "Maintain", "illness": \(ill), "load": {"level": \(load)}}}
            """
            let t = try JSON.decoder.decode(WatchToday.self, from: Data(json.utf8))
            let prep: String = flags.randomElement(using: &d)!
            let b = try JSON.decoder.decode(BedStatus.self, from: Data(
                #"{"state": "idle", "bed_prep": {"available": \#(prep), "active": false}}"#.utf8))
            let away: Bool = Bool.random(using: &d)
            let start = cal.date(from: DateComponents(year: 2026, month: 3, day: Int.random(in: 6...9, using: &d)))!
            for q in 0..<96 {
                let now: Date = start.addingTimeInterval(Double(q) * 900)
                guard let c = RightNow.card(now: now, today: t, status: b, away: away, calendar: cal) else {
                    XCTFail("nothing to say at \(now): \(json)")
                    return
                }
                seen.insert(c.id)
                XCTAssertFalse(c.title.isEmpty)
                XCTAssertFalse(c.title.contains("Optional") || c.title.contains("nil"), c.title)
                if away { XCTAssertEqual(c.action, RightNowCard.Action.none, c.id) }
                if c.action == .prep { XCTAssertEqual(prep, "true", "only a bed that can") }
                if c.action == .nap { XCTAssertEqual(nap, "true") }
                _ = HeadingHome.shouldOffer(now: now, leftAt: start, lastOffered: nil, bed: t.recap?.bed,
                                            status: b, calendar: cal)
            }
        }
        XCTAssertEqual(seen, ["ill", "nap", "coffee", "light", "focus", "load", "plan", "prep", "recap", "sleep"])
    }
}
