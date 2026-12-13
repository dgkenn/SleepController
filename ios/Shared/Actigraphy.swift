import Foundation

/// Actigraphy counts over a window of accelerometer samples, in g -- the same definitions as the
/// box's `scripts/polar_pmd.py: actigraphy_counts` (and `scripts/reduce_motion_activity.py`), so
/// the controller's movement thresholds apply to the Watch unchanged. The Watch sends one window
/// per ~2 s at 50 Hz (100 samples), the same scale as the Verity's 2 s batches at 52 Hz.
///
///   pim  = sum |mag - mean|        zcm  = transitions of (|dev| > 0.01 g)
///   mad  = pim / n                 std  = population std of the deviations
///   pmax = max |dev|               n    = sample count
public enum Actigraphy {
    public static let zcmThresholdG = 0.01

    public struct Counts: Equatable {
        public var pim: Double
        public var zcm: Int
        public var mad: Double
        public var std: Double
        public var pmax: Double
        public var n: Int

        /// The JSON object the box's `/watch/ingest` takes as `acc`.
        public func json(fs: Double) -> [String: Any] {
            ["pim": Self.r(pim, 5), "zcm": zcm, "mad": Self.r(mad, 6), "std": Self.r(std, 6),
             "pmax": Self.r(pmax, 5), "n": n, "fs": fs]
        }

        static func r(_ v: Double, _ places: Int) -> Double {
            let p = pow(10.0, Double(places))
            return (v * p).rounded() / p
        }
    }

    /// Counts over magnitudes (g). Gravity is removed by subtracting the window's own mean.
    public static func counts(magnitudes mags: [Double]) -> Counts {
        let n = mags.count
        guard n > 0 else { return Counts(pim: 0, zcm: 0, mad: 0, std: 0, pmax: 0, n: 0) }
        let mean = mags.reduce(0, +) / Double(n)
        var pim = 0.0, sq = 0.0, pmax = 0.0, zcm = 0
        var above = abs(mags[0] - mean) > zcmThresholdG
        for (i, m) in mags.enumerated() {
            let d = m - mean
            let a = abs(d)
            pim += a
            sq += d * d
            pmax = max(pmax, a)
            if i > 0 {
                let now = a > zcmThresholdG
                if now != above { zcm += 1; above = now }
            }
        }
        return Counts(pim: pim, zcm: zcm, mad: pim / Double(n), std: (sq / Double(n)).squareRoot(),
                      pmax: pmax, n: n)
    }

    /// Counts over (x, y, z) samples in g.
    public static func counts(x: [Double], y: [Double], z: [Double]) -> Counts {
        let n = min(x.count, y.count, z.count)
        var mags = [Double]()
        mags.reserveCapacity(n)
        for i in 0..<n { mags.append((x[i] * x[i] + y[i] * y[i] + z[i] * z[i]).squareRoot()) }
        return counts(magnitudes: mags)
    }
}
