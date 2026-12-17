import XCTest

final class SleepMathTests: XCTestCase {
    private let t0 = Date(timeIntervalSince1970: 1_800_000_000)

    // MARK: taps

    func testTwoQuickStepsBatchIntoOne() {
        var b = TapBatcher()
        XCTAssertTrue(b.add(1, fromLevel: -44, now: t0))
        XCTAssertTrue(b.add(1, fromLevel: -44, now: t0.addingTimeInterval(0.3)))
        XCTAssertEqual(b.pending, 2)
        XCTAssertEqual(b.previewLevel(from: -44), -24)
        let sent = b.take(fromLevel: -44, now: t0.addingTimeInterval(0.8))
        XCTAssertEqual(sent.steps, 2)
        XCTAssertGreaterThan(sent.deltaF, 3.5)
        XCTAssertEqual(b.pending, 0)
    }

    func testManyQuickStepsAreAllTakenNoRateLimit() {
        var b = TapBatcher()
        // a deliberate change is never limited: six quick steps, then six more at once
        for _ in 0..<6 { XCTAssertTrue(b.add(1, fromLevel: -44, now: t0)) }
        XCTAssertEqual(b.pending, 6)
        _ = b.take(fromLevel: -44, now: t0)
        for _ in 0..<6 { XCTAssertTrue(b.add(1, fromLevel: 16, now: t0.addingTimeInterval(2))) }
        XCTAssertEqual(b.pending, 6)
        XCTAssertEqual(b.waitS(now: t0.addingTimeInterval(2)), 0)
    }

    func testOppositeTapsCancel() {
        var b = TapBatcher()
        b.add(1, fromLevel: 0, now: t0)
        b.add(-1, fromLevel: 0, now: t0)
        XCTAssertEqual(b.pending, 0)
        XCTAssertEqual(b.take(fromLevel: 0, now: t0).steps, 0)
        XCTAssertTrue(b.sent.isEmpty)
    }

    func testNoStepsPastTheEndsOfTheDial() {
        var b = TapBatcher()
        XCTAssertFalse(b.add(1, fromLevel: 100, now: t0))
        XCTAssertFalse(b.add(-1, fromLevel: -100, now: t0))
    }

    // MARK: hypnogram

    func testSamplesBecomeStageSegments() {
        let s: [NightSample] = [
            NightSample(ts: "2026-12-13T23:00:00", stage: "awake"),
            NightSample(ts: "2026-12-13T23:05:00", stage: "light"),
            NightSample(ts: "2026-12-13T23:10:00", stage: "light"),
            NightSample(ts: "2026-12-13T23:15:00", stage: "deep"),
            NightSample(ts: "2026-12-13T23:20:00.123456", stage: "deep"),
            NightSample(ts: "2026-12-13T23:25:00", stage: "unknown"),
            NightSample(ts: "2026-12-13T23:30:00", stage: "rem"),
            NightSample(ts: "2026-12-13T23:35:00", stage: "rem"),
        ]
        let segs = Hypnogram.segments(s)
        XCTAssertEqual(segs.map(\.stage), [.awake, .light, .deep, .rem])
        XCTAssertEqual(segs[1].minutes, 10, accuracy: 0.01)          // 23:05 -> 23:15
        let t = Hypnogram.totals(segs)
        XCTAssertEqual(t[.rem] ?? 0, 5, accuracy: 0.01)
    }

    func testAGapInTheDataEndsASegment() {
        let s: [NightSample] = [
            NightSample(ts: "2026-12-14T01:00:00", stage: "light"),
            NightSample(ts: "2026-12-14T01:05:00", stage: "light"),
            NightSample(ts: "2026-12-14T02:05:00", stage: "light"),
            NightSample(ts: "2026-12-14T02:10:00", stage: "light"),
        ]
        let segs = Hypnogram.segments(s)
        XCTAssertEqual(segs.count, 2)
        XCTAssertEqual(Hypnogram.totals(segs)[.light] ?? 0, 10, accuracy: 0.01)
    }

    func testSamplesDecodeFromTheBox() throws {
        let json = """
        [{"ts":"2026-12-13T23:00:00","stage":"light","heart_rate":58.0,"hrv":null,
          "bed_temp_f":80.1,"room_temp_f":66.0}]
        """
        let v = try JSON.decoder.decode([NightSample].self, from: Data(json.utf8))
        XCTAssertEqual(v.first?.heartRate, 58)
        XCTAssertNil(v.first?.hrv)
        XCTAssertNotNil(Hypnogram.date(v.first?.ts))
    }

    // MARK: trends

    private func night(_ d: String, sleep: Double, eff: Double, wake: Double) -> NightBrief {
        var n = NightBrief()
        n.date = d
        n.totalSleepMin = sleep
        n.sleepEfficiency = eff
        n.wakeEvents = wake
        return n
    }

