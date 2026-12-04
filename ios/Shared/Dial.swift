import Foundation

/// The Eight Sleep dial (-10 ... +10) and the Pod's device level (-100 ... +100), and their °F.
///
/// Mirrors `sleepctl/controller/calibration.py`: Eight Sleep's own non-linear level -> water °F
/// table (pyEight's RAW_TO_FAHRENHEIT_MAP), interpolated between whole-degree anchors. The dial
/// the Eight Sleep app shows is simply level / 10. °F is the WATER in the cover, not what the
/// surface feels like, which is why the app leads with the dial.
public enum Dial {
    /// (level, °F) anchors, strictly increasing in °F (repeated temperatures collapsed).
    static let anchors: [(level: Double, f: Double)] = {
        let raw: [(Int, Int)] = [
            (-100, 55), (-99, 56), (-97, 57), (-95, 58), (-94, 59), (-92, 60), (-90, 61),
            (-86, 62), (-81, 63), (-77, 64), (-72, 65), (-68, 66), (-63, 67), (-58, 68),
            (-54, 69), (-49, 70), (-44, 71), (-40, 72), (-35, 73), (-31, 74), (-26, 75),
            (-21, 76), (-18, 77), (-17, 77), (-12, 78), (-7, 79), (-3, 80), (1, 81), (4, 82),
            (7, 83), (10, 84), (14, 85), (16, 86), (17, 86), (20, 87), (23, 88), (26, 89),
            (29, 90), (32, 91), (35, 92), (38, 93), (41, 94), (44, 95), (48, 96), (51, 97),
            (54, 98), (57, 99), (60, 100), (63, 101), (66, 102), (69, 103), (72, 104),
            (75, 105), (78, 106), (80, 107), (81, 107), (85, 108), (88, 109), (92, 110),
            (100, 111),
        ]
        var out: [(level: Double, f: Double)] = []
        for (l, f) in raw where out.last.map({ Double(f) > $0.f }) ?? true {
            out.append((level: Double(l), f: Double(f)))
        }
        return out
    }()

    public static let minF = 55.0
    public static let maxF = 110.0

    /// Water °F for a device level (-100 ... 100).
    public static func fahrenheit(level: Double) -> Double {
        let pts = anchors
        guard let first = pts.first, let last = pts.last else { return 81 }
        if level <= first.level { return first.f }
        if level >= last.level { return last.f }
        for i in 0..<(pts.count - 1) {
            let a = pts[i], b = pts[i + 1]
            if a.level <= level && level <= b.level {
                let frac = b.level == a.level ? 0 : (level - a.level) / (b.level - a.level)
                return ((a.f + frac * (b.f - a.f)) * 100).rounded() / 100
            }
        }
        return last.f
    }

    /// Device level for a water °F (clamped to 55-110 °F).
    public static func level(fahrenheit: Double) -> Int {
        let f = min(maxF, max(minF, fahrenheit))
        let pts = anchors
        guard let first = pts.first, let last = pts.last else { return 0 }
        if f <= first.f { return Int(first.level) }
        if f >= last.f { return Int(last.level) }
        for i in 0..<(pts.count - 1) {
            let a = pts[i], b = pts[i + 1]
            if a.f <= f && f <= b.f {
                let frac = (f - a.f) / (b.f - a.f)
                // floor(x + 0.5), exactly as calibration.py rounds
                return Int((a.level + frac * (b.level - a.level) + 0.5).rounded(.down))
            }
        }
        return Int(last.level)
    }

    /// The Eight Sleep app's number for a level: level / 10, one decimal.
    public static func dial(level: Double) -> Double { (level / 10 * 10).rounded() / 10 }

    public static func dial(fahrenheit: Double) -> Double {
        dial(level: Double(level(fahrenheit: fahrenheit)))
    }

    /// "−4.4", "+2.0", "0.0" -- a real minus sign like the Eight Sleep app.
    public static func format(_ dial: Double) -> String {
        let v = (dial * 10).rounded() / 10
        if v > 0 { return String(format: "+%.1f", v) }
        if v < 0 { return String(format: "\u{2212}%.1f", -v) }
        return "0.0"
    }

    /// °F change for ONE dial step from where the bed is heading (the Eight Sleep +/- button):
    /// ten device levels, which is 2-4 °F depending on where on the curve you are.
    public static func stepDeltaF(fromLevel level: Double, steps: Int) -> Double {
        let target = max(-100, min(100, level + Double(steps) * 10))
        return fahrenheit(level: target) - fahrenheit(level: level)
    }
}
