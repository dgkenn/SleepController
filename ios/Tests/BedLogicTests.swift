import XCTest

/// The Bed tab's pure logic (Shared/BedLogic.swift) and the box's insight contract
/// (Shared/InsightFeed.swift): the replies decode whatever shape they come in, an insight's
/// button leads somewhere, the hero keeps its shape, the temperature read-out and every tap's
/// state line say the right thing, and the night screen shows when it should.
final class BedLogicTests: XCTestCase {
    private let t0 = Date(timeIntervalSince1970: 1_800_000_000)

    private var utc: Calendar {
        var c = Calendar(identifier: .gregorian)
        c.timeZone = TimeZone(identifier: "UTC")!
        return c
    }

    /// `hour` o'clock UTC on a fixed day.
    private func at(_ hour: Int, _ minute: Int = 0) -> Date {
        var c = DateComponents()
        c.year = 2026
        c.month = 12
        c.day = 16
        c.hour = hour
        c.minute = minute
        return utc.date(from: c)!
    }

    private func status(_ json: String) throws -> BedStatus {
        try JSON.decoder.decode(BedStatus.self, from: Data(json.utf8))
    }

    private func today(_ json: String) throws -> WatchToday {
        try JSON.decoder.decode(WatchToday.self, from: Data(json.utf8))
    }

    // MARK: /insights/now

    func testNowDecodes() {
        let n = InsightNow.decode(Data("""
        {"phase": "evening", "headline": "Wind down by 21:45", "detail": "You slept 6.1 h last night.",
         "primary_action": {"type": "open", "label": "Wind down", "target": "wind_down"}}
        """.utf8))
        XCTAssertEqual(n?.phase, "evening")
        XCTAssertEqual(n?.headline, "Wind down by 21:45")
        XCTAssertEqual(n?.detail, "You slept 6.1 h last night.")
        XCTAssertEqual(n?.primaryAction, InsightAction(type: "open", label: "Wind down", target: "wind_down"))
    }

