import HealthKit
import Observation
import SwiftUI
import WatchKit

/// One-tap logging on the wrist: one compact row (Coffee · Drink · Meal, the other sizes behind
/// "More"), "Logged · Undo" for a few seconds, and the check-ins as one-screen cards (the same
/// questions the phone's notifications ask, Shared/CheckinPlan.swift).
@MainActor
@Observable
final class WatchQuickLogger {
    static let shared = WatchQuickLogger()

    var note: String?
    var failed = false
    var undoable: QuickLogEntry?
    var busy = false
    private var token = 0
    private let journalKey = "quicklog.journal"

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

    @discardableResult
    func perform(_ item: QuickLogItem, offerUndo: Bool = true) async -> Bool {
        if busy { return false }
        busy = true
        defer { busy = false }
        let at = QuickLog.wholeSecond(Date())
        var healthID: String?
        var ok = true
        switch item.target {
        case .meal:
            do {
                try await APIClient.shared.meal(kind: item.id == QuickLog.snack.id ? "snack" : "meal")
            } catch {
                ok = false
            }
        case .caffeine, .alcohol, .mood:
            let id = await WatchLog.log(item, at: at)
            healthID = id?.uuidString
            ok = id != nil
        }
        token += 1
        guard ok else {
            undoable = nil
            failed = true
            note = item.target == .meal ? "Couldn't reach the bed" : "Couldn't save to Health"
            return false
        }
        WKInterfaceDevice.current().play(.click)
        let entry = QuickLogEntry(item: item.id, target: item.target, amount: item.amount, at: at,
                                  healthID: healthID)
        var list = journal
        list.append(entry)
        store(list)
        failed = false
        note = QuickLog.doneText(item)
        if offerUndo {
            let mine = token
            undoable = entry
            Task { [weak self] in
                try? await Task.sleep(nanoseconds: UInt64(QuickLog.undoSeconds * 1_000_000_000))
                guard let self else { return }
                if self.token == mine { self.undoable = nil }
            }
        }
        return true
    }

    func undo() async {
        guard let entry = undoable, let item = QuickLog.item(entry.item) else { return }
        token += 1
        undoable = nil
        var ok = true
        switch entry.target {
        case .meal:
            do {
                try await APIClient.shared.undoLastMeal()
            } catch {
                ok = false
            }
        case .caffeine, .alcohol, .mood:
            if let raw = entry.healthID, let uuid = UUID(uuidString: raw) {
                ok = await WatchLog.remove(uuid: uuid, target: entry.target)
            }
            // the phone may already have passed it on to the bed's computer
            if let kind = QuickLog.undoKind(entry.target) {
                _ = try? await APIClient.shared.undoHealthLog(kind: kind, start: entry.at)
            }
        }
        if ok {
            var list = journal
            if let i = list.firstIndex(where: { $0.id == entry.id }) {
                list[i].undone = true
                store(list)
            }
        }
        failed = !ok
        note = ok ? QuickLog.undoneText(item) : "Couldn't undo"
    }

    /// The evening card's "drinks today": add to Health what isn't logged yet.
    func addDrinks(answer: Int, boxToday: Double?) async {
        let mine = QuickLogJournal.total(journal, target: .alcohol, now: Date())
        let missing = QuickLogJournal.drinksToAdd(answer: answer, alreadyLogged: max(mine, boxToday ?? 0))
        guard missing > 0 else { return }
        let item = QuickLogItem(id: QuickLog.drink.id, title: QuickLog.drink.title,
                                symbol: QuickLog.drink.symbol, target: .alcohol, amount: missing)
        _ = await perform(item, offerUndo: false)
    }
}

/// Coffee · Drink · Meal in one row; "More" has the other sizes.
struct WatchQuickLogRow: View {
    @Environment(WatchModel.self) private var model
    @State private var logger = WatchQuickLogger.shared

