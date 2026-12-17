import Foundation

/// The line under each Data section: "Updated 07:42 · Watch + bed".
public enum DataFreshness {
    private static let months: [String] = ["Jan", "Feb", "Mar", "Apr", "May", "Jun",
                                           "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]

    /// `updated`: the box's local naive minute ("2026-12-17T07:42", seconds and a space instead
    /// of the T also read). Same day: "Updated 07:42"; the day before: "Updated yesterday
    /// 22:10"; older: "Updated 14 Dec 22:10". `from` ("Watch + bed") follows after " · ".
    /// nil when `updated` is missing or not a time.
    public static func line(updated: String?, from: String?, now: Date,
                            calendar: Calendar = Calendar.current) -> String? {
        guard let p = parse(updated, calendar: calendar) else { return nil }
        let hm: String = two(p.hour) + ":" + two(p.minute)
        let nowDay: Date = calendar.startOfDay(for: now)
        let thatDay: Date = calendar.startOfDay(for: p.date)
        let gap: Int = calendar.dateComponents([.day], from: thatDay, to: nowDay).day ?? 99
        var text: String
        if gap == 0 {
            text = "Updated " + hm
        } else if gap == 1 {
            text = "Updated yesterday " + hm
        } else {
            text = "Updated \(p.day) " + months[p.month - 1] + " " + hm
        }
        let src: String = (from ?? "").trimmingCharacters(in: .whitespaces)
        if !src.isEmpty { text += " · " + src }
        return text
    }

    /// "2026-12-16" (or a longer timestamp) -> "16 Dec"; nil when it is not a date.
    public static func shortDate(_ s: String?) -> String? {
        guard let raw = s?.trimmingCharacters(in: .whitespaces), raw.count >= 10 else { return nil }
        let chars: [Character] = Array(raw)
        guard chars[4] == "-", chars[7] == "-" else { return nil }
        guard let mo = Int(String(chars[5..<7])), let d = Int(String(chars[8..<10])),
              (1...12).contains(mo), (1...31).contains(d) else { return nil }
        return "\(d) " + months[mo - 1]
    }

    private struct Parsed {
        var date: Date
        var month: Int
        var day: Int
        var hour: Int
        var minute: Int
    }

    private static func two(_ n: Int) -> String { n < 10 ? "0\(n)" : "\(n)" }

    private static func parse(_ s: String?, calendar: Calendar) -> Parsed? {
        guard let raw = s?.trimmingCharacters(in: .whitespaces), raw.count >= 16 else { return nil }
        let chars: [Character] = Array(raw)
        // yyyy-MM-dd[T ]HH:mm
        guard chars[4] == "-", chars[7] == "-", chars[10] == "T" || chars[10] == " ",
              chars[13] == ":" else { return nil }
        func num(_ a: Int, _ b: Int) -> Int? {
            let part: String = String(chars[a..<b])
            guard part.allSatisfy({ (c: Character) -> Bool in c.isASCII && c.isNumber }) else { return nil }
            return Int(part)
        }
        guard let y = num(0, 4), let mo = num(5, 7), let d = num(8, 10),
              let h = num(11, 13), let mi = num(14, 16) else { return nil }
        guard (1...12).contains(mo), (1...31).contains(d), (0...23).contains(h),
              (0...59).contains(mi) else { return nil }
        var comps = DateComponents()
        comps.year = y; comps.month = mo; comps.day = d; comps.hour = h; comps.minute = mi
        guard let date = calendar.date(from: comps) else { return nil }
        // reject 31 Feb and the like (the calendar rolls them over)
        let back = calendar.dateComponents([.month, .day], from: date)
        guard back.month == mo, back.day == d else { return nil }
        return Parsed(date: date, month: mo, day: d, hour: h, minute: mi)
    }
}
