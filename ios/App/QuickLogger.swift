import Foundation
import Observation

/// One-tap logging for the phone: Today's bar (Views/QuickLogBar.swift), and the "Yes" button of
/// a coffee notification. A tap logs at once (caffeine / drinks / mood to Apple Health and on to
/// the box with the normal Health sync; a meal straight to the box), then offers Undo for a few
/// seconds. Undo deletes the Health sample this app wrote and the box's copy of it, or the meal.
@MainActor
@Observable
final class QuickLogger {
    static let shared = QuickLogger()

    /// What the bar says under its buttons ("Coffee logged").
    var note: String?
    /// The last tap failed (the note says why).
    var failed = false
    /// The entry Undo would take back; nil once the few seconds have passed.
    var undoable: QuickLogEntry?
    var busy = false

    private var token = 0
    private let journalKey = "quicklog.journal"

    // MARK: journal (today's taps on this phone)

    var journal: [QuickLogEntry] {
        guard let d = Store.shared.defaults.data(forKey: journalKey),
              let list = try? JSONDecoder().decode([QuickLogEntry].self, from: d) else { return [] }
        return list
    }

    private func store(_ list: [QuickLogEntry]) {
        let kept = QuickLogJournal.pruned(list, now: Date())
        if let d = try? JSONEncoder().encode(kept) {
            Store.shared.defaults.set(d, forKey: journalKey)
        }
    }

    /// Drinks logged from this phone today (the evening check-in adds only what is missing).
    func drinksToday(now: Date = Date()) -> Double {
        QuickLogJournal.total(journal, target: .alcohol, now: now)
    }

    // MARK: log

    /// The bar's tap.
    func log(_ item: QuickLogItem) {
        Task { await self.perform(item) }
    }

    /// Log one item. `ask` false: never show a permission sheet (a notification button).
    @discardableResult
    func perform(_ item: QuickLogItem, ask: Bool = true, offerUndo: Bool = true) async -> Bool {
        if busy { return false }
        busy = true
        defer { busy = false }
        let at = QuickLog.wholeSecond(Date())
        do {
            var healthID: String?
            switch item.target {
            case .meal:
                try await APIClient.shared.meal(kind: item.id == QuickLog.snack.id ? "snack" : "meal")
                if item.id == QuickLog.meal.id {
                    MovementCoach.shared.mealLogged(at: at)     // the walk prompt, ~12 min later
                }
            case .caffeine, .alcohol, .mood:
                let id = try await HealthLog.log(item, at: at, ask: ask)
                healthID = id?.uuidString
            }
            let entry = QuickLogEntry(item: item.id, target: item.target, amount: item.amount,
                                      at: at, healthID: healthID)
            var list = journal
            list.append(entry)
            store(list)
            if offerUndo { show(entry, item) }
            return true
        } catch {
            token += 1
            undoable = nil
            failed = true
            note = Self.why(error, item)
            return false
        }
    }

    private static func why(_ error: Error, _ item: QuickLogItem) -> String {
        if item.target == .meal { return "Not logged: " + error.localizedDescription }
        if error is HealthLogError { return error.localizedDescription }
        return "Not logged: Health didn't accept it. Allow SleepCtl to write it in the Health app."
    }

    private func show(_ entry: QuickLogEntry, _ item: QuickLogItem) {
        token += 1
        let mine = token
        undoable = entry
        failed = false
        note = QuickLog.doneText(item)
        Task { [weak self] in
            try? await Task.sleep(nanoseconds: UInt64(QuickLog.undoSeconds * 1_000_000_000))
            guard let self else { return }
            if self.token == mine { self.undoable = nil }
        }
    }

    // MARK: undo

    func undo() async {
        guard let entry = undoable, let item = QuickLog.item(entry.item) else { return }
        token += 1
        undoable = nil
        do {
            switch entry.target {
            case .meal:
                try await APIClient.shared.undoLastMeal()
                MovementCoach.shared.mealUndone()
            case .caffeine, .alcohol, .mood:
                if let raw = entry.healthID, let uuid = UUID(uuidString: raw) {
                    try await HealthLog.remove(uuid: uuid, target: entry.target)
                }
                if let kind = QuickLog.undoKind(entry.target) {
                    try await APIClient.shared.undoHealthLog(kind: kind, start: entry.at)
                    // once more a little later: a Health sync that was already under way when
                    // Undo was tapped may still deliver the sample after the first removal
                    let start = entry.at
                    Task {
                        try? await Task.sleep(nanoseconds: 5_000_000_000)
                        _ = try? await APIClient.shared.undoHealthLog(kind: kind, start: start)
                    }
                }
            }
            var list = journal
            if let i = list.firstIndex(where: { $0.id == entry.id }) {
                list[i].undone = true
                store(list)
            }
            failed = false
            note = QuickLog.undoneText(item)
        } catch {
            failed = true
            note = "Couldn't undo: " + error.localizedDescription
        }
    }

    // MARK: the evening check-in's drinks

    /// "Drinks today: 2" from the evening check-in: add to Health what this phone hasn't logged
    /// yet (`boxToday`: what the box already has from Health today, if known).
    func addDrinks(answer: Int, boxToday: Double?) async {
        let have = max(drinksToday(), boxToday ?? 0)
        let missing = QuickLogJournal.drinksToAdd(answer: answer, alreadyLogged: have)
        guard missing > 0 else { return }
        let item = QuickLogItem(id: QuickLog.drink.id, title: QuickLog.drink.title,
                                symbol: QuickLog.drink.symbol, target: .alcohol, amount: missing)
        _ = await perform(item, ask: false, offerUndo: false)
    }
}
