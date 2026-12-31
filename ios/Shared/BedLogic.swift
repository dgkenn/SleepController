import Foundation

// Pure logic behind the Bed tab (App/Views/BedView.swift, TempControl.swift, NightViews.swift):
// where an insight's button leads, the one hero card, the temperature read-out, each tap's
// "Sending… → Sent → Bed applied ✓" line, the connection pill, when the night screen shows, and
// the compact "More" list. Foundation only, covered by Tests/BedLogicTests.swift. Views read
// these; they decide nothing themselves.

// MARK: - tabs and screens

/// The app's tabs, in order.
public enum BedTab: String, Sendable, CaseIterable {
    case bed, data, today, settings

    public var title: String {
        switch self {
        case .bed: return "Bed"
        case .data: return "Data"
        case .today: return "Today"
        case .settings: return "Settings"
        }
    }
}

/// What the Bed tab can open: `alarm` and `control` as sheets, the rest as detail screens.
public enum BedScreen: String, Sendable, CaseIterable, Hashable {
    case alarm, control, checkin, setup, lastNight, windDown, breathe, plan, session, cantSleep
    case experiments, bedReport

    /// Presented as a sheet over the Bed tab (the others are pushed).
    public var isSheet: Bool { self == .alarm || self == .control }
}

// MARK: - where an insight's button leads

public enum InsightRoute: Equatable, Sendable {
    case nowhere
    /// Another tab; `section` names a Data section (trends, biomarkers, drivers, ...).
    case tab(BedTab, section: String?)
    case screen(BedScreen)
    /// Start the experiment with this template key.
    case startExperiment(String)
    case goingToSleep
}

public enum InsightRouter {
    /// "Wind-Down", "/wind down" -> "wind_down".
    static func norm(_ s: String?) -> String {
        var t: String = (s ?? "").lowercased().trimmingCharacters(in: .whitespacesAndNewlines)
        while t.hasPrefix("/") { t.removeFirst() }
        t = t.replacingOccurrences(of: "-", with: "_")
        t = t.replacingOccurrences(of: " ", with: "_")
        return t
    }

    private static let sleepWords: Set<String> = ["bedtime", "sleep", "going_to_sleep", "go_to_sleep",
                                                  "start_night", "induce"]

    private static let screens: [String: BedScreen] = [
        "alarm": .alarm, "wake": .alarm, "alarm_editor": .alarm, "set_alarm": .alarm,
        "control": .control, "mode": .control, "power": .control,
        "checkin": .checkin, "check_in": .checkin, "morning_checkin": .checkin,
        "setup": .setup, "set_up": .setup,
        "last_night": .lastNight, "lastnight": .lastNight, "night": .lastNight,
        "wind_down": .windDown, "winddown": .windDown,
        "breathe": .breathe, "breathing": .breathe,
        "plan": .plan, "day_plan": .plan, "dayplan": .plan, "energy": .plan,
        "session": .session, "tonight": .session,
        "cant_sleep": .cantSleep, "cantsleep": .cantSleep,
        "experiments": .experiments, "experiment": .experiments,
    ]

    /// A Data section's name ("" = the tab as it stands).
    private static let dataSections: [String: String] = [
        "data": "", "datacenter": "", "dashboard": "",
        "trends": "trends", "trend": "trends",
        "biomarkers": "biomarkers", "biomarker": "biomarkers", "metric": "biomarkers",
        "drivers": "drivers", "what_moves_you": "drivers", "driver": "drivers",
        "records": "records", "report": "lastNight", "last_night_report": "lastNight",
    ]

    private static let tabs: [String: BedTab] = [
        "bed": .bed, "home": .bed, "temperature": .bed, "dial": .bed,
        "today": .today, "log": .today, "caffeine": .today, "mood": .today, "meal": .today,
        "movement": .today, "nap": .today, "travel": .today,
        "settings": .settings, "notifications": .settings, "permissions": .settings,
    ]

