import Foundation

// GET /evening-check: "Tonight's check" (watch, heart rate, bed, alarm, phone link). Every
// field optional: an older box answers {} or has no such endpoint (the card is then hidden).

public struct EveningCheckItem: Decodable, Equatable, Sendable {
    public var key: String?
    public var title: String?
    /// ok | warn | fail | unknown
    public var state: String?
    public var detail: String?
    public var fix: String?

    public init(key: String? = nil, title: String? = nil, state: String? = nil,
                detail: String? = nil, fix: String? = nil) {
        self.key = key; self.title = title; self.state = state
        self.detail = detail; self.fix = fix
    }

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: DCAnyKey.self)
        key = c.dcText("key")
        title = c.dcText("title")
        state = c.dcText("state")
        detail = c.dcText("detail")
        fix = c.dcText("fix")
    }

    public var displayTitle: String {
        title ?? key.map { (k: String) -> String in DCKey.human(k) } ?? "Check"
    }
}

public struct EveningCheck: Decodable, Equatable, Sendable {
    public var checkedAt: String?
    public var ok: Bool?
    public var next: String?
    public var items: [EveningCheckItem]?

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: DCAnyKey.self)
        checkedAt = c.dcText("checked_at")
        ok = c.dcBool("ok")
        next = c.dcText("next")
        items = c.dcList(EveningCheckItem.self, "items")
    }

    public var checkedDate: Date? { Hypnogram.date(checkedAt) }

    /// Is there anything to show?
    public var shows: Bool {
        !(items ?? []).isEmpty || checkedAt != nil || next != nil
    }

    /// The Bed tab shows it only when something is wrong and the check is from this evening
    /// (today, 16:00 or later).
    public func showsOnBed(now: Date, calendar: Calendar = .current) -> Bool {
        guard ok == false, let at = checkedDate else { return false }
        guard calendar.isDate(at, inSameDayAs: now) else { return false }
        return calendar.component(.hour, from: at) >= 16
    }
}

public enum EveningCheckText {
    public static let title = "Tonight's check"

    public static func word(_ state: String?) -> String {
        switch state {
        case "ok": return "Good"
        case "warn": return "Look"
        case "fail": return "Problem"
        default: return "Not known"
        }
    }

    public static func symbol(_ state: String?) -> String {
        switch state {
        case "ok": return "checkmark.circle.fill"
        case "warn": return "exclamationmark.triangle.fill"
        case "fail": return "xmark.octagon.fill"
        default: return "questionmark.circle"
        }
    }

    public static func spoken(_ item: EveningCheckItem) -> String {
        var parts: [String] = [item.displayTitle + ": " + word(item.state)]
        if let d = item.detail, !d.isEmpty { parts.append(d) }
        if let f = item.fix, !f.isEmpty { parts.append("Fix: " + f) }
        return parts.joined(separator: ", ")
    }
}

public extension APIClient {
    func eveningCheck() async throws -> EveningCheck {
        try decode(EveningCheck.self, try await request("GET", "/evening-check"))
    }
}
