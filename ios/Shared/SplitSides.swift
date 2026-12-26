import Foundation

// Two sides of the bed (GET / PUT /bed/sides, dashboard/api/app/bed_sides.py): the side you
// sleep on follows Autopilot as before; the other side can get its own temperature, on/off and
// nightly times. Pure and tested (SplitSidesTests). Every field is optional and decoded on its
// own: an older box answers 404 (`APIError.http(404, _)`), a newer one may add fields.

public struct SidesReply: Codable, Equatable, Sendable {
    public var split: Bool?
    /// The side the box reads (left | right).
    public var mySide: String?
    public var otherSide: String?
    /// The side you chose (nil until you do: never guessed).
    public var chosenSide: String?
    /// The side the Eight Sleep account is set to.
    public var assignedSide: String?
    /// Does the other side have its own Eight Sleep profile (nil: not known yet).
    public var separate: Bool?
    public var tempF: Double?
    public var on: Bool?
    public var onAt: String?
    public var offAt: String?
    /// unused | needs_person | sending | ok | off | by_hand | not_following | refused |
    /// read_only | waiting
    public var state: String?
    public var bedTempF: Double?
    public var detail: String?

    enum CodingKeys: String, CodingKey {
        case split, mySide, otherSide, chosenSide, assignedSide, separate, tempF, on, onAt, offAt
        case state, bedTempF, detail
    }

    public init() {}

    public init(from decoder: Decoder) throws {
        guard let c = try? decoder.container(keyedBy: CodingKeys.self) else { return }
        split = try? c.decodeIfPresent(Bool.self, forKey: .split)
        mySide = try? c.decodeIfPresent(String.self, forKey: .mySide)
        otherSide = try? c.decodeIfPresent(String.self, forKey: .otherSide)
        chosenSide = try? c.decodeIfPresent(String.self, forKey: .chosenSide)
        assignedSide = try? c.decodeIfPresent(String.self, forKey: .assignedSide)
        separate = try? c.decodeIfPresent(Bool.self, forKey: .separate)
        tempF = try? c.decodeIfPresent(Double.self, forKey: .tempF)
        on = try? c.decodeIfPresent(Bool.self, forKey: .on)
        onAt = try? c.decodeIfPresent(String.self, forKey: .onAt)
        offAt = try? c.decodeIfPresent(String.self, forKey: .offAt)
        state = try? c.decodeIfPresent(String.self, forKey: .state)
        bedTempF = try? c.decodeIfPresent(Double.self, forKey: .bedTempF)
        detail = try? c.decodeIfPresent(String.self, forKey: .detail)
    }
}

/// A partial change to send (PUT /bed/sides): only what was touched. `onAt` / `offAt` of ""
/// clear a time.
public struct SidesPatch: Equatable, Sendable {
    public var split: Bool?
    public var tempF: Double?
    public var on: Bool?
    public var onAt: String?
    public var offAt: String?
    public var mySide: String?

    public init(split: Bool? = nil, tempF: Double? = nil, on: Bool? = nil, onAt: String? = nil,
                offAt: String? = nil, mySide: String? = nil) {
        self.split = split
        self.tempF = tempF
        self.on = on
        self.onAt = onAt
        self.offAt = offAt
        self.mySide = mySide
    }

    public var isEmpty: Bool { self == SidesPatch() }

    /// This patch with a newer one on top: the latest value of each field wins.
    public func merged(with newer: SidesPatch) -> SidesPatch {
        SidesPatch(split: newer.split ?? split, tempF: newer.tempF ?? tempF, on: newer.on ?? on,
                   onAt: newer.onAt ?? onAt, offAt: newer.offAt ?? offAt,
                   mySide: newer.mySide ?? mySide)
    }

    /// Only the fields that were set.
    public func json() -> [String: Any] {
        var b: [String: Any] = [:]
        if let v = split { b["split"] = v }
        if let v = tempF { b["temp_f"] = (v * 10).rounded() / 10 }
        if let v = on { b["on"] = v }
        if let v = onAt { b["on_at"] = v }
        if let v = offAt { b["off_at"] = v }
        if let v = mySide { b["my_side"] = v }
        return b
    }

    public func touchesTemperature() -> Bool { tempF != nil }