    var body: some View {
        VStack(spacing: 4) {
            HStack(spacing: 4) {
                button(QuickLog.coffee, "watch.caffeine.coffee")
                button(QuickLog.drink, "watch.drink")
                button(QuickLog.meal, "watch.meal")
            }
            HStack(spacing: 6) {
                if let n = logger.note {
                    Text(n).font(.caption2)
                        .foregroundStyle(logger.failed ? Color.orange : Color.primary)
                        .lineLimit(2).minimumScaleFactor(0.8)
                }
                if logger.undoable != nil {
                    Button("Undo") { Task { await logger.undo(); model.invalidateToday() } }
                        .font(.caption2.bold())
                        .buttonStyle(.plain)
                        .foregroundStyle(.orange)
                        .accessibilityIdentifier("watch.log.undo")
                }
            }
            .frame(minHeight: 16)
            NavigationLink("Other sizes") { WatchQuickLogMore() }
                .font(.caption2)
                .buttonStyle(.plain)
                .foregroundStyle(.secondary)
                .accessibilityIdentifier("watch.log.more")
        }
        .disabled(logger.busy)
    }

    private func button(_ item: QuickLogItem, _ id: String) -> some View {
        Button {
            Task {
                await logger.perform(item)
                model.invalidateToday()
            }
        } label: {
            VStack(spacing: 1) {
                Image(systemName: item.symbol).font(.footnote)
                Text(item.title).font(.system(size: 10)).lineLimit(1).minimumScaleFactor(0.7)
            }
            .frame(maxWidth: .infinity)
        }
        .buttonStyle(.bordered)
        .accessibilityIdentifier(id)
        .accessibilityLabel(item.title)
    }
}

/// The other sizes: espresso, tea, cola, an energy drink, two drinks, a snack.
struct WatchQuickLogMore: View {
    @Environment(WatchModel.self) private var model
    @Environment(\.dismiss) private var dismiss
    @State private var logger = WatchQuickLogger.shared

    private let items: [QuickLogItem] = [QuickLog.espresso, QuickLog.tea, QuickLog.cola,
                                         QuickLog.energy, QuickLog.twoDrinks, QuickLog.snack]

    var body: some View {
        List {
            ForEach(items) { item in
                Button {
                    Task {
                        let ok = await logger.perform(item)
                        model.invalidateToday()
                        if ok { dismiss() }
                    }
                } label: {
                    Label(QuickLogButtonTitle.text(item), systemImage: item.symbol)
                }
                .accessibilityIdentifier("watch.log." + item.id)
            }
            if let n = logger.note, logger.failed {
                Text(n).font(.caption2).foregroundStyle(.orange)
            }
        }
        .navigationTitle("Log")
        .disabled(logger.busy)
    }
}

enum QuickLogButtonTitle {
    static func text(_ item: QuickLogItem) -> String {
        item.target == .caffeine ? "\(item.title) · \(Int(item.amount)) mg" : item.title
    }
}

/// Morning, first: how the bed felt, one tap (`POST /checkin/comfort`); "How rested?" follows.
/// `comfort.lastDate` = today once it is settled: answered (here or anywhere) or skipped.
struct WatchComfortCheck: View {
    @Environment(WatchModel.self) private var model
    @AppStorage("comfort.lastDate") private var comfortDate = ""
    @State private var sending = false
    @State private var failed = false

    private var today: String { NudgeLedger.dayKey(Date()) }

    private var due: Bool {
        let h = Calendar.current.component(.hour, from: Date())
        return model.configured && comfortDate != today && (5..<14).contains(h)
            && !(model.status?.isSessionRunning ?? false)
    }

    var body: some View {
        if due {
            VStack(spacing: 4) {
                Text(CheckinQuestion.temperature.title).font(.footnote)
                HStack(spacing: 3) {
                    ForEach(CheckinQuestion.temperature.answers) { choice in
                        Button(Self.short(choice)) { send(choice.action) }
                            .font(.caption2.bold())
                            .buttonStyle(.bordered)
                            .accessibilityIdentifier("watch.comfort." + Self.word(choice.action))
                    }
                }
                Button("Skip") { comfortDate = today }
                    .font(.caption2).buttonStyle(.plain).foregroundStyle(.secondary)
                    .accessibilityIdentifier("watch.comfort.skip")
                if failed {
                    Text("Couldn't reach the bed; try again.").font(.caption2).foregroundStyle(.orange)
                }
            }
            .disabled(sending)
            .task {
                // answered on the phone already: straight on to "How rested?"
                if (try? await APIClient.shared.comfortAnswered()) == true { comfortDate = today }
            }
        }
    }

