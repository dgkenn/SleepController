import Foundation

// "What moves you": a finding's per-night values as a dot plot, nights with the factor against
// nights without, and the two medians (docs/DATA_TAB_V2.md D4). Unit coordinates: x 0...1
// across (the "without" column on the left, "with" on the right), y 0 bottom ... 1 top.

/// One night behind a finding (additive `nights` on each finding of /datacenter/drivers).
public struct DriverNight: Decodable, Equatable, Sendable {
    public var date: String?
    /// the factor was present that night
    public var with: Bool?
    public var value: Double?

    public init(date: String? = nil, with: Bool? = nil, value: Double? = nil) {
        self.date = date; self.with = with; self.value = value
    }

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: DCAnyKey.self)
        date = c.dcText("date")
        with = c.dcBool("with")
        value = c.dcNumber("value")
    }
}

public struct DriverDot: Equatable, Sendable {
    public var x: Double
    public var y: Double
    public var date: String
    public var value: Double
}

public struct DriverAxisTick: Equatable, Sendable {
    public var y: Double
    public var text: String
}

public struct DriverDotsLayout: Equatable, Sendable {
    public var withoutDots: [DriverDot]
    public var withDots: [DriverDot]
    /// column centres
    public var withoutX: Double
    public var withX: Double
    /// median heights, nil without nights on that side
    public var withoutMedianY: Double?
    public var withMedianY: Double?
    public var withoutMedian: Double?
    public var withMedian: Double?
    public var withLabel: String
    public var withoutLabel: String
    public var yTicks: [DriverAxisTick]
    public var isEmpty: Bool
    public var spoken: String

    static func median(_ v: [Double]) -> Double? {
        guard !v.isEmpty else { return nil }
        let s: [Double] = v.sorted()
        let m: Int = s.count / 2
        return s.count % 2 == 1 ? s[m] : (s[m - 1] + s[m]) / 2
    }

    public static func make(_ f: DriverFinding, maxNights: Int = 120) -> DriverDotsLayout {
        let nights: [DriverNight] = Array((f.nights ?? []).prefix(maxNights)).filter {
            (n: DriverNight) -> Bool in n.with != nil && (n.value?.isFinite ?? false)
        }
        let withN: [DriverNight] = nights.filter { (n: DriverNight) -> Bool in n.with == true }
        let withoutN: [DriverNight] = nights.filter { (n: DriverNight) -> Bool in n.with == false }
        let withV: [Double] = withN.compactMap { (n: DriverNight) -> Double? in n.value }
        let withoutV: [Double] = withoutN.compactMap { (n: DriverNight) -> Double? in n.value }
        let d = LanePlot.domain(withV + withoutV)
        let withX: Double = 0.75
        let withoutX: Double = 0.25
        // a fixed spread so the dots of one column do not sit on top of each other
        func dots(_ list: [DriverNight], centre: Double) -> [DriverDot] {
            list.enumerated().map { (i: Int, n: DriverNight) -> DriverDot in
                let jitter: Double = (Double((i * 7) % 11) / 10.0 - 0.5) * 0.3
                return DriverDot(x: centre + jitter, y: LanePlot.y(n.value ?? 0, lo: d.lo, hi: d.hi),
                                 date: n.date ?? "", value: n.value ?? 0)
            }
        }
        let mWith: Double? = median(withV)
        let mWithout: Double? = median(withoutV)
        var ticks: [DriverAxisTick] = []
        if !nights.isEmpty {
            let lo: Double = d.lo
            let hi: Double = d.hi
            for frac in [0.0, 0.5, 1.0] {
                let v: Double = lo + (hi - lo) * frac
                ticks.append(DriverAxisTick(y: frac, text: DCFormat.number(v)))
            }
        }
        let factor: String = f.factor.map { (s: String) -> String in DCKey.human(s) } ?? "Factor"
        let unit: String? = f.unit
        var spoken: String = factor + " against " + (f.outcome.map { DCKey.human($0).lowercased() } ?? "the outcome") + "."
        if nights.isEmpty {
            spoken += " No nights to show yet."
        } else {
            if let a = mWith {
                spoken += " With it: typical " + DCFormat.number(a, unit: unit) + " over \(withV.count) nights."
            }
            if let b = mWithout {
                spoken += " Without it: typical " + DCFormat.number(b, unit: unit) + " over \(withoutV.count) nights."
            }
        }
        return DriverDotsLayout(
            withoutDots: dots(withoutN, centre: withoutX), withDots: dots(withN, centre: withX),
            withoutX: withoutX, withX: withX,
            withoutMedianY: mWithout.map { (v: Double) -> Double in LanePlot.y(v, lo: d.lo, hi: d.hi) },
            withMedianY: mWith.map { (v: Double) -> Double in LanePlot.y(v, lo: d.lo, hi: d.hi) },
            withoutMedian: mWithout, withMedian: mWith,
            withLabel: "With (\(withV.count))", withoutLabel: "Without (\(withoutV.count))",
            yTicks: ticks, isEmpty: nights.isEmpty, spoken: spoken)
    }
}