    /// Where the action leads. `metricKey` (the insight's measure) sends an unknown target to
    /// the Data tab's biomarkers.
    public static func route(_ action: InsightAction?, metricKey: String? = nil) -> InsightRoute {
        guard let a = action else { return .nowhere }
        let target: String = norm(a.target)
        switch a.type {
        case "", "none":
            return .nowhere
        case "start_experiment", "experiment":
            let key: String = (a.target ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
            return key.isEmpty ? .screen(.experiments) : .startExperiment(key)
        case "log":
            return .tab(.today, section: nil)
        default:
            return open(target, metricKey: metricKey)
        }
    }

    static func open(_ target: String, metricKey: String?) -> InsightRoute {
        let hasMetric: Bool = !(metricKey ?? "").isEmpty
        if target.isEmpty {
            return hasMetric ? .tab(.data, section: "biomarkers") : .nowhere
        }
        // "data/trends", "screen:alarm", "metric.hrv": the whole thing, then its last and first part
        var names: [String] = [target]
        let pieces = target.split(whereSeparator: { (c: Character) -> Bool in c == "/" || c == ":" || c == "." })
        let parts: [String] = pieces.map { (p: Substring) -> String in String(p) }
        if parts.count > 1 {
            if let l = parts.last { names.append(l) }
            if let f = parts.first { names.append(f) }
        }
        for n in names {
            if sleepWords.contains(n) { return .goingToSleep }
            if let s = screens[n] { return .screen(s) }
            if let sec = dataSections[n] { return .tab(.data, section: sec.isEmpty ? nil : sec) }
            if let t = tabs[n] { return .tab(t, section: nil) }
        }
        // an insight is about your data: an unknown target opens it
        return .tab(.data, section: hasMetric ? "biomarkers" : nil)
    }

    /// An SF Symbol for the route's button.
    public static func icon(_ r: InsightRoute) -> String {
        switch r {
        case .nowhere: return "circle"
        case .goingToSleep: return "moon.zzz.fill"
        case .startExperiment: return "flask"
        case .tab(let t, _):
            switch t {
            case .bed: return "bed.double.fill"
            case .data: return "chart.xyaxis.line"
            case .today: return "sun.horizon.fill"
            case .settings: return "gearshape.fill"
            }
        case .screen(let s):
            switch s {
            case .alarm: return "alarm"
            case .control: return "slider.horizontal.3"
            case .checkin: return "square.and.pencil"
            case .setup: return "checklist"
            case .lastNight: return "bed.double.fill"
            case .windDown: return "moon.stars.fill"
            case .breathe: return "wind"
            case .plan: return "list.bullet.clipboard"
            case .session: return "moon.zzz.fill"
            case .cantSleep: return "eye"
            case .experiments: return "flask"
            case .bedReport: return "thermometer.medium"
            }
        }
    }
}

// MARK: - the hero card

/// The hero's buttons change place as the box's "now" arrives. A finger on its way to "Wind
/// down" landed on "Going to sleep" and started the night (iPhone lane, 2026-12-31): a button
/// that acts at once takes a tap only after it has been there for a moment. One that opens a
/// screen always does.
public enum HeroTap {
    public static let settleS: TimeInterval = 1.2

    public static func accepts(_ route: InsightRoute, shownFor: TimeInterval) -> Bool {
        switch route {
        case .goingToSleep, .startExperiment: return shownFor >= settleS || shownFor < 0
        default: return true
        }
    }
}

public struct HeroAction: Equatable, Sendable, Identifiable {
    /// The button's accessibility identifier.
    public var id: String
    public var label: String
    public var icon: String
    public var route: InsightRoute

    public init(id: String, label: String, icon: String, route: InsightRoute) {
        self.id = id
        self.label = label
        self.icon = icon
        self.route = route
    }
}

/// The one card at the top of Bed: always the same shape (a label, a headline, a detail, up to
/// two buttons), so it never changes height.
public struct HeroContent: Equatable, Sendable {
    public var eyebrow: String
    public var headline: String
    public var detail: String
    public var actions: [HeroAction]
    /// From GET /insights/now (false: the app's own card for the time of day).
    public var fromBox: Bool
    /// A bed alert has taken the card over.
    public var alert: Bool

