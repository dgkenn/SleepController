import Foundation

// Plain language first: the one sentence a card leads with, before its numbers. The same words
// everywhere: Colder / Hotter for the bed's temperature, "bed" for the Pod, "your usual" for a
// personal baseline. Pure, tested: Tests/PlainWordsTests.swift.
public enum PlainWords {
    /// The bed's temperature buttons, everywhere.
    public static let colder = "Colder"
    public static let hotter = "Hotter"

    /// Today's steps against where you usually are by now (MovementPlanner.pace).
    public static func movement(pace: String) -> String {
        switch pace {
        case "done": return "Today's steps are done."
        case "ahead": return "You're ahead of your usual pace."
        case "on pace": return "You're on pace for today's steps."
        case "behind": return "You're behind your usual pace: a 10-minute walk catches up."
        default: return "The day has just started."
        }
    }

    /// "4,210 of 8,800 steps".
    public static func steps(soFar: Double, target: Double) -> String {
        let f = NumberFormatter()
        f.numberStyle = .decimal
        f.maximumFractionDigits = 0
        let a = f.string(from: NSNumber(value: soFar.rounded())) ?? "\(Int(soFar))"
        let b = f.string(from: NSNumber(value: target.rounded())) ?? "\(Int(target))"
        return "\(a) of \(b) steps"
    }

    /// Caffeine, sentence first.
    public static func caffeine(totalMg: Double?, budgetSpent: Bool?, lastCoffeeBy: String?,
                                overAtBedtime: Bool?) -> String {
        if budgetSpent == true || overAtBedtime == true {
            return "Enough caffeine for today: more now will still be with you at bedtime."
        }
        if let cut = lastCoffeeBy {
            return "Coffee is fine until \(cut)."
        }
        if (totalMg ?? 0) <= 0 { return "No caffeine logged today." }
        return "Caffeine logged today."
    }

    /// The numbers that follow: "190 mg today · 120 mg still in you".
    public static func caffeineNumbers(totalMg: Double?, nowMg: Double?) -> String? {
        guard let total = totalMg, total > 0 else { return nil }
        var s = "\(Int(total.rounded())) mg today"
        if let now = nowMg { s += " · \(Int(now.rounded())) mg still in you" }
        return s
    }

    /// The body clock without the jargon (DLMO, CBTmin).
    public static func bodyClock(sleepyFrom: String?, naturalWake: String?) -> String? {
        if let a = sleepyFrom, let b = naturalWake {
            return "Your body gets sleepy from about \(a) and wakes by itself around \(b)."
        }
        if let a = sleepyFrom { return "Your body gets sleepy from about \(a)." }
        if let b = naturalWake { return "Left alone, you'd wake around \(b)." }
        return nil
    }

    /// When an eating-window card has a time to finish by.
    public static func lastMeal(finishBy: String?, late: Bool?) -> String? {
        guard let t = finishBy else { return nil }
        if late == true { return "You ate late today: aim to finish by \(t) tomorrow." }
        return "Finish eating by \(t) for an easier night."
    }
}
