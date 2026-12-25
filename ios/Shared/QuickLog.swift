import Foundation

// One-tap logging: what each button logs, the "Logged · Undo" window, and this device's journal
// of today's taps. The same items are used by Today's bar (App/Views/QuickLogBar.swift), the
// Watch's row (Watch/WatchQuickLog.swift) and the notification buttons
// (App/CheckinNotifications.swift). Pure, tested: Tests/QuickLogTests.swift.

/// One thing a tap logs.
public struct QuickLogItem: Equatable, Sendable, Identifiable {
    /// Where it goes: caffeine / alcohol / mood are Apple Health samples the app writes (the box
    /// reads Health); a meal goes straight to the box (`POST /meal`).
    public enum Target: String, Codable, Sendable {
        case caffeine, alcohol, meal, mood
    }

    public let id: String
    public let title: String
    public let symbol: String
    public let target: Target
    /// caffeine: mg. alcohol: drinks. mood: valence -1...1. meal: unused (0).
    public let amount: Double

    public init(id: String, title: String, symbol: String, target: Target, amount: Double) {
        self.id = id
        self.title = title
        self.symbol = symbol
        self.target = target
        self.amount = amount
    }
}

public enum QuickLog {
    /// How long "Logged · Undo" stays.
    public static let undoSeconds: TimeInterval = 6

    public static let coffee = QuickLogItem(id: "coffee", title: "Coffee", symbol: "cup.and.saucer.fill",
                                            target: .caffeine, amount: 95)
    public static let espresso = QuickLogItem(id: "espresso", title: "Espresso", symbol: "cup.and.saucer",
                                              target: .caffeine, amount: 63)
    public static let tea = QuickLogItem(id: "tea", title: "Tea", symbol: "mug.fill",
                                         target: .caffeine, amount: 47)
    public static let cola = QuickLogItem(id: "cola", title: "Cola",
                                          symbol: "takeoutbag.and.cup.and.straw.fill",
                                          target: .caffeine, amount: 34)
    public static let energy = QuickLogItem(id: "energy", title: "Energy drink", symbol: "bolt.fill",
                                            target: .caffeine, amount: 80)
    public static let drink = QuickLogItem(id: "drink", title: "Drink", symbol: "wineglass.fill",
                                           target: .alcohol, amount: 1)
    public static let twoDrinks = QuickLogItem(id: "drinks2", title: "Two drinks", symbol: "wineglass",
                                               target: .alcohol, amount: 2)
    public static let meal = QuickLogItem(id: "meal", title: "Meal", symbol: "fork.knife",
                                          target: .meal, amount: 0)
    public static let snack = QuickLogItem(id: "snack", title: "Snack", symbol: "carrot.fill",
                                           target: .meal, amount: 0)

    /// The first of each list is what a plain tap logs; the rest are behind a long press.
    public static let caffeine: [QuickLogItem] = [coffee, espresso, tea, cola, energy]
    public static let alcohol: [QuickLogItem] = [drink, twoDrinks]
    public static let food: [QuickLogItem] = [meal, snack]

    /// Five faces, low to high (Apple's State of Mind valence).
    public static let moods: [QuickLogItem] = [
        QuickLogItem(id: "mood.1", title: "😣", symbol: "face.dashed", target: .mood, amount: -1),
        QuickLogItem(id: "mood.2", title: "🙁", symbol: "face.dashed", target: .mood, amount: -0.5),
        QuickLogItem(id: "mood.3", title: "😐", symbol: "face.smiling", target: .mood, amount: 0),
        QuickLogItem(id: "mood.4", title: "🙂", symbol: "face.smiling", target: .mood, amount: 0.5),
        QuickLogItem(id: "mood.5", title: "😄", symbol: "face.smiling", target: .mood, amount: 1),
    ]

    public static var all: [QuickLogItem] { caffeine + alcohol + food + moods }

    public static func item(_ id: String) -> QuickLogItem? {
        all.first { $0.id == id }
    }

    /// What the bar says after a tap: "Coffee logged", "Two drinks logged", "Mood saved".
    public static func doneText(_ item: QuickLogItem) -> String {
        switch item.target {
        case .mood: return "Mood saved"
        default: return "\(item.title) logged"
        }
    }

    /// The same, undone.
    public static func undoneText(_ item: QuickLogItem) -> String {
        switch item.target {
        case .mood: return "Mood removed"
        default: return "\(item.title) removed"
        }
    }

    /// The box's `kind` for an undo of a Health entry (`POST /log/undo`), nil for a meal.
    public static func undoKind(_ target: QuickLogItem.Target) -> String? {
        switch target {
        case .caffeine: return "caffeine"
        case .alcohol: return "alcohol"
        case .mood: return "mood"
        case .meal: return nil
        }
    }

    /// A time without a fraction of a second: the Health sample, what the box stores and the
    /// undo all name the same instant.
    public static func wholeSecond(_ date: Date) -> Date {
        Date(timeIntervalSinceReferenceDate: date.timeIntervalSinceReferenceDate.rounded(.down))
    }

    /// The timestamp as HealthSync sends it (`2026-12-16T13:05:09Z`).
    public static func stamp(_ date: Date) -> String {
        let f = ISO8601DateFormatter()
        f.formatOptions = [.withInternetDateTime]
        return f.string(from: date)
    }
}

