import Foundation

// Private usage counts: how often each screen is opened, per local day, sent to the box
// (POST /usage, which adds them up). Only screen names and numbers. Pure logic; the app keeps
// it in UserDefaults.

/// One day's counts on their way to the box.
public struct UsageBatch: Equatable, Sendable {
    public var day: String
    public var counts: [String: Int]

    public init(day: String, counts: [String: Int]) {
        self.day = day
        self.counts = counts
    }

    public var body: [String: Any] { ["day": day, "counts": counts] }
}

public struct UsageCounter: Codable, Equatable, Sendable {
    /// day -> screen name -> times
    public private(set) var days: [String: [String: Int]] = [:]

    public static let maxNames = 60
    /// Days kept while the box cannot be reached (the oldest go first).
    public static let maxDays = 14

    public init() {}

    public var isEmpty: Bool { days.isEmpty }

    /// [a-z0-9.]{1,40}
    public static func valid(_ name: String) -> Bool {
        let bytes = name.utf8
        guard bytes.count >= 1, bytes.count <= 40 else { return false }
        return bytes.allSatisfy { (b: UInt8) -> Bool in
            (b >= 97 && b <= 122) || (b >= 48 && b <= 57) || b == 46
        }
    }

    /// The local day, "2026-12-31".
    public static func day(_ date: Date, calendar: Calendar = .current) -> String {
        var cal = Calendar(identifier: .gregorian)
        cal.timeZone = calendar.timeZone
        let c = cal.dateComponents([.year, .month, .day], from: date)
        return String(format: "%04d-%02d-%02d", c.year ?? 0, c.month ?? 0, c.day ?? 0)
    }

    public mutating func add(_ name: String, day: String, count: Int = 1) {
        guard UsageCounter.valid(name), count > 0, !day.isEmpty else { return }
        var counts: [String: Int] = days[day] ?? [:]
        if counts[name] == nil && counts.count >= UsageCounter.maxNames { return }
        counts[name] = min(1_000_000, (counts[name] ?? 0) + min(count, 1_000_000))
        days[day] = counts
        trim()
    }

    public mutating func merge(_ other: UsageCounter) {
        for (day, counts) in other.days {
            put(day: day, counts: counts)
        }
    }

    /// Everything there is to send, oldest day first; the counter is left empty.
    public mutating func takeForSending() -> [UsageBatch] {
        let out: [UsageBatch] = days.keys.sorted().map { (d: String) -> UsageBatch in
            UsageBatch(day: d, counts: days[d] ?? [:])
        }
        days = [:]
        return out
    }

    /// Back after a send that failed: added to whatever was counted meanwhile.
    public mutating func putBack(_ batches: [UsageBatch]) {
        for b in batches { put(day: b.day, counts: b.counts) }
    }

    private mutating func put(day: String, counts: [String: Int]) {
        for name in counts.keys.sorted() {
            add(name, day: day, count: counts[name] ?? 0)
        }
    }

    private mutating func trim() {
        while days.count > UsageCounter.maxDays, let oldest = days.keys.min() {
            days[oldest] = nil
        }
    }
}

/// When the counts may be sent.
public enum UsageSchedule {
    /// Between sends.
    public static let every: TimeInterval = 6 * 3600
    /// Nothing is sent this soon after launch.
    public static let afterLaunch: TimeInterval = 60

    /// Seconds still to wait after launch before looking.
    public static func wait(now: Date, launched: Date) -> TimeInterval {
        max(0, afterLaunch - now.timeIntervalSince(launched))
    }

    public static func due(now: Date, launched: Date, lastSent: Date?) -> Bool {
        if now.timeIntervalSince(launched) < afterLaunch { return false }
        guard let last = lastSent else { return true }
        let since: TimeInterval = now.timeIntervalSince(last)
        // a last send "in the future" means the clock moved: send
        return since >= every || since < 0
    }
}

public extension APIClient {
    /// POST /usage: the box adds these to its totals for the day.
    func sendUsage(_ batch: UsageBatch) async throws {
        try await request("POST", "/usage", json: batch.body)
    }
}
