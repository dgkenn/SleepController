import Foundation

// The temperature you set goes on the bed and stays there for its window (2026-12-23). The box
// locks it (dashboard/daemon/app_hold.py) and reports it in GET /status as `app_hold`; this file
// is how the phone and the Watch read that, in plain words. Pure and tested (HeldTempTests).
// Everything here tolerates an older box: no `app_hold` means the old rules.

/// `app_hold` in GET /status: the window a change of yours is locked for. Never throws: an
/// unexpected shape must not cost the whole status.
public struct AppHold: Codable, Equatable, Sendable {
    /// The device level (-100...100) being held.
    public var level: Double?
    /// The water °F being held.
    public var targetF: Double?
    /// sending | on | not_following (anything else is read as sending).
    public var state: String?
    public var at: String?
    /// When the window ends: a local time without a zone ("2026-12-23T23:40:12.123456").
    public var until: String?
    public var tries: Int?
    /// How many times something else moved the bed and it was put back.
    public var defended: Int?
    /// Seconds from your change until the bed showed it.
    public var takenS: Double?

    enum CodingKeys: String, CodingKey {
        case level, targetF, state, at, until, tries, defended, takenS
    }

    public init(level: Double? = nil, targetF: Double? = nil, state: String? = nil,
                until: String? = nil, tries: Int? = nil, defended: Int? = nil,
                takenS: Double? = nil, at: String? = nil) {
        self.level = level
        self.targetF = targetF
        self.state = state
        self.until = until
        self.tries = tries
        self.defended = defended
        self.takenS = takenS
        self.at = at
    }

    public init(from decoder: Decoder) throws {
        guard let c = try? decoder.container(keyedBy: CodingKeys.self) else { return }
        level = try? c.decodeIfPresent(Double.self, forKey: .level)
        targetF = try? c.decodeIfPresent(Double.self, forKey: .targetF)
        state = try? c.decodeIfPresent(String.self, forKey: .state)
        at = try? c.decodeIfPresent(String.self, forKey: .at)
        until = try? c.decodeIfPresent(String.self, forKey: .until)
        tries = try? c.decodeIfPresent(Int.self, forKey: .tries)
        defended = try? c.decodeIfPresent(Int.self, forKey: .defended)
        takenS = try? c.decodeIfPresent(Double.self, forKey: .takenS)
    }

    /// The water °F this hold is about (its own number, else the level on the dial's curve).
    public var holdF: Double? {
        if let f = targetF, f.isFinite { return f }
        if let l = level, l.isFinite { return Dial.fahrenheit(level: l) }
        return nil
    }
}

/// `bed_delivery` in GET /status: did the bed take the last level the controller sent it.
/// Read for completeness; the screens speak from `app_hold`.
public struct BedDelivery: Codable, Equatable, Sendable {
    /// pending | ok | failed
    public var state: String?
    public var askedLevel: Double?
    public var bedTargetLevel: Double?
    public var sideOff: Bool?

    enum CodingKeys: String, CodingKey { case state, askedLevel, bedTargetLevel, sideOff }

    public init() {}

    public init(from decoder: Decoder) throws {
        guard let c = try? decoder.container(keyedBy: CodingKeys.self) else { return }
        state = try? c.decodeIfPresent(String.self, forKey: .state)
        askedLevel = try? c.decodeIfPresent(Double.self, forKey: .askedLevel)
        bedTargetLevel = try? c.decodeIfPresent(Double.self, forKey: .bedTargetLevel)
        sideOff = try? c.decodeIfPresent(Bool.self, forKey: .sideOff)
    }
}

public enum HeldTemp {
    /// The box has the change when its hold is within this many levels of the wanted one.
    public static let nearLevels = 5.0
    /// The old rule (an older box): a change not shown after this long "didn't take".
    public static let notTakenAfterS = 12.0

    public static let notFollowing = "The bed isn't taking it yet. Still trying."

    /// "2026-12-23T23:40:12.123456" (local, no zone) or with a zone -> a Date.
    public static func parse(_ text: String?, now: Date = Date()) -> Date? {
        guard var t = text?.trimmingCharacters(in: .whitespaces), t.count >= 16 else { return nil }
        var zone: TimeZone = .current
        if t.hasSuffix("Z") { t.removeLast(); zone = TimeZone(identifier: "UTC") ?? zone }
        else if let r = t.range(of: #"[+-]\d\d:?\d\d$"#, options: .regularExpression), r.lowerBound > t.startIndex {
            let off = String(t[r]).replacingOccurrences(of: ":", with: "")
            let sign: Int = off.hasPrefix("-") ? -1 : 1
            let h: Int = Int(off.dropFirst().prefix(2)) ?? 0
            let m: Int = Int(off.suffix(2)) ?? 0
            zone = TimeZone(secondsFromGMT: sign * (h * 3600 + m * 60)) ?? zone
            t.removeSubrange(r)
        }
        if let dot = t.firstIndex(of: ".") { t = String(t[t.startIndex..<dot]) }
        t = t.replacingOccurrences(of: " ", with: "T")
        let f = DateFormatter()
        f.locale = Locale(identifier: "en_US_POSIX")
        f.timeZone = zone
        f.dateFormat = "yyyy-MM-dd'T'HH:mm:ss"
        if let d = f.date(from: t) { return d }
        f.dateFormat = "yyyy-MM-dd'T'HH:mm"
        return f.date(from: t)
    }

