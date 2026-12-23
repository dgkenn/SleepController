import Foundation

/// When the Watch tells the box its battery level while it is NOT streaming a night (docs/NO_WATCH.md).
/// The box warns "charge your Watch" in the evening from the last reading; during the day the only
/// reports used to come with the overnight batches, so the evening reading was half a day old.
/// This piggybacks on the background refresh the stress coach already has (every ~20 min when
/// watchOS allows it): no workout session, no new permission, one tiny POST.
public enum WatchBatteryPlan {
    /// At most one report this often (the box keeps readings 1 h apart for its drain rate).
    public static let minGapSeconds: TimeInterval = 25 * 60

    /// Report now? `level` is `WKInterfaceDevice.batteryLevel` (0...1, or -1 when unknown).
    /// Not while the overnight stream runs (its batches carry the level), not when unknown,
    /// not twice inside the gap.
    public static func due(now: Date, lastReport: Date?, level: Float, streaming: Bool) -> Bool {
        guard !streaming, level >= 0, level <= 1 else { return false }
        guard let last = lastReport else { return true }
        let gap = now.timeIntervalSince(last)
        return gap < 0 || gap >= minGapSeconds      // a clock that went backwards reports too
    }

    /// The percent as the box takes it (0...100, one decimal).
    public static func percent(_ level: Float) -> Double {
        (Double(max(0, min(1, level))) * 1000).rounded() / 10
    }
}
