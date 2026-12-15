import Foundation

/// Whole-night coverage of the signals the box stages sleep from (fix #5: on 2026-12-14/15 the
/// Watch streamed only 01:37-06:28 of a 23:00-07:21 night). Pure logic, tested in
/// `Tests/NightCoverageTests.swift`:
///   WristCheck     on the Watch: is it still on the wrist? Sent as `worn` with every window, so
///                  the box doesn't read a Watch lying on the nightstand as deep stillness.
///   PhoneFallback  on the iPhone: should the nightstand sensors (sound, pickups, the 19 kHz
///                  sonar for breathing) start because the Watch isn't covering the night?

/// On the wrist or not, from what an overnight workout session gives us (watchOS has no public
/// wrist-detection API): worn, the Watch measures heart rate every few seconds and the arm moves
/// now and then. Off the wrist means NO heart rate for 10 min AND no real movement in those
/// 10 min (a Watch on a table). Once off, only a heart rate brings it back: picking the Watch up
/// moves it without putting it on.
public struct WristCheck: Equatable, Sendable {
    /// How long without a heart rate (and without movement) before the Watch says "off".
    public static let quietSeconds: TimeInterval = 600
    /// A window's movement count (Actigraphy PIM, g) above this is a real movement: the line
    /// HeartStreamer already uses for "still".
    public static let movedPIM = 3.0

    public private(set) var worn = true
    private var lastHeartRate: Date
    private var lastMoved: Date

    /// `now`: when the session started (the heart rate gets 10 min to show up).
    public init(now: Date = Date()) {
        lastHeartRate = now
        lastMoved = now
    }

    /// A heart-rate sample arrived: on the wrist.
    public mutating func heartRate(at t: Date) {
        lastHeartRate = t
        worn = true
    }

    /// One movement window (its PIM, nil when too few samples); returns whether it is worn.
    @discardableResult
    public mutating func window(pim: Double?, at t: Date) -> Bool {
        if let p = pim, p > Self.movedPIM { lastMoved = t }
        if worn, t.timeIntervalSince(lastHeartRate) >= Self.quietSeconds,
           t.timeIntervalSince(lastMoved) >= Self.quietSeconds {
            worn = false
        }
        return worn
    }
}

/// When the iPhone on the nightstand stands in for the Watch. iOS lets an app start the
/// microphone only in the foreground, so this runs from the app's status poll (and the bedtime
/// routine always starts it); once listening, the audio background mode keeps it going all
/// night. The sonar itself is switched by the box (`sonar` in the /nightstand/ingest reply): on
/// while the Watch isn't covering the night, off again once it is.
public enum PhoneFallback {
    /// The Watch hasn't covered the night for this long: the phone takes over (the box's
    /// `SONAR_AFTER_WATCH_GAP_S`).
    public static let watchGapSeconds = 300.0
    /// At most one automatic start this often (no microphone permission, a call holding it).
    public static let retrySeconds: TimeInterval = 600
    /// Not again this soon after the sensors were stopped ("I'm awake", or 14 h ran out).
    public static let afterStopSeconds: TimeInterval = 3 * 3600

    /// Is the Watch covering the night: on the wrist and sent a worn window in the last 5 min?
    /// A box that doesn't say (no `watch_stream`) counts as covered, as before.
    public static func watchCovering(_ ws: WatchStream?) -> Bool {
        guard let ws else { return true }
        if ws.worn == false { return false }
        guard let age = ws.ageS else { return false }
        return age <= watchGapSeconds
    }

    public static func shouldListen(sessionRunning: Bool, watch: WatchStream?, listening: Bool,
                                    lastAttempt: Date?, stoppedAt: Date?,
                                    now: Date = Date()) -> Bool {
        guard sessionRunning, !listening, !watchCovering(watch) else { return false }
        if let s = stoppedAt, now.timeIntervalSince(s) < afterStopSeconds { return false }
        if let a = lastAttempt, now.timeIntervalSince(a) < retrySeconds { return false }
        return true
    }
}