    /// The window is running: the box said so and it has not ended.
    public static func active(_ h: AppHold?, now: Date) -> AppHold? {
        guard let h, h.level != nil || h.targetF != nil else { return nil }
        if let u = parse(h.until), u <= now { return nil }
        return h
    }

    public static func clock(_ d: Date) -> String {
        let f = DateFormatter()
        f.dateStyle = .none
        f.timeStyle = .short
        return f.string(from: d)
    }

    /// The box has your change: its hold is on (about) the level you wanted.
    public static func hasChange(_ h: AppHold?, wanted: Double) -> Bool {
        guard let l = h?.level, l.isFinite else { return false }
        return abs(l - wanted) <= nearLevels
    }

    /// "Setting 84°F…", or the not-following line.
    public static func settingLine(_ h: AppHold) -> String {
        if h.state == "not_following" { return notFollowing }
        guard let f = h.holdF else { return "Setting it…" }
        return "Setting \(BedReadout.deg(f))…"
    }

    /// What the dial's line says while the change you tapped is on its way to the bed and the
    /// box has it (nil: use the ordinary words).
    public static func sentLine(status: BedStatus?, wanted: Double) -> String? {
        guard let h = status?.appHold, hasChange(h, wanted: wanted) else { return nil }
        return settingLine(h)
    }

    public enum Verdict: Equatable, Sendable {
        /// The bed shows it.
        case applied
        /// Still going (the request, or the 12 s of an older box).
        case waiting
        /// The box has it and is putting it on the bed.
        case setting
        /// The box has it and the bed is not taking it yet; it keeps trying.
        case notFollowing
        /// An older box (or a different level held): the bed did not take it.
        case notTaken
    }

    /// What a status says about the level you tapped. `age`: seconds since the change reached
    /// the box. `sending`: the request (or its retries) is still going.
    public static func verdict(status s: BedStatus, wanted: Double, age: TimeInterval,
                               sending: Bool) -> Verdict {
        if let h = s.headingLevel, abs(h - wanted) <= nearLevels { return .applied }
        if sending { return .waiting }
        if let h = s.appHold, hasChange(h, wanted: wanted) {
            switch h.state {
            case "on": return .applied
            case "not_following": return .notFollowing
            default: return .setting
            }
        }
        return age > notTakenAfterS ? .notTaken : .waiting
    }

    /// "Holding 84°F until 11:40 pm" / "Setting 84°F…" / "On its way to 84°F · held until
    /// 11:40 pm" / the not-following line. nil without a running window. `phoneUntil`: the
    /// phone's own guess, used only when the box sent no end time.
    public static func ownerLine(_ hold: AppHold?, deviceLevel: Double?, now: Date,
                                 phoneUntil: Date? = nil,
                                 clock: (Date) -> String = HeldTemp.clock) -> String? {
        guard let h = active(hold, now: now) else { return nil }
        if h.state == "not_following" { return notFollowing }
        guard let f = h.holdF else { return nil }
        let want: String = BedReadout.deg(f)
        if h.state != "on" { return "Setting \(want)…" }
        let end: Date? = parse(h.until) ?? phoneUntil
        let onWay: Bool = {
            guard let d = deviceLevel, d.isFinite, let l = h.level else { return false }
            return abs(d - l) > nearLevels
        }()
        if onWay {
            return "On its way to \(want)" + (end.map { " · held until \(clock($0))" } ?? "")
        }
        return "Holding \(want)" + (end.map { " until \(clock($0))" } ?? "")
    }

    /// The one quiet extra phrase, for a detail screen only.
    public static func defendedNote(_ hold: AppHold?, now: Date) -> String? {
        guard let h = active(hold, now: now), let n = h.defended, n > 0 else { return nil }
        return n == 1 ? "Put back once after something else changed it."
                      : "Put back \(n) times after something else changed it."
    }
}

// MARK: - a tap that must arrive

public enum NudgeRetry {
    /// Seconds before the second and third try of one send (the same body each time).
    public static let waitsS: [Double] = [2, 5]

    /// Whether a failed send is tried again: only when it may not have arrived (no answer, a
    /// server error). A refusal (4xx) or a sign-in problem will not change by asking again.
    public static func retry(after error: Error, attempt: Int) -> Bool {
        guard attempt < waitsS.count else { return false }
        if let e = error as? APIError {
            switch e {
            case .unreachable: return true
            case .http(let code, _): return code >= 500
            default: return false
            }
        }
        return true
    }

    /// Steps from where the bed is to where the dial was taken: what Retry sends after a
    /// failure, counted at that moment so a send that did arrive is not counted twice.
    public static func stepsToReach(target: Double, heading: Double?) -> Int {
        guard let h = heading, h.isFinite, target.isFinite else { return 0 }
        return Int(((target - h) / 10).rounded())
    }
}

// MARK: - looking again while a change is being set

public enum SettlePoll {
    public static let everyS = 3.0
    public static let upToS = 60.0

    /// Keep looking every 3 s for at most a minute, only while a change is being set and the
    /// app is in front.
    public static func shouldContinue(elapsedS: Double, beingSet: Bool, foreground: Bool) -> Bool {
        foreground && beingSet && elapsedS < upToS
    }

    /// A change is being set: the dial waits for the bed, or the box says it is still sending.
    public static func beingSet(awaitingBed: Bool, status: BedStatus?, now: Date) -> Bool {
        if awaitingBed { return true }
        guard let h = HeldTemp.active(status?.appHold, now: now) else { return false }
        return h.state != "on"
    }
}