    /// What is left to confirm once `sent` went through: a field you changed again meanwhile
    /// stays (the newest value always wins), the rest is the box's now.
    public func removing(_ sent: SidesPatch) -> SidesPatch {
        SidesPatch(split: split == sent.split ? nil : split,
                   tempF: tempF == sent.tempF ? nil : tempF,
                   on: on == sent.on ? nil : on,
                   onAt: onAt == sent.onAt ? nil : onAt,
                   offAt: offAt == sent.offAt ? nil : offAt,
                   mySide: mySide == sent.mySide ? nil : mySide)
    }
}

/// What the card shows: the box's last reply with your own unconfirmed changes on top.
public struct SidesShown: Equatable, Sendable {
    public var split: Bool
    public var tempF: Double
    public var on: Bool
    public var onAt: String
    public var offAt: String
    public var mySide: String?
    /// The side you chose; nil asks the question.
    public var chosenSide: String?
    public var otherSide: String
    public var state: String
    public var detail: String?
    /// Which side(s) the Eight Sleep account holds: left | right | both (nil: not known).
    public var assignedSide: String? = nil

    /// The other side has nobody of its own in Eight Sleep, so nothing can be sent to it: the
    /// card shows what to do instead of a temperature that goes nowhere (2026-12-26).
    public var needsSetup: Bool { split && state == "needs_person" }
}

public enum SplitSides {
    /// Where the other side starts when nothing was ever set (a mild room-temperature sleep).
    public static let defaultTempF = 78.0
    public static let debounceS = 0.7

    public static func opposite(_ side: String?) -> String? {
        switch side {
        case "left": return "right"
        case "right": return "left"
        default: return nil
        }
    }

    /// The reply with `pending` (taps and switches not yet confirmed) on top.
    public static func shown(reply: SidesReply?, pending: SidesPatch) -> SidesShown {
        let r: SidesReply = reply ?? SidesReply()
        let mine: String? = pending.mySide ?? r.chosenSide ?? r.mySide
        let other: String = (pending.mySide.flatMap { opposite($0) }) ?? r.otherSide
            ?? opposite(mine) ?? "right"
        let hasPending: Bool = !pending.isEmpty
        var state: String = r.state ?? "waiting"
        // a change on its way says so, whatever the box last reported
        if hasPending && state != "needs_person" && (pending.tempF != nil || pending.on != nil) {
            state = "sending"
        }
        return SidesShown(split: pending.split ?? r.split ?? false,
                          tempF: pending.tempF ?? r.tempF ?? defaultTempF,
                          on: pending.on ?? r.on ?? true,
                          onAt: pending.onAt ?? r.onAt ?? "",
                          offAt: pending.offAt ?? r.offAt ?? "",
                          mySide: mine, chosenSide: pending.mySide ?? r.chosenSide,
                          otherSide: other, state: state, detail: r.detail,
                          assignedSide: r.assignedSide)
    }

    /// The side you sleep on has to be asked once: split is on and nothing was chosen.
    public static func needsSideChoice(_ s: SidesShown) -> Bool {
        s.split && s.chosenSide == nil
    }

    // MARK: the temperature, on the same dial as the main control

    /// The Eight Sleep dial number for a water °F ("-4.4", "+2.0").
    public static func dialText(tempF: Double) -> String {
        Dial.format(Dial.dial(fahrenheit: tempF))
    }

    /// One dial step (ten device levels) from `tempF`, as °F to one decimal, kept on the dial.
    public static func stepped(tempF: Double, steps: Int) -> Double {
        let level: Double = Double(Dial.level(fahrenheit: tempF))
        let to: Double = max(-100, min(100, level + Double(steps) * 10))
        // the box refuses anything outside the Pod's 55-110 °F (the dial's top maps to 111)
        let f: Double = (Dial.fahrenheit(level: to) * 10).rounded() / 10
        return max(Dial.minF, min(Dial.maxF, f))
    }

    // MARK: times

    /// "22:30" -> (22, 30); nil for "" or anything else.
    public static func clock(_ hhmm: String) -> (hour: Int, minute: Int)? {
        let p: [Int] = hhmm.split(separator: ":").compactMap { Int($0) }
        guard p.count == 2, (0..<24).contains(p[0]), (0..<60).contains(p[1]) else { return nil }
        return (p[0], p[1])
    }

