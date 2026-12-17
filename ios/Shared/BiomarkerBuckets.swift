import Foundation

/// The Biomarkers section's three buckets: outside your range, in your range, still waiting.
public enum BiomarkerBuckets {
    public typealias Split = (outside: [Biomarker], inRange: [Biomarker], waiting: [Biomarker])

    /// status "high" / "low": outside (less favourable side first, then the furthest out);
    /// "normal": in range (box order); anything else (insufficient, missing): waiting, by name.
    public static func split(_ markers: [Biomarker]) -> Split {
        var outside: [Biomarker] = []
        var inside: [Biomarker] = []
        var waiting: [Biomarker] = []
        for m in markers {
            switch (m.status ?? "").lowercased() {
            case "high", "low": outside.append(m)
            case "normal": inside.append(m)
            default: waiting.append(m)
            }
        }
        let keyed: [(m: Biomarker, favourable: Bool, out: Double, name: String)] =
            outside.map { (m: Biomarker) -> (m: Biomarker, favourable: Bool, out: Double, name: String) in
                (m: m, favourable: isFavourable(m), out: howFarOut(m), name: m.title.lowercased())
            }
        let ordered = keyed.sorted { (a, b) -> Bool in
            if a.favourable != b.favourable { return !a.favourable }
            if a.out != b.out { return a.out > b.out }
            return a.name < b.name
        }
        let sortedWaiting: [Biomarker] = waiting.sorted { (a: Biomarker, b: Biomarker) -> Bool in
            a.title.localizedCaseInsensitiveCompare(b.title) == .orderedAscending
        }
        return (outside: ordered.map { $0.m }, inRange: inside, waiting: sortedWaiting)
    }

    /// Outside on the favourable side (high HRV)?
    public static func isFavourable(_ m: Biomarker) -> Bool {
        DataCenterMath.tone(status: m.status, goodDirection: m.goodDirection) == .better
    }

    /// Distance beyond the nearer edge of your range, in widths of that range (0 inside it or
    /// without a value or range). A zero-width range is measured against the edge itself.
    public static func howFarOut(_ m: Biomarker) -> Double {
        guard let v = m.latest?.value, v.isFinite, let b = m.baseline, b.hasRange,
              let lo = b.low, let hi = b.high else { return 0 }
        let beyond: Double
        let edge: Double
        if v > hi { beyond = v - hi; edge = hi } else if v < lo { beyond = lo - v; edge = lo } else { return 0 }
        let width: Double = hi - lo
        let unit: Double = width > 0 ? width : max(abs(edge), 1)
        return beyond / unit
    }

    /// Why a biomarker has no value: the box's own words when the summary names it, then the
    /// biomarker's explanation, else "No value yet.".
    public static func waitingReason(_ m: Biomarker, summary: DataSummary? = nil) -> String {
        if let k = m.key, let why = summary?.waitingGroup(forKey: k)?.why,
           !why.trimmingCharacters(in: .whitespaces).isEmpty {
            return why
        }
        if let e = m.explain?.trimmingCharacters(in: .whitespacesAndNewlines), !e.isEmpty { return e }
        return "No value yet."
    }

    public static func outsideTitle(_ count: Int) -> String { "Outside your range (\(count))" }
    public static func inRangeTitle(_ count: Int) -> String { "In your range (\(count))" }
    public static func waitingTitle(_ count: Int) -> String { "Still waiting for data (\(count))" }
}
