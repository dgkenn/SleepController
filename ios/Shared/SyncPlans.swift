import Foundation

/// The one-time Apple Health history backfill (App/HealthSync.swift), as pure rules (tested in
/// Tests/SyncPlansTests.swift). Every kind is read back `yearsBack` years, newest week first, a
/// week per query, uploaded in batches of `batch`; a cursor per kind makes it resumable, and
/// failures back off 1, 2, 4 ... minutes up to 6 hours. The box stores every sample with an
/// upsert, so a batch sent twice (a resumed week) is kept once.
enum HealthBackfillPlan {
    static let yearsBack = 3
    static let stepDays = 7
    static let batch = 1000
    static let maxBackoff: TimeInterval = 6 * 3600

    /// How far back the backfill reads.
    static func floor(from start: Date, calendar: Calendar = .current) -> Date {
        calendar.date(byAdding: .year, value: -yearsBack, to: start)
            ?? start.addingTimeInterval(-Double(yearsBack) * 365.25 * 86400)
    }

    /// The next window to read, walking back from `until` (exclusive) to `floor`; nil when done.
    static func nextWindow(until: Date, floor: Date, stepDays: Int = stepDays) -> DateInterval? {
        guard until > floor else { return nil }
        let start = max(floor, until.addingTimeInterval(-Double(max(1, stepDays)) * 86400))
        return DateInterval(start: start, end: until)
    }

    /// The wait after `failures` failed attempts in a row (0: none).
    static func backoff(failures: Int) -> TimeInterval {
        guard failures > 0 else { return 0 }
        let minutes = pow(2.0, Double(min(failures - 1, 20)))
        return min(maxBackoff, minutes * 60)
    }

    /// Contiguous index ranges of at most `size` items covering `count` items.
    static func batches(count: Int, size: Int = batch) -> [Range<Int>] {
        guard count > 0, size > 0 else { return [] }
        return stride(from: 0, to: count, by: size).map { $0..<min($0 + size, count) }
    }
}

/// The Watch's continuous heartbeat runs (Watch/HeartStreamer.swift), as pure rules (tested).
///
/// Duty cycle: one 5-minute run of the 800 Hz accelerometer every 30 minutes while asleep (the
/// box's `capture.bcg_run_every_s`: 0 while falling asleep, with no session, or when a chest
/// strap already streams beats), started only while you lie still with the Watch on. That is
/// 1/6 of the night at the fast rate, on top of the 30-s windows. Each run is uploaded in 60-s
/// parts that share `run_t0`, so the box stitches one unbroken beat series (docs/BIOSIGNALS.md).
enum BeatRunPlan {
    static let runSeconds = 300.0
    static let defaultEverySeconds = 1800.0
    static let partSeconds = 60.0
    /// The shortest run worth sending (the Watch came off, the session ended early).
    static let minSeconds = 60.0
    /// With no word from the box (an older box), the first run waits this long into the stream.
    static let firstRunWithoutBoxSeconds = 1800.0
    /// Settings switch (Watch: "5-min heart runs"), default on.
    static let enabledKey = "watch.beatRuns"

    static func enabled(_ defaults: UserDefaults = .standard) -> Bool {
        defaults.object(forKey: enabledKey) as? Bool ?? true
    }

    /// Start a run now?
    static func due(now: Date, lastRun: Date?, streamStart: Date?, everySeconds: Double,
                    boxDecided: Bool, enabled: Bool, worn: Bool, still: Bool,
                    ending: Bool) -> Bool {
        guard enabled, everySeconds > 0, worn, still, !ending, let streamStart else { return false }
        if !boxDecided, now.timeIntervalSince(streamStart) < firstRunWithoutBoxSeconds { return false }
        if let last = lastRun { return now.timeIntervalSince(last) >= everySeconds }
        return true
    }

    /// The run's samples cut into parts of `partSeconds` at `rate` (the last may be shorter).
    static func parts(count: Int, rate: Double) -> [Range<Int>] {
        let per = max(1, Int((partSeconds * rate).rounded()))
        return HealthBackfillPlan.batches(count: count, size: per)
    }
}