    public init(eyebrow: String, headline: String, detail: String, actions: [HeroAction],
                fromBox: Bool = false, alert: Bool = false) {
        self.eyebrow = eyebrow
        self.headline = headline
        self.detail = detail
        self.actions = actions
        self.fromBox = fromBox
        self.alert = alert
    }
}

public enum Hero {
    /// The app armed nothing: but the bed may hold an alarm of its own (or not say).
    private static func noAlarmHere(_ s: BedStatus?, clock: (String) -> String) -> String {
        guard s?.wakeAlert?.bed?.state != nil, AlarmLine.state(s) != .noAlarm else { return "No alarm set." }
        return AlarmLine.text(s, clock: clock)
    }

    public static func eyebrow(_ phase: DayPhase, away: Bool) -> String {
        let name: String
        switch phase {
        case .morning: name = "This morning"
        case .day: name = "Today"
        case .evening: name = "This evening"
        case .bedtime: name = "Bedtime"
        case .night: name = "Tonight"
        }
        return away ? name + " · away" : name
    }

    /// "Asleep", "Falling asleep", ... for a night that is running.
    public static func stateText(_ s: BedStatus?) -> String {
        guard let s else { return "Connecting…" }
        if s.powerOn == false { return "Bed off" }
        switch (s.state ?? "").lowercased() {
        case "idle": return "Ready"
        case "induction": return "Falling asleep"
        case "maintenance": return "Asleep"
        case "wake_window": return "Wake window"
        case "wake_recovery": return "Back to sleep"
        default: return (s.state ?? "").replacingOccurrences(of: "_", with: " ").capitalized
        }
    }

    /// Minutes until "HH:MM" TODAY (negative once past). `DayContext.minutesUntil` is for
    /// tonight's times: before noon it reads an afternoon time as yesterday's, which made the
    /// day's card say "no more caffeine" all morning.
    public static func minutesUntilToday(_ hhmm: String?, now: Date,
                                         calendar: Calendar = .current) -> Int? {
        guard let (h, m) = DayContext.parse(hhmm),
              let d = calendar.date(bySettingHour: h, minute: m, second: 0,
                                    of: calendar.startOfDay(for: now)) else { return nil }
        return Int((d.timeIntervalSince(now) / 60).rounded())
    }

    private static func sentence(_ s: String) -> String {
        s.prefix(1).uppercased() + s.dropFirst()
    }

    private static func join(_ parts: [String?]) -> String {
        let real: [String] = parts.compactMap { (p: String?) -> String? in
            guard let p, !p.isEmpty else { return nil }
            return p
        }
        return real.joined(separator: " · ")
    }

