import Foundation

// Pure logic behind the wellness screens (phone and Watch). Foundation only, covered by
// Tests/SleepMathTests.swift. Views read these; they never decide anything themselves.

// MARK: - +/- taps

/// Batches quick Hotter / Colder taps into one change. No limit on how far: a deliberate change
/// from the app or the Watch is applied exactly by the box (2026-12-15; the old 7 °F / 30 s
/// accidental-tap guard now applies to the web dashboard only). Only the ends of the dial stop
/// a tap. `sent` and `usedF`/`waitS` remain for the screens that show recent changes.
public struct TapBatcher: Equatable, Sendable {
    public static let windowS = 30.0
    public static let maxF = 7.0

    public struct Sent: Equatable, Sendable {
        public var at: Date
        public var deltaF: Double
    }

    /// Steps waiting to be sent (+ warmer, - cooler).
    public private(set) var pending = 0
    public private(set) var sent: [Sent] = []

    public init() {}

    /// °F already used in the box's 30 s window.
    public func usedF(now: Date) -> Double {
        sent.filter { now.timeIntervalSince($0.at) <= Self.windowS }.map(\.deltaF).reduce(0, +)
    }

    /// Adds one step (+1 / -1). False when it would cross the box's allowance (nothing changes).
    @discardableResult
    public mutating func add(_ step: Int, fromLevel level: Double, now: Date) -> Bool {
        let next = pending + step
        if next == 0 { pending = 0; return true }
        // nothing left to move at the ends of the dial
        if (level >= 100 && next > 0) || (level <= -100 && next < 0) { return false }
        pending = next
        return true
    }

    /// Hands the pending steps over for sending and remembers their °F against the window.
    public mutating func take(fromLevel level: Double, now: Date) -> (steps: Int, deltaF: Double) {
        let steps = pending
        pending = 0
        guard steps != 0 else { return (0, 0) }
        let d = Dial.stepDeltaF(fromLevel: level, steps: steps)
        sent = sent.filter { now.timeIntervalSince($0.at) <= Self.windowS } + [Sent(at: now, deltaF: abs(d))]
        return (steps, d)
    }

    /// The dial number to show while steps are pending.
    public func previewLevel(from level: Double) -> Double {
        max(-100, min(100, level + Double(pending) * 10))
    }

    /// Seconds until another step fits: always 0 (no rate limit on deliberate changes).
    public func waitS(now: Date) -> Int { 0 }
}

// MARK: - a night's stages

public struct NightSample: Codable, Equatable, Sendable {
    public var ts: String?
    public var stage: String?
    public var heartRate: Double?
    public var hrv: Double?
    public var bedTempF: Double?
    public var roomTempF: Double?
}

public enum Stage: String, CaseIterable, Sendable {
    case awake, rem, light, deep

    /// Top to bottom on a hypnogram.
    public var lane: Int {
        switch self {
        case .awake: return 0
        case .rem: return 1
        case .light: return 2
        case .deep: return 3
        }
    }

    public var label: String {
        switch self {
        case .awake: return "Awake"
        case .rem: return "REM"
        case .light: return "Light"
        case .deep: return "Deep"
        }
    }
}

public struct StageSegment: Equatable, Sendable, Identifiable {
    public var start: Date
    public var end: Date
    public var stage: Stage
    public var id: Date { start }
    public var minutes: Double { end.timeIntervalSince(start) / 60 }
}

public enum Hypnogram {
    /// The box's timestamps: naive local ISO, with or without fractional seconds, or with an offset.
    public static func date(_ s: String?) -> Date? {
        guard let s, s.count >= 19 else { return nil }
        // An offset or Z after the time: ISO 8601. Otherwise the box's naive local time.
        let tail = s.dropFirst(19)
        if tail.contains("Z") || tail.contains("+") || tail.contains("-") {
            if let d = isoFrac.date(from: s) ?? isoPlain.date(from: s) { return d }
            for f in offset {
                if let d = f.date(from: s) { return d }
            }
            return nil
        }
        for f in local {
            if let d = f.date(from: s) { return d }
        }
        return nil
    }

    // Made once: a night has thousands of samples, and building these per sample (every redraw)
    // stalled the night screen for seconds. Both kinds are safe to share across threads.
    private static let isoFrac: ISO8601DateFormatter = {
        let f = ISO8601DateFormatter()
        f.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
        return f
    }()
    private static let isoPlain: ISO8601DateFormatter = {
        let f = ISO8601DateFormatter()
        f.formatOptions = [.withInternetDateTime]
        return f
    }()
    private static let offset: [DateFormatter] = ["yyyy-MM-dd'T'HH:mm:ss.SSSSSSXXXXX",
                                                  "yyyy-MM-dd'T'HH:mm:ss.SSSXXXXX"].map { fmt in
        let f = DateFormatter()
        f.locale = Locale(identifier: "en_US_POSIX")
        f.dateFormat = fmt
        return f
    }
    private static let local: [DateFormatter] = ["yyyy-MM-dd'T'HH:mm:ss.SSSSSS", "yyyy-MM-dd'T'HH:mm:ss.SSS",
                                                 "yyyy-MM-dd'T'HH:mm:ss"].map { fmt in
        let f = DateFormatter()
        f.locale = Locale(identifier: "en_US_POSIX")
        f.timeZone = .autoupdatingCurrent
        f.dateFormat = fmt
        return f
    }