    private static func word(_ action: CheckinAction) -> String {
        if case .temperature(let w) = action { return w }
        return "right"
    }

    private static func short(_ choice: CheckinChoice) -> String {
        switch word(choice.action) {
        case "cold": return "Cold"
        case "warm": return "Warm"
        default: return "Right"
        }
    }

    private func send(_ action: CheckinAction) {
        guard let t = CheckinAction.boxTemperature(Self.word(action)) else { return }
        sending = true
        Task {
            defer { sending = false }
            do {
                try await APIClient.shared.comfort(temperature: t)
                WKInterfaceDevice.current().play(.success)
                comfortDate = today
                failed = false
            } catch {
                failed = true
            }
        }
    }
}

/// Evening: drinks, last meal, stress on one screen, a tap each (`POST /checkin/evening`).
struct WatchEveningCheckin: View {
    @Environment(WatchModel.self) private var model
    @State private var answers = EveningAnswers()
    @State private var loaded = false
    @State private var failed = false
    @State private var sending = false

    private var done: Bool {
        answers.drinks != nil && answers.lastMealDone != nil && answers.stress != nil
    }

    var body: some View {
        VStack(spacing: 4) {
            if !model.configured || !loaded {
                EmptyView()
            } else if done {
                Label("Evening check-in saved", systemImage: "checkmark.circle.fill")
                    .font(.caption2).foregroundStyle(.green)
            } else {
                Text("Evening check-in").font(.footnote)
                row("Drinks", CheckinQuestion.drinks)
                row("Eaten", CheckinQuestion.meal)
                row("Stress", CheckinQuestion.stress)
                if failed {
                    Text("Couldn't reach the bed; try again.").font(.caption2).foregroundStyle(.orange)
                }
            }
        }
        .disabled(sending)
        .task {
            if let st = try? await APIClient.shared.eveningCheckinStatus() {
                answers = st.answers ?? EveningAnswers()
            }
            loaded = true
        }
    }

    private func row(_ title: String, _ question: CheckinQuestion) -> some View {
        VStack(spacing: 2) {
            Text(title).font(.system(size: 10)).foregroundStyle(.secondary)
            HStack(spacing: 3) {
                ForEach(question.answers) { choice in
                    Button(Self.short(choice)) { send(choice.action) }
                        .font(.caption2.bold())
                        .buttonStyle(.bordered)
                        .tint(isChosen(choice.action) ? Color.indigo : Color.gray)
                        .accessibilityIdentifier("watch.evening." + Self.suffix(choice.action))
                }
            }
        }
    }

    private static func suffix(_ action: CheckinAction) -> String {
        String(action.identifier.dropFirst(CheckinAction.prefix.count))
    }

    private static func short(_ choice: CheckinChoice) -> String {
        switch choice.action {
        case .drinks(let n): return n == 2 ? "2+" : String(n)
        case .mealDone(let yes): return yes ? "Done" : "Not yet"
        case .stress(let w): return w == "med" ? "Med" : (w == "low" ? "Low" : "High")
        default: return choice.title
        }
    }

    private func isChosen(_ action: CheckinAction) -> Bool {
        switch action {
        case .drinks(let n): return answers.drinks.map { min($0, 2) } == n
        case .mealDone(let yes): return answers.lastMealDone == yes
        case .stress(let w): return answers.stress == w
        default: return false
        }
    }

    private func send(_ action: CheckinAction) {
        sending = true
        Task {
            defer { sending = false }
            do {
                var reply: EveningCheckin?
                switch action {
                case .drinks(let n):
                    reply = try await APIClient.shared.eveningCheckin(drinks: n)
                    await WatchQuickLogger.shared.addDrinks(answer: n, boxToday: model.today?.drinks)
                    model.invalidateToday()
                case .mealDone(let yes):
                    reply = try await APIClient.shared.eveningCheckin(lastMealDone: yes)
                case .stress(let w):
                    reply = try await APIClient.shared.eveningCheckin(stress: w)
                default:
                    break
                }
                if let a = reply?.answers { answers = a }
                WKInterfaceDevice.current().play(.click)
                failed = false
            } catch {
                failed = true
            }
        }
    }
}