    /// The card when the box has no /insights/now: the day's own, as the Watch shows it.
    /// `clock` turns the box's "HH:MM" into the phone's way of writing a time.
    public static func fallback(phase: DayPhase, today: WatchToday?, status: BedStatus?, away: Bool,
                                checkinDue: Bool, lastNightH: Double?, now: Date,
                                calendar: Calendar = .current,
                                clock: (String) -> String = { (s: String) -> String in s }) -> HeroContent {
        let eyebrowText: String = eyebrow(phase, away: away)
        var headline = ""
        var detail = ""
        var actions: [HeroAction] = []
        var travel: String?
        if away, let s = today?.travelToday?.destination?.seekLight, s.count == 2 {
            travel = "Seek bright light \(s[0])–\(s[1])"
        }
        switch phase {
        case .morning:
            headline = "Good morning"
            if let r = today?.readiness, let call = r.call, !call.isEmpty {
                headline = call
                if let sc = r.score, sc.isFinite { headline = "\(call) · \(Int(sc.rounded()))" }
                if let a = r.advice, !a.isEmpty {
                    detail = sentence(a)
                } else if let why = r.reasons, !why.isEmpty {
                    detail = why.joined(separator: " · ")
                }
            }
            if detail.isEmpty, let w = today?.why, !w.isEmpty { detail = w }
            if detail.isEmpty, let h = lastNightH, h.isFinite {
                detail = String(format: "%.1f h of sleep last night.", h)
            }
            if detail.isEmpty { detail = "Your day's plan arrives once last night is in." }
            if checkinDue {
                actions = [HeroAction(id: "hero.checkin", label: "Morning check-in",
                                      icon: "square.and.pencil", route: .screen(.checkin))]
            } else if today?.dayPlan?.label != nil {
                actions = [HeroAction(id: "hero.plan", label: "Today's plan",
                                      icon: "list.bullet.clipboard", route: .screen(.plan))]
            } else {
                actions = [HeroAction(id: "hero.lastNight", label: "Last night",
                                      icon: "bed.double.fill", route: .screen(.lastNight))]
            }
        case .day:
            let cutoff: String = today?.cutoffToday ?? "14:00"
            var caffeine = "No more caffeine today (past \(clock(cutoff)))"
            var left: String?
            if let m = minutesUntilToday(cutoff, now: now, calendar: calendar), m > 0 {
                caffeine = "Caffeine until \(clock(cutoff))"
                left = "\(DayContext.span(m)) left"
            }
            var daylight: String?
            if let d = today?.daylightMin, let g = today?.daylightGoalMin, d.isFinite, g.isFinite {
                daylight = "Daylight \(Int(d)) of \(Int(g)) min"
            }
            if let p = today?.dayPlan, let h = p.headline, !h.isEmpty {
                headline = h
                detail = join([p.suggestion, caffeine])
                actions = [HeroAction(id: "hero.plan", label: "Today's plan",
                                      icon: "list.bullet.clipboard", route: .screen(.plan))]
            } else {
                headline = caffeine
                detail = join([left, daylight])
                actions = [HeroAction(id: "hero.today", label: "Log something",
                                      icon: "sun.horizon.fill", route: .tab(.today, section: nil))]
            }
        case .evening:
            headline = "Evening"
            if let bed = today?.tonight?.inBedBy,
               let m = DayContext.minutesUntil(bed, now: now, calendar: calendar), m > 0 {
                headline = "In bed by \(clock(bed))"
                let dim: String? = today?.tonight?.lightsDownBy.map { (t: String) -> String in
                    "lights down \(clock(t))"
                }
                detail = join(["in \(DayContext.span(m))", dim])
            }
            if detail.isEmpty { detail = "Dim the lights and put the screens away before bed." }
            actions = [HeroAction(id: "hero.windDown", label: "Wind down",
                                  icon: "moon.stars.fill", route: .screen(.windDown))]
        case .bedtime:
            headline = "Time for bed"
            if let bed = today?.tonight?.inBedBy,
               let m = DayContext.minutesUntil(bed, now: now, calendar: calendar) {
                headline = m > 0 ? "Bed in \(DayContext.span(m))" : "Bedtime was \(clock(bed))"
            }
            if let w = status?.wake?.wakeTime {
                var line = "Alarm \(clock(w))"
                let alarm: Date? = status?.wakeDate(now: now, calendar: calendar)
                if let m = SleepWindow.opportunityMin(alarm: alarm, now: now) {
                    line += " · \(DayContext.span(m)) of sleep if you're in bed now"
                }
                detail = line
            } else {
                detail = noAlarmHere(status, clock: clock)
            }
            actions = [HeroAction(id: "day.sleep", label: "Going to sleep",
                                  icon: "moon.zzz.fill", route: .goingToSleep)]
        case .night:
            headline = stateText(status)
            if let w = status?.wake?.wakeTime {
                let alarm: Date? = status?.wakeDate(now: now, calendar: calendar)
                if let m = SleepWindow.opportunityMin(alarm: alarm, now: now) {
                    detail = "\(DayContext.span(m)) until your alarm (\(clock(w)))"
                } else {
                    detail = "Alarm \(clock(w))"
                }
            } else {
                detail = noAlarmHere(status, clock: clock)
            }
            actions = [HeroAction(id: "hero.cantSleep", label: "Can't sleep?",
                                  icon: "eye", route: .screen(.cantSleep))]
        }
        if let t = travel { detail = join([t, detail]) }
        return HeroContent(eyebrow: eyebrowText, headline: headline, detail: detail, actions: actions)
    }