/// One tap, remembered on this device (for Undo and for "already logged today").
public struct QuickLogEntry: Codable, Equatable, Sendable, Identifiable {
    public var id: String
    public var item: String
    public var target: QuickLogItem.Target
    public var amount: Double
    public var at: Date
    /// The Health sample's UUID (caffeine / alcohol / mood), to delete it on Undo.
    public var healthID: String?
    public var undone: Bool?

    public init(id: String = UUID().uuidString, item: String, target: QuickLogItem.Target,
                amount: Double, at: Date, healthID: String? = nil, undone: Bool? = nil) {
        self.id = id
        self.item = item
        self.target = target
        self.amount = amount
        self.at = at
        self.healthID = healthID
        self.undone = undone
    }
}

public enum QuickLogJournal {
    /// Entries older than this are forgotten.
    public static let keepDays = 3

    public static func live(_ entries: [QuickLogEntry]) -> [QuickLogEntry] {
        entries.filter { $0.undone != true }
    }

    /// Today's entries that were not undone.
    public static func today(_ entries: [QuickLogEntry], now: Date,
                             calendar: Calendar = .current) -> [QuickLogEntry] {
        live(entries).filter { calendar.isDate($0.at, inSameDayAs: now) }
    }

    public static func total(_ entries: [QuickLogEntry], target: QuickLogItem.Target, now: Date,
                             calendar: Calendar = .current) -> Double {
        var sum = 0.0
        for e in today(entries, now: now, calendar: calendar) where e.target == target {
            sum += e.amount
        }
        return sum
    }

    /// Drop what is older than `keepDays`.
    public static func pruned(_ entries: [QuickLogEntry], now: Date) -> [QuickLogEntry] {
        let cut = now.addingTimeInterval(-Double(keepDays) * 86_400)
        return entries.filter { $0.at >= cut }
    }

    /// Undo is offered for `QuickLog.undoSeconds` after the tap.
    public static func canUndo(_ entry: QuickLogEntry, now: Date) -> Bool {
        if entry.undone == true { return false }
        let age = now.timeIntervalSince(entry.at)
        return age >= -1 && age <= QuickLog.undoSeconds
    }

    /// The evening check-in's "drinks today: 2" when one is already logged: add the difference,
    /// never a negative amount and never a second copy.
    public static func drinksToAdd(answer: Int, alreadyLogged: Double) -> Double {
        let missing = Double(max(0, answer)) - max(0, alreadyLogged)
        return missing > 0.01 ? missing : 0
    }
}

/// GET / POST /checkin/evening.
public struct EveningAnswers: Codable, Equatable, Sendable {
    public var drinks: Int?
    public var lastMealDone: Bool?
    public var stress: String?
}

public struct EveningCheckin: Codable, Equatable, Sendable {
    public var date: String?
    public var answers: EveningAnswers?
    public var missing: [String]?
    public var done: Bool?
}

private struct ReviewReply: Codable {
    struct Filed: Codable { var temperature: String? }
    var review: Filed?
}

private struct UndoReply: Codable {
    var removed: Int?
}

public extension APIClient {
    /// Undo the meal or snack just logged (`DELETE /meal/last`). Returns how many were removed.
    @discardableResult
    func undoLastMeal() async throws -> Int {
        let data = try await request("DELETE", "/meal/last")
        return (try? decode(UndoReply.self, data))?.removed ?? 0
    }

    /// Undo a caffeine / drink / mood entry the box already received (`POST /log/undo`); the
    /// app deletes its own Health sample.
    @discardableResult
    func undoHealthLog(kind: String, start: Date) async throws -> Int {
        let body: [String: Any] = ["kind": kind, "start": QuickLog.stamp(start)]
        let data = try await request("POST", "/log/undo", json: body)
        return (try? decode(UndoReply.self, data))?.removed ?? 0
    }

    /// Last night felt too cold / right / too warm (`POST /checkin/comfort`), merged into the
    /// night's review.
    func comfort(temperature: String) async throws {
        let body: [String: Any] = ["temperature": temperature]
        try await request("POST", "/checkin/comfort", json: body)
    }

    /// Has "How was the bed?" been answered for last night, on any device? Read from the
    /// night's review (`GET /tonight/wake-review`).
    func comfortAnswered() async throws -> Bool {
        let data = try await request("GET", "/tonight/wake-review")
        return try decode(ReviewReply.self, data).review?.temperature != nil
    }

    /// The evening check-in, any part of it (`POST /checkin/evening`).
    @discardableResult
    func eveningCheckin(drinks: Int? = nil, lastMealDone: Bool? = nil,
                        stress: String? = nil) async throws -> EveningCheckin {
        var body: [String: Any] = [:]
        if let d = drinks { body["drinks"] = max(0, min(20, d)) }
        if let m = lastMealDone { body["last_meal_done"] = m }
        if let s = stress { body["stress"] = s }
        return try decode(EveningCheckin.self, try await request("POST", "/checkin/evening", json: body))
    }

    func eveningCheckinStatus() async throws -> EveningCheckin {
        try decode(EveningCheckin.self, try await request("GET", "/checkin/evening"))
    }
}
