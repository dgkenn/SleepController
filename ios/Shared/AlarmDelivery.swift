import Foundation

// Getting "alarm off" to the bed (pure, tested): retried on a network failure, then confirmed
// from the status, and dropped as soon as the alarm is wanted again.

/// When the alarm was last asked for (set, turned back on, snoozed) and last turned off. Kept
/// in the App Group, so a retry in one process stops for a change made in another.
public enum AlarmSwitch {
    static let onKey = "alarm.on.at"
    static let offKey = "alarm.off.at"

    public static func markOn(_ at: Date = Date(), in d: UserDefaults = Store.shared.defaults) {
        d.set(at.timeIntervalSince1970, forKey: onKey)
    }

    public static func markOff(_ at: Date = Date(), in d: UserDefaults = Store.shared.defaults) {
        d.set(at.timeIntervalSince1970, forKey: offKey)
    }

    public static func turnedOn(since: Date, in d: UserDefaults = Store.shared.defaults) -> Bool {
        d.double(forKey: onKey) > since.timeIntervalSince1970
    }

    public static func turnedOff(since: Date, in d: UserDefaults = Store.shared.defaults) -> Bool {
        d.double(forKey: offKey) > since.timeIntervalSince1970
    }
}

/// What the Watch tells the phone, so the phone's own backup alarm goes too.
public struct AlarmRelay: Equatable, Sendable {
    public var off: Bool
    public var at: Date

    public init(off: Bool, at: Date) {
        self.off = off
        self.at = at
    }

    public var payload: [String: Any] {
        ["alarm": off ? "off" : "on", "at": at.timeIntervalSince1970]
    }

    public init?(_ m: [String: Any]) {
        guard let a = m["alarm"] as? String, a == "off" || a == "on",
              let t = m["at"] as? Double else { return nil }
        self.init(off: a == "off", at: Date(timeIntervalSince1970: t))
    }

    /// A queued message can arrive late: not once the opposite was asked for since, and not
    /// for an earlier night's alarm.
    public func applies(now: Date = Date(), in d: UserDefaults = Store.shared.defaults) -> Bool {
        guard now.timeIntervalSince(at) < 12 * 3600 else { return false }
        return off ? !AlarmSwitch.turnedOn(since: at, in: d) : !AlarmSwitch.turnedOff(since: at, in: d)
    }
}

public enum AlarmOutcome: Equatable, Sendable {
    case done           // the status shows it
    case notConfirmed   // the bed's computer has it; the status doesn't show it yet
    case notDelivered
    case cancelled      // the opposite was asked for meanwhile
}

public enum AlarmRetry {
    /// Seconds after the first try.
    public static let atS: [Double] = [1, 3, 6, 12, 20, 30]
    /// How long to wait between looks at the status once the request is in.
    public static let confirmWaitsS: [Double] = [1, 2, 3, 4, 5, 5]

    /// The waits between tries that make `atS`.
    public static func waits(_ at: [Double] = atS) -> [Double] {
        var last = 0.0
        return at.map { (t: Double) -> Double in
            let w = t - last
            last = t
            return w
        }
    }

    /// A failure worth another try: the network, or the bed's computer falling over.
    public static func worthRetrying(_ error: Error) -> Bool {
        if error is CancellationError { return false }
        guard let e = error as? APIError else { return true }
        switch e {
        case .unreachable: return true
        case .http(let code, _): return code >= 500
        default: return false
        }
    }

    public static func nap(_ seconds: Double) async {
        try? await Task.sleep(nanoseconds: UInt64(seconds * 1_000_000_000))
    }

    /// Waits in small steps, so a cancel is noticed at once. False once cancelled.
    @MainActor
    private static func wait(_ seconds: Double, cancelled: () -> Bool,
                             sleep: (Double) async -> Void) async -> Bool {
        var left = seconds
        while left > 0 {
            if cancelled() { return false }
            let step = min(0.5, left)
            await sleep(step)
            left -= step
        }
        return !cancelled()
    }