    /// The card to show: the box's "now" over the app's own. In the hour before bed "Going to
    /// sleep" stays one tap away whatever the box put first; it never shows while a night runs.
    public static func content(insight: InsightNow?, fallback: HeroContent, phase: DayPhase,
                               sessionRunning: Bool) -> HeroContent {
        var out = fallback
        if let i = insight, !i.headline.isEmpty {
            out.headline = i.headline
            out.detail = i.detail ?? ""
            out.fromBox = true
            let route: InsightRoute = InsightRouter.route(i.primaryAction)
            if let a = i.primaryAction, route != .nowhere {
                let ident: String = route == .goingToSleep ? "day.sleep" : "hero.action"
                var list: [HeroAction] = [HeroAction(id: ident, label: a.label,
                                                     icon: InsightRouter.icon(route), route: route)]
                if phase == .bedtime && route != .goingToSleep {
                    for f in fallback.actions where f.route == .goingToSleep { list.append(f) }
                }
                out.actions = list
            }
        }
        if sessionRunning {
            out.actions = out.actions.filter { (a: HeroAction) -> Bool in a.route != .goingToSleep }
        }
        if out.actions.count > 2 { out.actions = Array(out.actions.prefix(2)) }
        return out
    }

    /// A bed alert (water tank empty, Pod offline) takes the card over; the buttons stay.
    public static func alert(title: String, message: String?, more: Int, base: HeroContent) -> HeroContent {
        var out = base
        out.eyebrow = more > 0 ? "Bed alert · \(more) more" : "Bed alert"
        out.headline = title
        let said: String = (message ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
        out.detail = said.isEmpty ? "The bed needs a hand. It keeps its last setting until this is sorted."
                                  : said
        out.alert = true
        return out
    }
}

/// What takes the top of the Bed tab: the alarm's buttons, then the offline card, then a bed
/// alert (shown in the hero card's place, at its size), then the hero.
public enum BedTop: Equatable, Sendable {
    case alarm, offline, alert, hero

    public static func now(alarmNear: Bool, offline: Bool, alerts: Int) -> BedTop {
        if alarmNear { return .alarm }
        if offline { return .offline }
        if alerts > 0 { return .alert }
        return .hero
    }
}

// MARK: - the temperature read-out

public enum BedReadout {
    /// A rough guide for "~12 min", not a measurement: the Pod warms its water faster than it
    /// cools it. Minutes per °F.
    public static let warmMinPerF = 2.0
    public static let coolMinPerF = 3.0

    /// "85.2°F", "86°F".
    public static func deg(_ f: Double) -> String {
        let r: Double = (f * 10).rounded() / 10
        if r == r.rounded() { return String(format: "%.0f°F", r) }
        return String(format: "%.1f°F", r)
    }

    /// Minutes for the water to get from one temperature to the other (nil: already there).
    public static func etaMin(fromF: Double, toF: Double) -> Int? {
        let d: Double = toF - fromF
        guard d.isFinite, abs(d) >= 0.5 else { return nil }
        let m: Double = abs(d) * (d > 0 ? warmMinPerF : coolMinPerF)
        return max(1, min(90, Int(m.rounded())))
    }

    /// The water now: the Pod's level on the dial. A measured cover surface (warmed by your
    /// body) is not the water.
    public static func waterNowF(_ b: BedNow?) -> Double? {
        guard let b else { return nil }
        if let l = b.nowLevel, l.isFinite { return Dial.fahrenheit(level: l) }
        if b.nowMeasured == true { return nil }
        return b.nowF
    }

    /// "Bed now 85.2°F → heading to 86°F · ~2 min". `shownLevel` is what the dial shows (your
    /// taps included), so the line follows a tap at once.
    public static func nowLine(status: BedStatus?, shownLevel: Double?, powerOn: Bool) -> String {
        guard powerOn else { return "The bed is off." }
        guard let s = status else { return "Connecting to the bed…" }
        let now: Double? = waterNowF(s.bedNow)
        var target: Double? = nil
        if let l = shownLevel, l.isFinite { target = Dial.fahrenheit(level: l) }
        if target == nil { target = s.bedNow?.headingF }
        if let n = now, let t = target {
            if abs(t - n) < 0.5 { return "Bed now \(deg(n)) · holding steady" }
            var line = "Bed now \(deg(n)) → heading to \(deg(t))"
            if let e = etaMin(fromF: n, toF: t) { line += " · ~\(e) min" }
            return line
        }
        if let t = target { return "Heading to \(deg(t))" }
        if let n = now { return "Bed now \(deg(n))" }
        return "Waiting for the bed's temperature…"
    }