    func testWeekOverWeek() {
        var ns: [NightBrief] = []
        for i in 1...7 { ns.append(night(String(format: "2026-12-%02d", i), sleep: 360, eff: 0.80, wake: 4)) }
        for i in 8...14 { ns.append(night(String(format: "2026-12-%02d", i), sleep: 420, eff: 0.90, wake: 2)) }
        let t = Trends.weekOverWeek(ns.shuffled())
        let sleep = t.first { $0.label == "Sleep" }
        XCTAssertEqual(sleep?.now ?? 0, 7, accuracy: 0.001)
        XCTAssertEqual(sleep?.before ?? 0, 6, accuracy: 0.001)
        XCTAssertEqual(sleep?.better, true)
        XCTAssertEqual(t.first { $0.label == "Efficiency" }?.now ?? 0, 90, accuracy: 0.001)
        XCTAssertEqual(t.first { $0.label == "Wake-ups" }?.better, true)       // fewer is better
        XCTAssertNil(t.first { $0.label == "HRV" })                           // no data, no tile
    }

    func testOneWeekOnlyHasNoComparison() {
        let ns = (1...5).map { night(String(format: "2026-12-%02d", $0), sleep: 400, eff: 0.85, wake: 3) }
        let t = Trends.weekOverWeek(ns)
        XCTAssertNil(t.first?.before)
        XCTAssertNil(t.first?.better)
    }

    // MARK: evening

    func testWindDownTicksWhatTheBoxCanSee() throws {
        let json = """
        {"caffeine_cutoff":"14:00","caffeine_last":"16:30",
         "room":{"temp_f":67,"humidity":40,"co2_ppm":1200},
         "tonight":{"in_bed_by":"23:00","lights_down_by":"22:00"}}
        """
        let today = try JSON.decoder.decode(WatchToday.self, from: Data(json.utf8))
        let items = WindDown.items(today: today, alarmSet: true, now: t0)
        XCTAssertEqual(items.first { $0.id == "caffeine" }?.auto, false)
        XCTAssertEqual(items.first { $0.id == "alarm" }?.auto, true)
        XCTAssertEqual(items.first { $0.id == "air" }?.auto, false)
        XCTAssertNil(items.first { $0.id == "lights" }?.auto)
        XCTAssertEqual(items.first { $0.id == "lights" }?.title, "Lights down by 22:00")
    }

    func testWindDownWithoutData() {
        let items = WindDown.items(today: nil, alarmSet: false, now: t0)
        XCTAssertEqual(items.first { $0.id == "caffeine" }?.auto, true)
        XCTAssertNil(items.first { $0.id == "air" })
    }

    // MARK: alarm

    func testSleepOpportunity() {
        XCTAssertEqual(SleepWindow.opportunityMin(alarm: t0.addingTimeInterval(8 * 3600 + 600), now: t0), 490)
        XCTAssertNil(SleepWindow.opportunityMin(alarm: t0.addingTimeInterval(-60), now: t0))
        XCTAssertNil(SleepWindow.opportunityMin(alarm: nil, now: t0))
    }

    // MARK: coach + alerts decoding

    func testSleepWindowAdviceDecodes() throws {
        let json = """
        {"direction":"compress","recommended_tib_min":450,"change_min":-15,
         "rationale":"Efficiency 78% over 9 nights","confidence":0.7,"safety_notes":[],
         "eligible_nights":9,"tips":["Get up if awake 20 min"],"advisory_only":true}
        """
        let a = try JSON.decoder.decode(SleepWindowAdvice.self, from: Data(json.utf8))
        XCTAssertEqual(a.direction, "compress")
        XCTAssertEqual(a.recommendedTibMin, 450)
        XCTAssertEqual(a.confidence, "70%")
        XCTAssertEqual(a.tips?.count, 1)
    }

    func testAlertsDecode() throws {
        let json = """
        {"title":"Bed alert: water reservoir empty","body":"Refill and prime.","code":"reservoir_empty"}
        """
        let a = try JSON.decoder.decode(BedAlert.self, from: Data(json.utf8))
        XCTAssertEqual(a.key, "reservoir_empty")
        XCTAssertEqual(a.text, "Bed alert: water reservoir empty: Refill and prime.")
    }

    // MARK: alarm window