    /// Consecutive samples of one stage become one segment. A gap longer than `maxGapS` ends a
    /// segment (no data is not a stage); unknown stages are skipped.
    public static func segments(_ samples: [NightSample], maxGapS: Double = 600) -> [StageSegment] {
        var points: [(Date, Stage?)] = []
        for s in samples {
            guard let d = date(s.ts) else { continue }
            points.append((d, s.stage.flatMap { Stage(rawValue: $0.lowercased()) }))
        }
        points.sort { $0.0 < $1.0 }
        var out: [StageSegment] = []
        var cur: StageSegment?
        var lastAt: Date?
        for (at, stage) in points {
            if let c = cur, let l = lastAt, at.timeIntervalSince(l) > maxGapS {
                out.append(c)
                cur = nil
            }
            if let st = stage {
                if var c = cur, c.stage == st {
                    c.end = at
                    cur = c
                } else {
                    if var c = cur { c.end = at; out.append(c) }
                    cur = StageSegment(start: at, end: at, stage: st)
                }
            } else if var c = cur {
                c.end = at
                out.append(c)
                cur = nil
            }
            lastAt = at
        }
        if let c = cur { out.append(c) }
        return out.filter { $0.end > $0.start }
    }

    /// Minutes in each stage.
    public static func totals(_ segs: [StageSegment]) -> [Stage: Double] {
        var t: [Stage: Double] = [:]
        for s in segs { t[s.stage, default: 0] += s.minutes }
        return t
    }
}

// MARK: - week over week

public struct Trend: Equatable, Sendable, Identifiable {
    public var label: String
    public var now: Double
    public var before: Double?
    public var higherIsBetter: Bool
    public var format: String          // printf, e.g. "%.1f h"
    public var id: String { label }

    public var delta: Double? { before.map { now - $0 } }
    /// True good, false worse, nil no comparison or no real change.
    public var better: Bool? {
        guard let d = delta, abs(d) > 1e-9 else { return nil }
        return (d > 0) == higherIsBetter
    }
}

public enum Trends {
    /// The last 7 nights against the 7 before them (nights sorted any order, newest by date).
    public static func weekOverWeek(_ nights: [NightBrief]) -> [Trend] {
        let sorted = nights.filter { $0.date != nil }.sorted { ($0.date ?? "") > ($1.date ?? "") }
        let recent = Array(sorted.prefix(7))
        let prior = Array(sorted.dropFirst(7).prefix(7))
        func avg(_ ns: [NightBrief], _ k: KeyPath<NightBrief, Double?>) -> Double? {
            let v = ns.compactMap { $0[keyPath: k] }
            return v.isEmpty ? nil : v.reduce(0, +) / Double(v.count)
        }
        var out: [Trend] = []
        if let a = avg(recent, \.totalSleepMin) {
            out.append(Trend(label: "Sleep", now: a / 60, before: avg(prior, \.totalSleepMin).map { $0 / 60 },
                             higherIsBetter: true, format: "%.1f h"))
        }
        if let a = avg(recent, \.sleepEfficiency) {
            // the box sends 0-1 or 0-100 depending on the source: show percent either way
            let pct: (Double) -> Double = { $0 <= 1.0 ? $0 * 100 : $0 }
            out.append(Trend(label: "Efficiency", now: pct(a),
                             before: avg(prior, \.sleepEfficiency).map(pct),
                             higherIsBetter: true, format: "%.0f%%"))
        }
        if let a = avg(recent, \.avgHrv) {
            out.append(Trend(label: "HRV", now: a, before: avg(prior, \.avgHrv),
                             higherIsBetter: true, format: "%.0f ms"))
        }
        if let a = avg(recent, \.wakeEvents) {
            out.append(Trend(label: "Wake-ups", now: a, before: avg(prior, \.wakeEvents),
                             higherIsBetter: false, format: "%.1f"))
        }
        return out
    }

    /// Last night against the average of the nights before it (for the morning card).
    public static func versusUsual(_ nights: [NightBrief], _ k: KeyPath<NightBrief, Double?>) -> (last: Double, usual: Double)? {
        let sorted = nights.filter { $0.date != nil }.sorted { ($0.date ?? "") > ($1.date ?? "") }
        guard let last = sorted.first?[keyPath: k] else { return nil }
        let rest = sorted.dropFirst().prefix(14).compactMap { $0[keyPath: k] }
        guard !rest.isEmpty else { return nil }
        return (last, rest.reduce(0, +) / Double(rest.count))
    }
}

// MARK: - evening

public struct WindDownItem: Equatable, Sendable, Identifiable {
    public var id: String
    public var title: String
    public var detail: String?
    /// nil: the user ticks it themselves.
    public var auto: Bool?
}