    /// Who is in control: "Yours until 11:04 pm, then Auto", "Auto: …", "Manual: holds steady
    /// at 85.2°F" (the measured surface, from /status `hold`), view-only, or off.
    /// `holdUntil` is the time an app change is held until in Auto, already written out.
    ///
    /// A window the box reports (`appHold`, Auto or Manual) comes first and speaks for itself:
    /// "Holding 84°F until 11:40 pm", "Setting 84°F…", "On its way to 84°F · held until 11:40 pm".
    public static func ownerLine(mode: String, powerOn: Bool, holdUntil: String?,
                                 hold: HoldInfo?, appHold: AppHold? = nil,
                                 deviceLevel: Double? = nil, now: Date = Date(),
                                 phoneUntil: Date? = nil, autoLimit: AutoLimit? = nil,
                                 offPending: OffPending? = nil) -> String {
        if !powerOn, offPending?.since != nil { return "Switching off · the bed hasn't confirmed it yet" }
        if !powerOn { return "Bed off · turn it on under Control" }
        if mode != "view",
           let line = HeldTemp.ownerLine(appHold, deviceLevel: deviceLevel, now: now,
                                        phoneUntil: phoneUntil) {
            return line
        }
        let steady: String? = hold?.holdingF.map { (f: Double) -> String in deg(f) }
        let fixing: Bool = hold?.correcting == true && steady != nil
        switch mode {
        case "view":
            return "View only: nothing is sent to the bed"
        case "manual":
            if let f = steady {
                return "Manual: holds steady at \(f)" + (fixing ? " · correcting" : "")
            }
            if hold?.live != false, hold?.status == "settling" {
                return "Manual: settling, then held steady"
            }
            return "Manual: the bed stays where you set it"
        default:
            if let u = holdUntil {
                if let f = steady { return "Yours until \(u), then Auto · steady at \(f)" }
                return "Yours until \(u), then Auto"
            }
            // a change made elsewhere (the Watch, the Pod's own buttons) is held by the box too
            if hold?.live != false, hold?.ownerLevel != nil {
                if let f = steady { return "Your setting is held steady at \(f), then Auto" }
                return "Your setting is held for now, then Auto"
            }
            return AutoLimitText.limitingLine(autoLimit) ?? "Auto: Autopilot is steering the bed"
        }
    }

    /// "Room 68°F · 2° colder than usual · bed +0.5°F for it".
    public static func roomLine(_ r: RoomInfo?) -> String? {
        guard let r, let f = r.f, f.isFinite else { return nil }
        var parts: [String] = ["Room \(Int(f.rounded()))°F"]
        if let u = r.usualF, abs(f - u) >= 0.5 {
            parts.append("\(Int(abs(f - u).rounded()))° \(f < u ? "colder" : "warmer") than usual")
        }
        if let b = r.biasF, abs(b) >= 0.05 {
            parts.append(String(format: "bed %@%.1f°F for it", b > 0 ? "+" : "−", abs(b)))
        }
        return parts.joined(separator: " · ")
    }
}

// MARK: - every tap confirmed

/// One change on its way to the bed.
public enum SendPhase: Equatable, Sendable {
    case idle
    /// Dial steps shown at once, waiting a moment for more taps.
    case queued(Int)
    case sending
    /// The bed's computer took it; the bed has not shown it yet.
    case sent
    /// The bed's status shows it.
    case applied
    case failed(String)

    public var isFailed: Bool {
        if case .failed = self { return true }
        return false
    }