    func testNowWithoutActionOrHeadline() {
        let plain = InsightNow.decode(Data(#"{"phase": "day", "headline": "On track", "detail": null}"#.utf8))
        XCTAssertEqual(plain?.headline, "On track")
        XCTAssertNil(plain?.detail)
        XCTAssertNil(plain?.primaryAction)
        // "none" and an action without a label are no button
        let none = InsightNow.decode(Data(#"{"headline": "Hi", "primary_action": {"type": "none", "label": "x"}}"#.utf8))
        XCTAssertNil(none?.primaryAction)
        let unlabeled = InsightNow.decode(Data(#"{"headline": "Hi", "primary_action": {"type": "open", "target": "alarm"}}"#.utf8))
        XCTAssertNil(unlabeled?.primaryAction)
        // nothing to show
        XCTAssertNil(InsightNow.decode(Data(#"{"phase": "day"}"#.utf8)))
        XCTAssertNil(InsightNow.decode(Data(#"{"headline": "  "}"#.utf8)))
        XCTAssertNil(InsightNow.decode(Data("[]".utf8)))
        XCTAssertNil(InsightNow.decode(Data("not json".utf8)))
    }

    // MARK: /insights/feed

    func testFeedDecodes() throws {
        let f = try XCTUnwrap(InsightFeed.decode(Data("""
        {"generated": "2026-12-16T07:00:00", "more": true, "items": [
          {"id": "late-caffeine", "kind": "action", "title": "Last coffee by 13:00",
           "body": "Late caffeine cost you deep sleep.", "why": "On 6 of 21 nights you had caffeine after 14:00.",
           "priority": 0.9, "confidence": 0.8, "source": "caffeine_review", "metric_key": "deep_min",
           "action": {"type": "start_experiment", "label": "Try it for two weeks", "target": "caffeine_cutoff"},
           "evidence": {"n": 21, "sentence": "Deep sleep was 14 min shorter on those nights."}},
          {"id": 12, "kind": "FINDING", "title": "HRV is up", "confidence": "high"},
          {"id": "c", "body": "Only a body."}
        ]}
        """.utf8)))
        XCTAssertEqual(f.generated, "2026-12-16T07:00:00")
        XCTAssertTrue(f.more)
        XCTAssertEqual(f.items.count, 3)
        let a = f.items[0]
        XCTAssertEqual(a.id, "late-caffeine")
        XCTAssertEqual(a.kind, "action")
        XCTAssertEqual(a.title, "Last coffee by 13:00")
        XCTAssertEqual(a.body, "Late caffeine cost you deep sleep.")
        XCTAssertEqual(a.priority, 0.9)
        XCTAssertEqual(a.confidence, "80%")                 // a share becomes a percentage
        XCTAssertEqual(a.metricKey, "deep_min")
        XCTAssertEqual(a.action?.type, "start_experiment")
        XCTAssertEqual(a.evidence?.n, 21)
        XCTAssertEqual(a.whyLines, ["On 6 of 21 nights you had caffeine after 14:00.",
                                    "Deep sleep was 14 min shorter on those nights.",
                                    "21 nights · confidence 80% · from caffeine review"])
        XCTAssertEqual(f.items[1].id, "12")                 // a numeric id becomes text
        XCTAssertEqual(f.items[1].kind, "finding")
        XCTAssertEqual(f.items[1].confidence, "high")
        XCTAssertTrue(f.items[1].whyLines == ["confidence high"])
        XCTAssertEqual(f.items[2].title, "Only a body.")    // a body alone is the title
        XCTAssertNil(f.items[2].body)
        XCTAssertEqual(f.items[2].kind, "info")
    }

    func testFeedSurvivesWrongTypesAndBadEntries() throws {
        let f = try XCTUnwrap(InsightFeed.decode(Data("""
        {"generated": 5, "more": 2, "items": [
          {"kind": "info", "title": "no id"},
          "just text",
          {"id": "ok", "title": "Fine", "priority": "0.5", "confidence": {"x": 1}, "action": "open",
           "evidence": [1, 2], "why": 7},
          {"id": "ok", "title": "A repeat"},
          {"id": "empty"}
        ]}
        """.utf8)))
        XCTAssertTrue(f.more)                               // a count of more counts as more
        XCTAssertEqual(f.items.count, 1)
        XCTAssertEqual(f.items[0].id, "ok")
        XCTAssertEqual(f.items[0].priority, 0.5)            // a number sent as text
        XCTAssertNil(f.items[0].confidence)
        XCTAssertNil(f.items[0].action)
        XCTAssertNil(f.items[0].evidence)
        XCTAssertEqual(f.items[0].why, "7")
        // a plain list instead of the envelope, an empty reply, and something else entirely
        XCTAssertEqual(InsightFeed.decode(Data(#"[{"id": 1, "title": "x"}]"#.utf8))?.items.count, 1)
        XCTAssertEqual(InsightFeed.decode(Data("{}".utf8))?.items.count, 0)
        XCTAssertNil(InsightFeed.decode(Data("3".utf8)))
    }

    func testFeedIDIsOnePathSegment() {
        XCTAssertEqual(InsightFeed.pathID("late-caffeine_2"), "late-caffeine_2")
        XCTAssertEqual(InsightFeed.pathID("a/b c?"), "a%2Fb%20c%3F")
    }

    func testMissingEndpointIsNotAnError() {
        XCTAssertTrue(APIError.http(404, "").endpointMissing)
        XCTAssertTrue(APIError.http(405, "").endpointMissing)
        XCTAssertFalse(APIError.http(500, "").endpointMissing)
        XCTAssertFalse(APIError.unreachable("x").endpointMissing)
    }

    // MARK: /status hold

    func testHoldDecodesAndNeverBreaksTheStatus() throws {
        let s = try status("""
        {"mode": "manual", "power_on": true,
         "hold": {"live": true, "status": "holding", "owner_level": 14, "reference_f": 85.2,
                  "measured_f": 84.6, "error_f": 0.6, "correcting": true, "level": 17,
                  "correction_levels": 3, "surface_age_min": 41}}
        """)
        XCTAssertEqual(s.hold?.referenceF, 85.2)
        XCTAssertEqual(s.hold?.measuredF, 84.6)
        XCTAssertEqual(s.hold?.correcting, true)
        XCTAssertEqual(s.hold?.status, "holding")
        XCTAssertEqual(s.hold?.holdingF, 85.2)
        // wrong shapes cost only the hold, never the status
        for bad in [#""hold": false"#, #""hold": "off""#, #""hold": [1]"#, #""hold": null"#,
                    #""hold": {"reference_f": "warm", "correcting": 1}"#] {
            let t = try status("{\"mode\": \"auto\", \(bad)}")
            XCTAssertEqual(t.mode, "auto", bad)
            XCTAssertNil(t.hold?.holdingF, bad)
        }
        // switched off, or still settling: nothing is being held yet
        XCTAssertNil(try status(#"{"hold": {"live": false, "reference_f": 85}}"#).hold?.holdingF)
        XCTAssertNil(try status(#"{"hold": {"live": true, "status": "settling"}}"#).hold?.holdingF)
        // and the cached copy (Store.lastStatus) survives a round trip
        let again = try JSON.decoder.decode(BedStatus.self, from: try JSON.encoder.encode(s))
        XCTAssertEqual(again.hold, s.hold)
    }

    // MARK: where a button leads

    private func route(_ type: String, _ target: String?, metric: String? = nil) -> InsightRoute {
        InsightRouter.route(InsightAction(type: type, label: "Go", target: target), metricKey: metric)
    }

    func testRoutes() {
        XCTAssertEqual(InsightRouter.route(nil), .nowhere)
        XCTAssertEqual(route("none", "alarm"), .nowhere)
        XCTAssertEqual(route("open", "alarm"), .screen(.alarm))
        XCTAssertEqual(route("open", "Wind-Down"), .screen(.windDown))
        XCTAssertEqual(route("open", "/check_in"), .screen(.checkin))
        XCTAssertEqual(route("open", "screen:control"), .screen(.control))
        XCTAssertEqual(route("open", "bedtime"), .goingToSleep)
        XCTAssertEqual(route("open", "data/trends"), .tab(.data, section: "trends"))
        XCTAssertEqual(route("open", "biomarkers"), .tab(.data, section: "biomarkers"))
        XCTAssertEqual(route("open", "data"), .tab(.data, section: nil))
        XCTAssertEqual(route("open", "today"), .tab(.today, section: nil))
        XCTAssertEqual(route("open", "settings"), .tab(.settings, section: nil))
        // unknown: your data; with a measure, its biomarkers
        XCTAssertEqual(route("open", "something_new"), .tab(.data, section: nil))
        XCTAssertEqual(route("open", "something_new", metric: "hrv"), .tab(.data, section: "biomarkers"))
        XCTAssertEqual(route("open", nil, metric: "hrv"), .tab(.data, section: "biomarkers"))
        XCTAssertEqual(route("open", nil), .nowhere)
        XCTAssertEqual(route("start_experiment", "cooler_bed"), .startExperiment("cooler_bed"))
        XCTAssertEqual(route("start_experiment", nil), .screen(.experiments))
        XCTAssertEqual(route("log", "caffeine"), .tab(.today, section: nil))
    }

    func testSheetsAndPushes() {
        XCTAssertTrue(BedScreen.alarm.isSheet)
        XCTAssertTrue(BedScreen.control.isSheet)
        XCTAssertFalse(BedScreen.windDown.isSheet)
        XCTAssertEqual(BedTab.allCases.map { (t: BedTab) -> String in t.title },
                       ["Bed", "Data", "Today", "Settings"])
    }

    // MARK: the hero

    func testHeroFallbackAtBedtimeOffersGoingToSleep() throws {
        let s = try status(#"{"state": "idle", "wake": {"wake_time": "07:00"}}"#)
        let t = try today(#"{"tonight": {"in_bed_by": "22:45"}}"#)
        let h = Hero.fallback(phase: .bedtime, today: t, status: s, away: false, checkinDue: false,
                              lastNightH: nil, now: at(22, 20), calendar: utc)
        XCTAssertEqual(h.eyebrow, "Bedtime")
        XCTAssertEqual(h.headline, "Bed in 25 min")
        XCTAssertEqual(h.detail, "Alarm 07:00 · 8 h 40 min of sleep if you're in bed now")
        XCTAssertEqual(h.actions.map { (a: HeroAction) -> String in a.id }, ["day.sleep"])
        XCTAssertEqual(h.actions.first?.route, .goingToSleep)
        XCTAssertFalse(h.fromBox)
        // past the bedtime, and without an alarm
        let late = Hero.fallback(phase: .bedtime, today: t, status: nil, away: true, checkinDue: false,
                                 lastNightH: nil, now: at(23, 30), calendar: utc)
        XCTAssertEqual(late.eyebrow, "Bedtime · away")
        XCTAssertEqual(late.headline, "Bedtime was 22:45")
        XCTAssertEqual(late.detail, "No alarm set.")
    }

    func testHeroFallbackThroughTheDay() throws {
        let ready = try today("""
        {"readiness": {"score": 82.4, "call": "Ready", "advice": "a good day for a hard session"},
         "day_plan": {"label": "Push", "headline": "Push today", "suggestion": "Intervals"},
         "caffeine_cutoff": "14:00", "daylight_min": 12, "daylight_goal_min": 30,
         "tonight": {"in_bed_by": "22:45", "lights_down_by": "21:45"}}
        """)
        let morning = Hero.fallback(phase: .morning, today: ready, status: nil, away: false,
                                    checkinDue: true, lastNightH: 7.2, now: at(7), calendar: utc)
        XCTAssertEqual(morning.headline, "Ready · 82")
        XCTAssertEqual(morning.detail, "A good day for a hard session")
        XCTAssertEqual(morning.actions.first?.id, "hero.checkin")
        XCTAssertEqual(morning.actions.first?.route, .screen(.checkin))
        let noCheckin = Hero.fallback(phase: .morning, today: ready, status: nil, away: false,
                                      checkinDue: false, lastNightH: 7.2, now: at(7), calendar: utc)
        XCTAssertEqual(noCheckin.actions.first?.route, .screen(.plan))
        let bare = Hero.fallback(phase: .morning, today: nil, status: nil, away: false,
                                 checkinDue: false, lastNightH: 7.2, now: at(7), calendar: utc)
        XCTAssertEqual(bare.headline, "Good morning")
        XCTAssertEqual(bare.detail, "7.2 h of sleep last night.")
        XCTAssertEqual(bare.actions.first?.route, .screen(.lastNight))

        let day = Hero.fallback(phase: .day, today: ready, status: nil, away: false, checkinDue: false,
                                lastNightH: nil, now: at(12), calendar: utc)
        XCTAssertEqual(day.headline, "Push today")
        XCTAssertEqual(day.detail, "Intervals · Caffeine until 14:00")
        let plain = try today(#"{"caffeine_cutoff": "14:00", "daylight_min": 12, "daylight_goal_min": 30}"#)
        let noPlan = Hero.fallback(phase: .day, today: plain, status: nil, away: false, checkinDue: false,
                                   lastNightH: nil, now: at(12), calendar: utc)
        XCTAssertEqual(noPlan.headline, "Caffeine until 14:00")
        XCTAssertEqual(noPlan.detail, "2 h 0 min left · Daylight 12 of 30 min")
        XCTAssertEqual(noPlan.actions.first?.route, .tab(.today, section: nil))
        let past = Hero.fallback(phase: .day, today: plain, status: nil, away: false, checkinDue: false,
                                 lastNightH: nil, now: at(15), calendar: utc)
        XCTAssertEqual(past.headline, "No more caffeine today (past 14:00)")
        // in the morning an afternoon cutoff is still ahead (it used to read as yesterday's)
        XCTAssertEqual(Hero.minutesUntilToday("14:00", now: at(10, 30), calendar: utc), 210)
        XCTAssertEqual(Hero.minutesUntilToday("14:00", now: at(15), calendar: utc), -60)
        XCTAssertNil(Hero.minutesUntilToday("soon", now: at(10), calendar: utc))

        let evening = Hero.fallback(phase: .evening, today: ready, status: nil, away: false,
                                    checkinDue: false, lastNightH: nil, now: at(20, 45), calendar: utc,
                                    clock: { (s: String) -> String in "<\(s)>" })
        XCTAssertEqual(evening.headline, "In bed by <22:45>")
        XCTAssertEqual(evening.detail, "in 2 h 0 min · lights down <21:45>")
        XCTAssertEqual(evening.actions.first?.route, .screen(.windDown))

        let night = Hero.fallback(phase: .night, today: nil, status: try status(#"{"state": "maintenance"}"#),
                                  away: false, checkinDue: false, lastNightH: nil, now: at(3), calendar: utc)
        XCTAssertEqual(night.headline, "Asleep")
        XCTAssertEqual(night.detail, "No alarm set.")
        XCTAssertEqual(night.actions.first?.route, .screen(.cantSleep))
        // every phase has a headline, a detail and a button: the card never changes shape
        for p in [DayPhase.morning, .day, .evening, .bedtime, .night] {
            let h = Hero.fallback(phase: p, today: nil, status: nil, away: false, checkinDue: false,
                                  lastNightH: nil, now: at(12), calendar: utc)
            XCTAssertFalse(h.headline.isEmpty, p.rawValue)
            XCTAssertFalse(h.detail.isEmpty, p.rawValue)
            XCTAssertEqual(h.actions.count, 1, p.rawValue)
        }
    }

    func testHeroPrefersTheBoxAndKeepsGoingToSleepAtBedtime() {
        let sleep = HeroAction(id: "day.sleep", label: "Going to sleep", icon: "moon.zzz.fill",
                               route: .goingToSleep)
        let base = HeroContent(eyebrow: "Bedtime", headline: "Bed in 25 min", detail: "Alarm 07:00",
                               actions: [sleep])
        // no insight: the day's own card
        XCTAssertEqual(Hero.content(insight: nil, fallback: base, phase: .bedtime, sessionRunning: false), base)
        // the box's words; its button first, "Going to sleep" still there
        let now = InsightNow(phase: "bedtime", headline: "Cooler tonight", detail: "It was warm last night.",
                             primaryAction: InsightAction(type: "open", label: "See why", target: "data/trends"))
        let c = Hero.content(insight: now, fallback: base, phase: .bedtime, sessionRunning: false)
        XCTAssertEqual(c.eyebrow, "Bedtime")
        XCTAssertEqual(c.headline, "Cooler tonight")
        XCTAssertEqual(c.detail, "It was warm last night.")
        XCTAssertTrue(c.fromBox)
        XCTAssertEqual(c.actions.map { (a: HeroAction) -> String in a.id }, ["hero.action", "day.sleep"])
        XCTAssertEqual(c.actions.first?.route, .tab(.data, section: "trends"))
        // by day only the box's button
        let day = Hero.content(insight: now, fallback: base, phase: .day, sessionRunning: false)
        XCTAssertEqual(day.actions.map { (a: HeroAction) -> String in a.id }, ["hero.action"])
        // the box's own "go to sleep" is the one button, under the id the tests know
        let bed = InsightNow(headline: "Time for bed",
                             primaryAction: InsightAction(type: "open", label: "Going to sleep", target: "bedtime"))
        let b = Hero.content(insight: bed, fallback: base, phase: .bedtime, sessionRunning: false)
        XCTAssertEqual(b.actions.map { (a: HeroAction) -> String in a.id }, ["day.sleep"])
        // no button from the box: the day's own stays
        let quiet = Hero.content(insight: InsightNow(headline: "All good"), fallback: base, phase: .bedtime,
                                 sessionRunning: false)
        XCTAssertEqual(quiet.actions, [sleep])
        XCTAssertEqual(quiet.detail, "")
        // never "Going to sleep" while a night runs
        let running = Hero.content(insight: bed, fallback: base, phase: .night, sessionRunning: true)
        XCTAssertTrue(running.actions.isEmpty)
    }

    func testAlertTakesTheHeroOverAtItsSize() {
        let base = HeroContent(eyebrow: "Today", headline: "On track", detail: "x",
                               actions: [HeroAction(id: "hero.today", label: "Log", icon: "sun.max",
                                                    route: .tab(.today, section: nil))])
        let a = Hero.alert(title: "Water tank low", message: " Refill it. ", more: 1, base: base)
        XCTAssertTrue(a.alert)
        XCTAssertEqual(a.eyebrow, "Bed alert · 1 more")
        XCTAssertEqual(a.headline, "Water tank low")
        XCTAssertEqual(a.detail, "Refill it.")
        XCTAssertEqual(a.actions, base.actions)
        XCTAssertFalse(Hero.alert(title: "Pod offline", message: nil, more: 0, base: base).detail.isEmpty)
        XCTAssertEqual(BedTop.now(alarmNear: true, offline: true, alerts: 2), .alarm)
        XCTAssertEqual(BedTop.now(alarmNear: false, offline: true, alerts: 2), .offline)
        XCTAssertEqual(BedTop.now(alarmNear: false, offline: false, alerts: 2), .alert)
        XCTAssertEqual(BedTop.now(alarmNear: false, offline: false, alerts: 0), .hero)
    }

    // MARK: the temperature read-out

    func testDegreesAndEta() {
        XCTAssertEqual(BedReadout.deg(85.24), "85.2°F")
        XCTAssertEqual(BedReadout.deg(86.0), "86°F")
        XCTAssertEqual(BedReadout.deg(85.96), "86°F")
        XCTAssertNil(BedReadout.etaMin(fromF: 85.0, toF: 85.3))            // there already
        XCTAssertEqual(BedReadout.etaMin(fromF: 80, toF: 84), 8)           // warming: 2 min per °F
        XCTAssertEqual(BedReadout.etaMin(fromF: 84, toF: 80), 12)          // cooling: 3 min per °F
        XCTAssertEqual(BedReadout.etaMin(fromF: 55, toF: 110), 90)         // capped
        XCTAssertEqual(BedReadout.etaMin(fromF: 85.0, toF: 85.5), 1)
    }

    func testNowLine() throws {
        XCTAssertEqual(BedReadout.nowLine(status: nil, shownLevel: nil, powerOn: true), "Connecting to the bed…")
        XCTAssertEqual(BedReadout.nowLine(status: nil, shownLevel: 10, powerOn: false), "The bed is off.")
        // level 10 = 84 °F water, level 20 = 87 °F
        let s = try status(#"{"bed_now": {"now_level": 10, "heading_level": 20, "heading_f": 87}}"#)
        XCTAssertEqual(BedReadout.nowLine(status: s, shownLevel: 20, powerOn: true),
                       "Bed now 84°F → heading to 87°F · ~6 min")
        // a tap shows at once: the dial's level is the target
        XCTAssertEqual(BedReadout.nowLine(status: s, shownLevel: 10, powerOn: true),
                       "Bed now 84°F · holding steady")
        XCTAssertEqual(BedReadout.nowLine(status: s, shownLevel: -40, powerOn: true),
                       "Bed now 84°F → heading to 72°F · ~36 min")
        // a measured cover surface is not the water
        let measured = try status(#"{"bed_now": {"now_f": 91.3, "now_measured": true, "heading_f": 87}}"#)
        XCTAssertNil(BedReadout.waterNowF(measured.bedNow))
        XCTAssertEqual(BedReadout.nowLine(status: measured, shownLevel: nil, powerOn: true), "Heading to 87°F")
        let unmeasured = try status(#"{"bed_now": {"now_f": 85.2, "heading_f": 86}}"#)
        XCTAssertEqual(BedReadout.nowLine(status: unmeasured, shownLevel: nil, powerOn: true),
                       "Bed now 85.2°F → heading to 86°F · ~2 min")
        XCTAssertEqual(BedReadout.nowLine(status: try status("{}"), shownLevel: nil, powerOn: true),
                       "Waiting for the bed's temperature…")
    }

    func testWhoIsInControl() {
        let holding = HoldInfo(live: true, status: "holding", referenceF: 85.2, correcting: false)
        let fixing = HoldInfo(live: true, status: "holding", referenceF: 85.2, correcting: true)
        XCTAssertEqual(BedReadout.ownerLine(mode: "auto", powerOn: true, holdUntil: nil, hold: nil),
                       "Auto: Autopilot is steering the bed")
        XCTAssertEqual(BedReadout.ownerLine(mode: "auto", powerOn: true, holdUntil: "11:04 pm", hold: nil),
                       "Yours until 11:04 pm, then Auto")
        XCTAssertEqual(BedReadout.ownerLine(mode: "auto", powerOn: true, holdUntil: "11:04 pm", hold: holding),
                       "Yours until 11:04 pm, then Auto · steady at 85.2°F")
        // a change made on the Watch or the Pod: the box holds it, this phone has no end time
        XCTAssertEqual(BedReadout.ownerLine(mode: "auto", powerOn: true, holdUntil: nil,
                                            hold: HoldInfo(live: true, status: "holding", ownerLevel: 14,
                                                           referenceF: 85.2)),
                       "Your setting is held steady at 85.2°F, then Auto")
        XCTAssertEqual(BedReadout.ownerLine(mode: "auto", powerOn: true, holdUntil: nil,
                                            hold: HoldInfo(live: true, status: "settling", ownerLevel: 14)),
                       "Your setting is held for now, then Auto")
        XCTAssertEqual(BedReadout.ownerLine(mode: "auto", powerOn: true, holdUntil: nil,
                                            hold: HoldInfo(live: true, status: "no owner setting")),
                       "Auto: Autopilot is steering the bed")
        XCTAssertEqual(BedReadout.ownerLine(mode: "manual", powerOn: true, holdUntil: nil, hold: holding),
                       "Manual: holds steady at 85.2°F")
        XCTAssertEqual(BedReadout.ownerLine(mode: "manual", powerOn: true, holdUntil: nil, hold: fixing),
                       "Manual: holds steady at 85.2°F · correcting")
        XCTAssertEqual(BedReadout.ownerLine(mode: "manual", powerOn: true, holdUntil: nil,
                                            hold: HoldInfo(live: true, status: "settling")),
                       "Manual: settling, then held steady")
        XCTAssertEqual(BedReadout.ownerLine(mode: "manual", powerOn: true, holdUntil: nil,
                                            hold: HoldInfo(live: false, referenceF: 85.2)),
                       "Manual: the bed stays where you set it")
        XCTAssertEqual(BedReadout.ownerLine(mode: "manual", powerOn: true, holdUntil: nil, hold: nil),
                       "Manual: the bed stays where you set it")
        XCTAssertEqual(BedReadout.ownerLine(mode: "view", powerOn: true, holdUntil: "11:04 pm", hold: holding),
                       "View only: nothing is sent to the bed")
        XCTAssertEqual(BedReadout.ownerLine(mode: "manual", powerOn: false, holdUntil: nil, hold: holding),
                       "Bed off · turn it on under Control")
    }

    func testRoomLine() throws {
        let s = try status(#"{"room": {"f": 66.2, "usual_f": 68.4, "bias_f": 0.5}}"#)
        XCTAssertEqual(BedReadout.roomLine(s.room), "Room 66°F · 2° colder than usual · bed +0.5°F for it")
        XCTAssertNil(BedReadout.roomLine(nil))
        XCTAssertEqual(BedReadout.roomLine(try status(#"{"room": {"f": 68}}"#).room), "Room 68°F")
    }

    // MARK: every tap confirmed

    func testDialLineGoesFromTapToApplied() {
        func phase(_ pending: Int, _ sending: Bool, _ awaiting: Bool, _ applied: Bool,
                   _ failure: String? = nil) -> SendPhase {
            SendLine.dial(pending: pending, sending: sending, awaitingBed: awaiting, applied: applied,
                          failure: failure)
        }
        XCTAssertEqual(phase(0, false, false, false), .idle)
        XCTAssertEqual(phase(2, false, false, false), .queued(2))
        XCTAssertEqual(phase(0, true, true, false), .sending)
        XCTAssertEqual(phase(0, false, true, false), .sent)
        XCTAssertEqual(phase(0, false, false, true), .applied)
        XCTAssertEqual(phase(0, false, false, false, SendLine.unreachable), .failed(SendLine.unreachable))
        // a new tap comes before an old outcome
        XCTAssertEqual(phase(-1, false, false, true, SendLine.unreachable), .queued(-1))
        XCTAssertEqual(SendLine.text(.idle), "")
        XCTAssertEqual(SendLine.text(.queued(2)), "+2 · Sending…")
        XCTAssertEqual(SendLine.text(.queued(-3)), "-3 · Sending…")
        XCTAssertEqual(SendLine.text(.sending), "Sending…")
        XCTAssertEqual(SendLine.text(.sent), "Sent")
        XCTAssertEqual(SendLine.text(.applied), "Bed applied ✓")
        XCTAssertEqual(SendLine.text(.failed(SendLine.unreachable)), "Didn't reach the bed")
        XCTAssertTrue(SendPhase.failed("x").isFailed)
        XCTAssertFalse(SendPhase.sent.isFailed)
        XCTAssertTrue(SendPhase.sending.inFlight)
        XCTAssertFalse(SendPhase.queued(1).inFlight)
    }

    func testFailureReasons() {
        XCTAssertEqual(SendLine.reason(APIError.unreachable("timed out")), SendLine.unreachable)
        XCTAssertEqual(SendLine.reason(APIError.http(422, "no")), SendLine.refused)
        XCTAssertEqual(SendLine.reason(URLError(.timedOut)), SendLine.unreachable)
    }

    // MARK: connection

    func testConnectionPill() {
        XCTAssertEqual(ConnectionStatus.link(unreachable: true, failing: true, place: .home), .offline)
        XCTAssertEqual(ConnectionStatus.link(unreachable: false, failing: true, place: .home), .trouble)
        XCTAssertEqual(ConnectionStatus.link(unreachable: false, failing: false, place: .home), .home)
        XCTAssertEqual(ConnectionStatus.link(unreachable: false, failing: false, place: .away), .away)
        XCTAssertEqual(ConnectionStatus.link(unreachable: false, failing: false, place: .unknown), .connected)
        XCTAssertEqual(ConnectionStatus.label(.offline), "Offline")
        XCTAssertEqual(ConnectionStatus.label(.home), "Home")
        // fresh numbers say nothing; older ones say how old
        XCTAssertNil(ConnectionStatus.freshness(lastUpdated: nil, now: t0))
        XCTAssertNil(ConnectionStatus.freshness(lastUpdated: t0.addingTimeInterval(-12), now: t0))
        XCTAssertEqual(ConnectionStatus.freshness(lastUpdated: t0.addingTimeInterval(-45), now: t0), "45 s ago")
        XCTAssertEqual(ConnectionStatus.freshness(lastUpdated: t0.addingTimeInterval(-150), now: t0), "2 min ago")
        XCTAssertEqual(ConnectionStatus.freshness(lastUpdated: t0.addingTimeInterval(-7300), now: t0), "2 h ago")
    }

    // MARK: night mode

    func testNightScreen() {
        func shows(_ phase: DayPhase, alarm: Bool = false, offline: Bool = false, full: Date? = nil,
                   sheet: Bool = false) -> Bool {
            NightMode.showsNightScreen(phase: phase, alarmNear: alarm, offline: offline, fullSince: full,
                                       sheetOpen: sheet, now: t0)
        }
        XCTAssertTrue(shows(.night))
        XCTAssertFalse(shows(.bedtime))
        XCTAssertFalse(shows(.night, alarm: true))          // the alarm's buttons come first
        XCTAssertFalse(shows(.night, offline: true))        // the offline card
        // "Full app" lasts five minutes, then the night screen is back
        XCTAssertFalse(shows(.night, full: t0.addingTimeInterval(-60)))
        XCTAssertTrue(shows(.night, full: t0.addingTimeInterval(-NightMode.fullAppS)))
        // never pulled away from an open sheet
        XCTAssertFalse(shows(.night, full: t0.addingTimeInterval(-900), sheet: true))
        XCTAssertTrue(shows(.night, sheet: true))
    }

    // MARK: the More list

    func testMoreRows() {
        func ids(_ phase: DayPhase, running: Bool = false, checkin: Bool = false, last: Double? = 7.2,
                 done: Int = 5, hidden: Bool = false) -> [String] {
            BedMore.rows(phase: phase, sessionRunning: running, checkinDue: checkin, lastNightH: last,
                         planLabel: "Push", setupDone: done, setupTotal: 5, setupHidden: hidden)
                .map { (r: MoreRow) -> String in r.id }
        }
        XCTAssertEqual(ids(.morning, checkin: true),
                       ["more.checkin", "home.lastNight", "more.plan", "more.session", "more.windDown", "more.breathe"])
        XCTAssertEqual(ids(.day, last: nil), ["more.plan", "more.session", "more.windDown", "more.breathe"])
        XCTAssertEqual(ids(.evening),
                       ["more.session", "more.windDown", "more.breathe", "more.plan", "home.lastNight"])
        XCTAssertEqual(ids(.night, running: true),
                       ["more.session", "more.cantSleep", "more.breathe", "home.lastNight"])
        // setup shows until it is done or hidden
        XCTAssertEqual(ids(.day, last: nil, done: 3).last, "more.setup")
        XCTAssertFalse(ids(.day, done: 3, hidden: true).contains("more.setup"))
        let rows = BedMore.rows(phase: .day, sessionRunning: false, checkinDue: false, lastNightH: 7.2,
                                planLabel: "Push", setupDone: 3, setupTotal: 5, setupHidden: false)
        XCTAssertEqual(rows.first?.value, "7.2 h")
        XCTAssertEqual(rows.last?.value, "3 of 5")
        XCTAssertEqual(Set(rows.map { (r: MoreRow) -> String in r.id }).count, rows.count)
        let session: MoreRow? = rows.first(where: { (r: MoreRow) -> Bool in r.id == "more.session" })
        XCTAssertEqual(session?.title, "Going to sleep")
    }

    func testLastNightIsTheNewestDatedNight() throws {
        let nights = try JSON.decoder.decode([NightBrief].self, from: Data("""
        [{"date": "2026-12-14", "total_sleep_min": 400}, {"date": "2026-12-15", "total_sleep_min": 450},
         {"total_sleep_min": 999}, {"date": "2026-12-13", "total_sleep_min": 300}]
        """.utf8))
        XCTAssertEqual(BedMore.lastNight(nights)?.date, "2026-12-15")
        XCTAssertEqual(BedMore.lastNightHours(nights), 7.5)
        XCTAssertNil(BedMore.lastNight([]))
        XCTAssertNil(BedMore.lastNightHours([]))
    }

    /// The hero's button changed under the finger: "Wind down" became "Going to sleep".
    func testAButtonThatJustChangedDoesNotStartTheNight() {
        XCTAssertFalse(HeroTap.accepts(.goingToSleep, shownFor: 0))
        XCTAssertFalse(HeroTap.accepts(.goingToSleep, shownFor: 0.8))
        XCTAssertFalse(HeroTap.accepts(.startExperiment("x"), shownFor: 0.8))
        XCTAssertTrue(HeroTap.accepts(.goingToSleep, shownFor: HeroTap.settleS))
        XCTAssertTrue(HeroTap.accepts(.goingToSleep, shownFor: Date().timeIntervalSince(.distantPast)))
        XCTAssertTrue(HeroTap.accepts(.goingToSleep, shownFor: -5), "the clock was set back")
        XCTAssertTrue(HeroTap.accepts(.screen(.windDown), shownFor: 0))
    }

    /// A session started and stopped by day is a newer night without sleep: the row for the real
    /// one vanished (the iPhone lane, 2026-12-31).
    func testAnEmptyNewerNightDoesNotHideLastNight() throws {
        func nights(_ json: String) throws -> [NightBrief] {
            try JSON.decoder.decode([NightBrief].self, from: Data(json.utf8))
        }
        let real = #"{"date": "2026-12-30", "total_sleep_min": 450}"#
        for empty in [#"{"date": "2026-12-31"}"#, #"{"date": "2026-12-31", "total_sleep_min": 0}"#] {
            let n = try nights("[\(empty), \(real)]")
            XCTAssertEqual(BedMore.lastSlept(n)?.date, "2026-12-30")
            XCTAssertEqual(BedMore.lastNightHours(n), 7.5)
        }
        // across the new year, and never a night from days ago
        XCTAssertEqual(BedMore.lastNightHours(try nights(#"[{"date": "2027-01-01"}, {"date": "2026-12-31", "total_sleep_min": 420}]"#)), 7)
        XCTAssertNil(BedMore.lastNightHours(try nights(#"[{"date": "2027-01-03"}, {"date": "2026-12-31", "total_sleep_min": 420}]"#)))
    }
}