public enum WindDown {
    /// The evening's checklist. Items the box can see are ticked for you; the rest you tick.
    public static func items(today: WatchToday?, alarmSet: Bool, now: Date,
                             calendar: Calendar = .current) -> [WindDownItem] {
        var out: [WindDownItem] = []
        let cutoff = today?.caffeineCutoff ?? "14:00"
        let lateCaffeine: Bool = {
            guard let last = today?.caffeineLast, let (lh, lm) = DayContext.parse(last),
                  let (ch, cm) = DayContext.parse(cutoff) else { return false }
            return lh * 60 + lm > ch * 60 + cm
        }()
        out.append(WindDownItem(id: "caffeine", title: "No caffeine after \(cutoff)",
                                detail: lateCaffeine ? "Last one at \(today?.caffeineLast ?? "")" : nil,
                                auto: !lateCaffeine))
        out.append(WindDownItem(id: "alarm", title: "Alarm set", detail: nil, auto: alarmSet))
        if let co2 = today?.room?.co2Ppm {
            out.append(WindDownItem(id: "air", title: "Fresh bedroom air",
                                    detail: "CO2 \(Int(co2)) ppm" + (co2 >= 1000 ? ": open a window" : ""),
                                    auto: co2 < 1000))
        }
        let dim = today?.tonight?.lightsDownBy
        out.append(WindDownItem(id: "lights", title: dim.map { "Lights down by \($0)" } ?? "Lights down",
                                detail: nil, auto: nil))
        out.append(WindDownItem(id: "screens", title: "Screens away", detail: nil, auto: nil))
        return out
    }
}

// MARK: - the alarm

public enum SleepWindow {
    /// Minutes from `now` until the alarm, nil without one or if it is more than 16 h away.
    public static func opportunityMin(alarm: Date?, now: Date) -> Int? {
        guard let a = alarm else { return nil }
        let m = Int((a.timeIntervalSince(now) / 60).rounded(.down))
        return (0...(16 * 60)).contains(m) ? m : nil
    }

    /// Until when an app change holds in Auto (the box holds a change for an hour).
    public static func holdUntil(changedAt: Date, holdMin: Double = 60) -> Date {
        changedAt.addingTimeInterval(holdMin * 60)
    }
}

// MARK: - the alarm's half hour

public enum AlarmWindow {
    /// Is the alarm "near": from the start of its smart window (lights rising) until an hour
    /// after the wake time. The box only calls the alarm ringing from the wake time itself, so
    /// without this the app showed nothing but "I'm awake" while the wake lights came up.
    public static func near(wake: Date?, windowMin: Int?, now: Date) -> Bool {
        guard let w = wake else { return false }
        let lead = Double(max(windowMin ?? 30, 15) + 10) * 60
        return now >= w.addingTimeInterval(-lead) && now <= w.addingTimeInterval(3600)
    }

    /// The box's "ringing" / "snoozed", believed only from a status at most `freshFor` old: the
    /// app starts on the status it saved last, and one saved while the alarm rang showed Snooze
    /// at the next launch, hours later, until the first refresh (2026-12-17 CI).
    public static let freshFor: TimeInterval = 180

    public static func ringing(_ alert: WakeAlert?, statusAt: Date?, now: Date) -> Bool {
        guard let a = alert, a.ringing == true || a.snoozedUntil != nil else { return false }
        guard let at = statusAt else { return false }
        return now.timeIntervalSince(at) <= freshFor
    }

    /// "I'm awake" starts the morning light dose: offer "Lights off" for this long after it.
    public static let morningLightMin = 45.0

    public static func morningLightOn(wokeAt: Date?, now: Date) -> Bool {
        guard let t = wokeAt else { return false }
        let age = now.timeIntervalSince(t)
        return age >= 0 && age <= morningLightMin * 60
    }
}

// MARK: - the Watch's one button (Ultra Action button, Siri "Bed button")

public enum BedButton {
    public enum Action: String, Sendable {
        case snooze, goingToSleep, openNight, lightsOff, openApp
    }

    /// One press, the right thing for the moment, never one that ends the night by accident:
    /// the alarm (ringing, snoozed, or its lights rising) -> snooze; a night running -> open the
    /// night controls; just up with the morning light on -> lights off; evening or night with
    /// no session -> going to sleep; otherwise open the app.
    public static func action(status s: BedStatus?, now: Date, wokeAt: Date?, lightsOffAt: Date?,
                              calendar: Calendar = .current) -> Action {
        guard let s else { return .openApp }
        let ringing = s.wakeAlert.map { $0.ringing == true || $0.snoozedUntil != nil } ?? false
        let running = s.isSessionRunning
        if ringing || (running && AlarmWindow.near(wake: s.wakeDate(now: now),
                                                   windowMin: s.wake?.windowMin, now: now)) {
            return .snooze
        }
        if running { return .openNight }
        if AlarmWindow.morningLightOn(wokeAt: wokeAt, now: now),
           lightsOffAt.map({ $0 < (wokeAt ?? .distantPast) }) ?? true {
            return .lightsOff
        }
        let h = calendar.component(.hour, from: now)
        return (h >= 19 || h < 5) ? .goingToSleep : .openApp
    }
}