    /// On its way (a second tap on the same button waits).
    public var inFlight: Bool { self == .sending }
}

public enum SendLine {
    public static let unreachable = "Didn't reach the bed"
    public static let refused = "The bed's computer said no"
    public static let notTaken = "The bed didn't take that"

    public static func text(_ p: SendPhase) -> String {
        switch p {
        case .idle: return ""
        case .queued(let n): return String(format: "%+d · Sending…", n)
        case .sending: return "Sending…"
        case .sent: return "Sent"
        case .applied: return "Bed applied ✓"
        case .failed(let why): return why
        }
    }

    /// Why a request failed, in a few words.
    public static func reason(_ error: Error) -> String {
        if let e = error as? APIError, case .http = e { return refused }
        return unreachable
    }

    /// The dial's line: taps waiting, the request, the wait for the bed, the outcome.
    public static func dial(pending: Int, sending: Bool, awaitingBed: Bool, applied: Bool,
                            failure: String?) -> SendPhase {
        if pending != 0 { return .queued(pending) }
        if sending { return .sending }
        if awaitingBed { return .sent }
        if let f = failure { return .failed(f) }
        if applied { return .applied }
        return .idle
    }
}

// MARK: - connection

public enum BedLink: Equatable, Sendable {
    case home, away, connected, offline, trouble
}

public enum ConnectionStatus {
    /// `unreachable`: no address answers. `failing`: it answers, but several polls in a row
    /// came back wrong.
    public static func link(unreachable: Bool, failing: Bool, place: Place) -> BedLink {
        if unreachable { return .offline }
        if failing { return .trouble }
        switch place {
        case .home: return .home
        case .away: return .away
        case .unknown: return .connected
        }
    }

    public static func label(_ l: BedLink) -> String {
        switch l {
        case .home: return "Home"
        case .away: return "Away"
        case .connected: return "Connected"
        case .offline: return "Offline"
        case .trouble: return "Not answering"
        }
    }

    public static func ago(_ t: Date, now: Date) -> String {
        let s: Int = max(0, Int(now.timeIntervalSince(t)))
        if s < 60 { return "\(s) s ago" }
        if s < 3600 { return "\(s / 60) min ago" }
        return "\(s / 3600) h ago"
    }

    /// How old the numbers are, said only once it matters (over 30 s).
    public static func freshness(lastUpdated: Date?, now: Date) -> String? {
        guard let t = lastUpdated, now.timeIntervalSince(t) > 30 else { return nil }
        return ago(t, now: now)
    }
}

// MARK: - night mode

public enum NightMode {
    /// "Full app" during a night lasts this long, then the night screen is back.
    public static let fullAppS: TimeInterval = 300

    /// The black night screen shows while a night runs, except: the alarm is near (its controls
    /// come first), the bed's computer is unreachable (the offline card), "Full app" was tapped
    /// under 5 minutes ago, or a sheet is open (it is never pulled away mid-edit).
    public static func showsNightScreen(phase: DayPhase, alarmNear: Bool, offline: Bool,
                                        fullSince: Date?, sheetOpen: Bool, now: Date) -> Bool {
        guard phase == .night, !alarmNear, !offline else { return false }
        guard let t = fullSince else { return true }
        if sheetOpen { return false }
        return now.timeIntervalSince(t) >= fullAppS
    }
}

// MARK: - the "More" list

public struct MoreRow: Equatable, Sendable, Identifiable {
    /// The row's accessibility identifier.
    public var id: String
    public var screen: BedScreen
    public var title: String
    public var value: String
    public var icon: String
    /// A second line under the title (empty: none).
    public var sub: String

    public init(id: String, screen: BedScreen, title: String, value: String, icon: String,
                sub: String = "") {
        self.sub = sub
        self.id = id
        self.screen = screen
        self.title = title
        self.value = value
        self.icon = icon
    }
}

public enum BedMore {
    /// The newest night with a date.
    public static func lastNight(_ nights: [NightBrief]) -> NightBrief? {
        var best: NightBrief?
        for n in nights {
            guard let d = n.date else { continue }
            if let b = best?.date, b >= d { continue }
            best = n
        }
        return best
    }