    public static func hhmm(hour: Int, minute: Int) -> String {
        String(format: "%02d:%02d", hour, minute)
    }

    // MARK: words

    public static func sideName(_ side: String?) -> String { side == "left" ? "left" : "right" }

    /// "Both sides the same" when off; "Right side 78°F · on" when on.
    public static func rowLine(_ s: SidesShown) -> String {
        guard s.split else { return "Both sides the same" }
        let name: String = sideName(s.otherSide).capitalized
        if s.needsSetup { return "\(name) side not set up yet" }
        if !s.on { return "\(name) side off" }
        return "\(name) side \(BedReadout.deg(s.tempF))"
    }

    /// The state in plain words (nil: nothing to say). `retry`: what to do is in the line.
    public static func stateLine(_ s: SidesShown) -> String? {
        let name: String = sideName(s.otherSide)
        switch s.state {
        case "needs_person":
            return needsPerson(other: name, mine: s.mySide)
        case "sending":
            return "Setting the \(name) side…"
        case "ok":
            return s.on ? "The \(name) side is holding \(BedReadout.deg(s.tempF))."
                        : "The \(name) side is off."
        case "off":
            return "The \(name) side is off."
        case "by_hand":
            return "Changed on that side. Change it here to take over."
        case "not_following":
            return "The \(name) side isn't taking it yet. Still trying."
        case "refused":
            let why: String = (s.detail ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
            let todo: String = "In the Eight Sleep app, check that the \(name) side has its own profile and is switched on."
            return why.isEmpty ? "Eight Sleep wouldn't set the \(name) side. \(todo)"
                               : "Eight Sleep wouldn't set the \(name) side: \(why). \(todo)"
        case "read_only":
            return "Nothing is sent to the \(name) side while the bed is view only."
        case "waiting":
            return "Waiting for the bed's computer to report the \(name) side."
        default:
            return nil
        }
    }

    /// The needs-person words, said for whichever side is the other one.
    public static func needsPerson(other: String, mine: String?) -> String {
        let me: String = mine ?? opposite(other) ?? "left"
        return "The \(other) side needs its own Eight Sleep profile. In the Eight Sleep app, set yourself to the \(me) side and add the other person on the \(other). This starts by itself after that."
    }

    /// What to do in the Eight Sleep app, in order, before the other side can be set at all.
    public static func setupSteps(_ s: SidesShown) -> [String] {
        let other: String = sideName(s.otherSide)
        let me: String = opposite(other) ?? "left"
        var steps: [String] = []
        if s.assignedSide != me {
            steps.append("In the Eight Sleep app, set your side to \(me), not both sides.")
        }
        steps.append("Add the other person to the \(other) side there, with their own profile.")
        steps.append("Come back here. The \(other) side's controls open by themselves.")
        return steps
    }

    /// Why nothing happens yet.
    public static func setupWhy(_ s: SidesShown) -> String {
        let other: String = sideName(s.otherSide)
        if s.assignedSide == "both" {
            return "Your Eight Sleep account has both sides, so both get your temperature. The \(other) side can't be set on its own yet."
        }
        return "Nobody is on the \(other) side in Eight Sleep, so it can't be set yet."
    }

    /// The card's lines for the side you sleep on.
    public static func mineLine(_ s: SidesShown) -> String {
        if let m = s.chosenSide ?? s.mySide { return "Your side (\(m)) · automatic" }
        return "Your side · automatic"
    }

    /// A state that deserves the warm colour (something needs doing).
    public static func isProblem(_ state: String) -> Bool {
        ["needs_person", "refused", "not_following", "by_hand"].contains(state)
    }
}

extension APIClient {
    /// GET /bed/sides. An older box answers 404 (`APIError.http(404, _)`).
    public func sides() async throws -> SidesReply {
        try decode(SidesReply.self, try await request("GET", "/bed/sides"))
    }

    /// PUT /bed/sides with only the fields touched; the reply is the box's view after it.
    public func putSides(_ patch: SidesPatch) async throws -> SidesReply {
        try decode(SidesReply.self, try await request("PUT", "/bed/sides", json: patch.json()))
    }
}