    func testTheAlarmIsNearWhileTheLightsComeUp() {
        let wake = t0.addingTimeInterval(3600)
        XCTAssertFalse(AlarmWindow.near(wake: wake, windowMin: 30, now: t0))                      // 60 min before
        XCTAssertTrue(AlarmWindow.near(wake: wake, windowMin: 30, now: wake.addingTimeInterval(-10 * 60)))
        XCTAssertTrue(AlarmWindow.near(wake: wake, windowMin: 30, now: wake.addingTimeInterval(-39 * 60)))
        XCTAssertTrue(AlarmWindow.near(wake: wake, windowMin: 30, now: wake.addingTimeInterval(50 * 60)))
        XCTAssertFalse(AlarmWindow.near(wake: wake, windowMin: 30, now: wake.addingTimeInterval(61 * 60)))
        XCTAssertFalse(AlarmWindow.near(wake: nil, windowMin: 30, now: t0))
    }

    func testASavedRingingStatusIsBelievedOnlyWhileFresh() throws {
        let ring = try JSON.decoder.decode(WakeAlert.self, from: Data(#"{"ringing": true}"#.utf8))
        let snoozed = try JSON.decoder.decode(WakeAlert.self,
                                              from: Data(#"{"snoozed_until": "07:09"}"#.utf8))
        let quiet = try JSON.decoder.decode(WakeAlert.self, from: Data(#"{"ringing": false}"#.utf8))
        XCTAssertTrue(AlarmWindow.ringing(ring, statusAt: t0, now: t0.addingTimeInterval(30)))
        XCTAssertTrue(AlarmWindow.ringing(snoozed, statusAt: t0, now: t0.addingTimeInterval(170)))
        // the status saved while it rang, read again at the next launch hours later
        XCTAssertFalse(AlarmWindow.ringing(ring, statusAt: t0, now: t0.addingTimeInterval(3 * 3600)))
        XCTAssertFalse(AlarmWindow.ringing(snoozed, statusAt: t0, now: t0.addingTimeInterval(10 * 60)))
        XCTAssertFalse(AlarmWindow.ringing(ring, statusAt: nil, now: t0))
        XCTAssertFalse(AlarmWindow.ringing(quiet, statusAt: t0, now: t0))
        XCTAssertFalse(AlarmWindow.ringing(nil, statusAt: t0, now: t0))
    }

    func testMorningLightOfferLastsAfterImAwake() {
        XCTAssertTrue(AlarmWindow.morningLightOn(wokeAt: t0, now: t0.addingTimeInterval(20 * 60)))
        XCTAssertFalse(AlarmWindow.morningLightOn(wokeAt: t0, now: t0.addingTimeInterval(50 * 60)))
        XCTAssertFalse(AlarmWindow.morningLightOn(wokeAt: nil, now: t0))
    }

    // MARK: the Watch's one button

    private func status(_ json: String) throws -> BedStatus {
        try JSON.decoder.decode(BedStatus.self, from: Data(json.utf8))
    }

    private func at(_ h: Int, _ m: Int) -> Date {
        Calendar.current.date(bySettingHour: h, minute: m, second: 0, of: t0)!
    }

    func testTheBedButtonSnoozesTheAlarm() throws {
        let s = try status(#"{"state":"wake_window","wake":{"wake_time":"07:36","window_min":30},"wake_alert":{"ringing":true}}"#)
        XCTAssertEqual(BedButton.action(status: s, now: at(7, 40), wokeAt: nil, lightsOffAt: nil), .snooze)
        // the lights rising before the alarm count too
        let rising = try status(#"{"state":"wake_window","wake":{"wake_time":"07:36","window_min":30}}"#)
        XCTAssertEqual(BedButton.action(status: rising, now: at(7, 15), wokeAt: nil, lightsOffAt: nil), .snooze)
    }

    func testTheBedButtonNeverEndsTheNight() throws {
        let s = try status(#"{"state":"maintenance","wake":{"wake_time":"07:36","window_min":30}}"#)
        XCTAssertEqual(BedButton.action(status: s, now: at(3, 10), wokeAt: nil, lightsOffAt: nil), .openNight)
    }

    func testTheBedButtonStartsTheNightAndTurnsTheMorningLightOff() throws {
        let idle = try status(#"{"state":"idle"}"#)
        XCTAssertEqual(BedButton.action(status: idle, now: at(22, 45), wokeAt: nil, lightsOffAt: nil), .goingToSleep)
        XCTAssertEqual(BedButton.action(status: idle, now: at(14, 0), wokeAt: nil, lightsOffAt: nil), .openApp)
        let woke = at(7, 30)
        XCTAssertEqual(BedButton.action(status: idle, now: at(7, 40), wokeAt: woke, lightsOffAt: nil), .lightsOff)
        XCTAssertEqual(BedButton.action(status: idle, now: at(7, 40), wokeAt: woke,
                                        lightsOffAt: at(7, 35)), .openApp)
        XCTAssertEqual(BedButton.action(status: nil, now: at(22, 0), wokeAt: nil, lightsOffAt: nil), .openApp)
    }
}