    /// The newest night with sleep in it. A session started and stopped (or tonight's, just
    /// begun) is a newer "night" with none and must not hide the real one, which is at most a day
    /// older; anything older is not "last night".
    public static func lastSlept(_ nights: [NightBrief]) -> NightBrief? {
        let slept: [NightBrief] = nights.filter { (n: NightBrief) -> Bool in
            guard let m = n.totalSleepMin else { return false }
            return m.isFinite && m > 0
        }
        guard let best = lastNight(slept) else { return nil }
        guard let newest = lastNight(nights)?.date, let date = best.date else { return nil }
        if newest != date {
            let day = DateFormatter()
            day.locale = Locale(identifier: "en_US_POSIX")
            day.timeZone = TimeZone(identifier: "UTC")
            day.dateFormat = "yyyy-MM-dd"
            guard let a = day.date(from: date), let b = day.date(from: newest),
                  b.timeIntervalSince(a) <= 86_400 else { return nil }
        }
        return best
    }

    /// Its hours of sleep.
    public static func lastNightHours(_ nights: [NightBrief]) -> Double? {
        guard let m = lastSlept(nights)?.totalSleepMin else { return nil }
        return m / 60
    }

    /// Everything that used to be a card on Home, as rows opening a screen each. What matters
    /// at this time of day comes first; rows with nothing behind them are left out.
    public static func rows(phase: DayPhase, sessionRunning: Bool, checkinDue: Bool,
                            lastNightH: Double?, planLabel: String?, setupDone: Int,
                            setupTotal: Int, setupHidden: Bool,
                            bedReport: BedReport? = nil) -> [MoreRow] {
        var out: [MoreRow] = []
        if checkinDue {
            out.append(MoreRow(id: "more.checkin", screen: .checkin, title: "Morning check-in",
                               value: "due", icon: "square.and.pencil"))
        }
        let session = MoreRow(id: "more.session", screen: .session,
                              title: sessionRunning ? "Tonight's session" : "Going to sleep",
                              value: sessionRunning ? "I'm awake · end" : "start the night",
                              icon: "moon.zzz.fill")
        let windDown = MoreRow(id: "more.windDown", screen: .windDown, title: "Wind down",
                               value: "tonight's checklist", icon: "moon.stars.fill")
        let plan = MoreRow(id: "more.plan", screen: .plan, title: "Today's plan",
                           value: planLabel ?? "", icon: "list.bullet.clipboard")
        let breathe = MoreRow(id: "more.breathe", screen: .breathe, title: "Breathe",
                              value: "5 min", icon: "wind")
        var lastNight: MoreRow?
        if let h = lastNightH, h.isFinite {
            lastNight = MoreRow(id: "home.lastNight", screen: .lastNight, title: "Last night",
                                value: String(format: "%.1f h", h), icon: "bed.double.fill")
        }
        // did the bed do what was asked: next to "Last night", once the box has the report
        var bed: MoreRow?
        if let r = bedReport {
            bed = MoreRow(id: "more.bedReport", screen: .bedReport, title: "Last night's bed",
                          value: BedReportText.flag(r), icon: "thermometer.medium",
                          sub: BedReportText.line(r))
        }
        let past: [MoreRow] = [lastNight, bed].compactMap { (r: MoreRow?) -> MoreRow? in r }
        switch phase {
        case .morning, .day:
            out.append(contentsOf: past)
            out.append(plan)
            out.append(session)
            out.append(windDown)
            out.append(breathe)
        case .evening, .bedtime:
            out.append(session)
            out.append(windDown)
            out.append(breathe)
            out.append(plan)
            out.append(contentsOf: past)
        case .night:
            out.append(session)
            out.append(MoreRow(id: "more.cantSleep", screen: .cantSleep, title: "Can't sleep?",
                               value: "what helps", icon: "eye"))
            out.append(breathe)
            out.append(contentsOf: past)
        }
        if !setupHidden && setupTotal > 0 && setupDone < setupTotal {
            out.append(MoreRow(id: "more.setup", screen: .setup, title: "Finish setting up",
                               value: "\(setupDone) of \(setupTotal)", icon: "checklist"))
        }
        return out
    }
}