    /// Sends until the bed's computer has it. False when cancelled; throws the last error
    /// once the tries are used up (or for one that trying again cannot fix).
    @MainActor
    public static func send(_ op: () async throws -> Void, cancelled: () -> Bool,
                            at: [Double] = atS,
                            sleep: (Double) async -> Void = AlarmRetry.nap) async throws -> Bool {
        var left = waits(at)[...]
        while true {
            if cancelled() { return false }
            do {
                try await op()
                return !cancelled()
            } catch {
                if cancelled() { return false }
                guard worthRetrying(error), let next = left.popFirst() else { throw error }
                if await !wait(next, cancelled: cancelled, sleep: sleep) { return false }
            }
        }
    }

    /// `send`, then look at the status until it shows the change. `replaced`: asked before each
    /// try after the first -- a new alarm set meanwhile (on the phone) must not be wiped by a
    /// late "off".
    @MainActor
    public static func carryOut(_ goal: AlarmGoal, send op: () async throws -> Void,
                                status: () async throws -> BedStatus,
                                cancelled: () -> Bool,
                                replaced: (BedStatus) -> Bool = { _ in false },
                                at: [Double] = atS,
                                sleep: (Double) async -> Void = AlarmRetry.nap) async -> AlarmOutcome {
        var tried = false
        var gone = false
        do {
            let sent: Bool = try await send({
                if tried {
                    let now: BedStatus = try await status()
                    gone = replaced(now)
                    if gone { return }
                }
                tried = true
                try await op()
            }, cancelled: { gone || cancelled() }, at: at, sleep: sleep)
            if !sent { return .cancelled }
        } catch {
            return .notDelivered
        }
        for w in confirmWaitsS {
            if await !wait(w, cancelled: cancelled, sleep: sleep) { return .cancelled }
            if let s = try? await status(), AlarmLine.isDone(goal, s) { return .done }
        }
        return .notConfirmed
    }

    /// Siri and controls: turn tonight's alarm off, and stop the bed if it is ringing. Fewer
    /// tries than in the app: the system ends an intent that takes too long.
    @MainActor
    public static func turnOffFromOutside(api: APIClient = .shared) async -> AlarmOutcome {
        let started = Date()
        AlarmSwitch.markOff(started)
        let goal = AlarmLine.goal(for: try? await api.status())
        return await carryOut(goal, send: {
            if goal == .stop { try await api.alarmOff() } else { try await api.clearWake() }
        }, status: { try await api.status() },
           cancelled: { AlarmSwitch.turnedOn(since: started) }, at: [1, 3, 6])
    }

    public static func spoken(_ o: AlarmOutcome) -> String {
        switch o {
        case .done: return "Alarm off tonight"
        case .notConfirmed: return "Sent, but the bed hasn't confirmed it is off"
        case .notDelivered: return AlarmLine.failed
        case .cancelled: return "The alarm was turned back on"
        }
    }
}

/// Work run one piece after another, where a cancel also wins over the piece already running:
/// it asks `isCurrent` after each wait (WakeAlarm's AlarmKit calls).
public final class CancellableChain: @unchecked Sendable {
    private let lock = NSLock()
    private var tail: Task<Void, Never>?
    private var generation = 0

    public init() {}

    public func cancel() {
        lock.lock()
        defer { lock.unlock() }
        generation += 1
    }

    public func isCurrent(_ g: Int) -> Bool {
        lock.lock()
        defer { lock.unlock() }
        return g == generation
    }

    /// Queued behind what is already there; `work` gets the generation of the moment it was
    /// asked for.
    public func enqueue(_ work: @escaping @Sendable (Int) async -> Void) -> Task<Void, Never> {
        lock.lock()
        defer { lock.unlock() }
        let g = generation
        let previous = tail
        let next = Task {
            await previous?.value
            await work(g)
        }
        tail = next
        return next
    }
}
