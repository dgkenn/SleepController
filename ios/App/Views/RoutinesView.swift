import SwiftUI

// Habits that count by themselves (docs/HUB.md part 1): "coffee 95 mg at 08:00 on weekdays".
// A real log of the same kind within 3 h of the time wins. Saved as a whole list (PUT /routines).

struct RoutinesView: View {
    @State private var routines: [Routine] = []
    @State private var loaded = false
    @State private var error: String?
    @State private var saving = false
    @State private var saved = false
    @State private var editing: Routine?

    var body: some View {
        let _ = PerfProbe.render("RoutinesView")
        Form {
            if let e = error { Section { ErrorBanner(text: e) } }
            Section {
                if routines.isEmpty {
                    Text(loaded ? "No routines yet. Add the coffee you have every morning and it counts without logging."
                                : "Loading…")
                        .font(.footnote).foregroundStyle(.secondary)
                }
                ForEach(routines) { (r: Routine) in
                    Button { editing = r } label: { RoutineRow(routine: r) }
                        .buttonStyle(.plain)
                }
                .onDelete { (at: IndexSet) in routines.remove(atOffsets: at); saved = false }
                Button("Add a routine") { editing = RoutinesView.blank() }
                    .accessibilityIdentifier("routines.add")
            } footer: {
                Text("If you log the same thing yourself near its time, your log counts and the routine steps aside.")
            }
            Section {
                Button(saving ? "Saving…" : (saved ? "Saved ✓" : "Save")) { save() }
                    .disabled(saving || !loaded)
                    .accessibilityIdentifier("routines.save")
            }
        }
        .nightBackground()
        .navigationTitle("Routines")
        .countsOpen("routines")
        .navigationBarTitleDisplayMode(.inline)
        .sheet(item: $editing) { (r: Routine) in
            RoutineEditor(routine: r) { (done: Routine) in apply(done) }
        }
        .task { await load() }
    }

    static func blank() -> Routine {
        Routine(id: "r" + String(Int(Date().timeIntervalSince1970)), kind: "caffeine",
                label: "Coffee", amount: 95, time: "08:00", days: [0, 1, 2, 3, 4], on: true)
    }

    private func apply(_ r: Routine) {
        if let i = routines.firstIndex(where: { $0.id == r.id }) {
            routines[i] = r
        } else {
            routines.append(r)
        }
        saved = false
    }

    private func load() async {
        do {
            let reply: RoutinesReply = try await APIClient.shared.routines()
            routines = reply.routines ?? []
            loaded = true
            error = nil
        } catch {
            self.error = error.localizedDescription
        }
    }

    private func save() {
        saving = true
        let list: [Routine] = routines
        Task {
            do {
                let reply: RoutinesReply = try await APIClient.shared.putRoutines(list)
                routines = reply.routines ?? list
                saved = true
                error = nil
            } catch {
                self.error = error.localizedDescription
            }
            saving = false
        }
    }
}

private struct RoutineRow: View {
    let routine: Routine
    var body: some View {
        let unit: String = routine.kind == "alcohol" ? "drinks" : "mg"
        let amount: String = String(format: "%g", routine.amount)
        VStack(alignment: .leading, spacing: 2) {
            Text(routine.label).font(.subheadline.weight(.semibold))
            Text("\(amount) \(unit) at \(routine.time) · \(RoutineDays.words(routine.days))"
                 + (routine.on ? "" : " · off"))
                .font(.footnote).foregroundStyle(.secondary)
        }
        .frame(maxWidth: .infinity, minHeight: 44, alignment: .leading)
        .contentShape(Rectangle())
    }
}

enum RoutineDays {
    static let names: [String] = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]

    static func words(_ days: [Int]) -> String {
        let d: [Int] = Array(Set(days)).sorted()
        if d.count == 7 { return "every day" }
        if d == [0, 1, 2, 3, 4] { return "weekdays" }
        if d == [5, 6] { return "weekends" }
        if d.isEmpty { return "no days" }
        return d.compactMap { (i: Int) -> String? in (0..<7).contains(i) ? names[i] : nil }
            .joined(separator: " ")
    }
}

private struct RoutineEditor: View {
    @Environment(\.dismiss) private var dismiss
    @State var routine: Routine
    @State private var when: Date
    let done: (Routine) -> Void

    init(routine: Routine, done: @escaping (Routine) -> Void) {
        _routine = State(initialValue: routine)
        _when = State(initialValue: RoutineEditor.date(routine.time))
        self.done = done
    }

    var body: some View {
        NavigationStack {
            Form {
                Picker("Kind", selection: $routine.kind) {
                    Text("Caffeine").tag("caffeine")
                    Text("Alcohol").tag("alcohol")
                }
                .pickerStyle(.segmented)
                TextField("Label", text: $routine.label)
                Stepper(value: $routine.amount, in: 0...1000, step: routine.kind == "alcohol" ? 1 : 5) {
                    LabeledContent(routine.kind == "alcohol" ? "Drinks" : "Caffeine (mg)",
                                   value: String(format: "%g", routine.amount))
                }
                DatePicker("Time", selection: $when, displayedComponents: .hourAndMinute)
                Section("Days") {
                    ForEach(0..<7, id: \.self) { (i: Int) in
                        Toggle(RoutineDays.names[i], isOn: dayBinding(i))
                    }
                }
                Toggle("On", isOn: $routine.on)
            }
            .navigationTitle("Routine")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .cancellationAction) { Button("Cancel") { dismiss() } }
                ToolbarItem(placement: .confirmationAction) {
                    Button("Done") {
                        var r: Routine = routine
                        r.time = RoutineEditor.hhmm(when)
                        r.label = r.label.trimmingCharacters(in: .whitespaces)
                        if r.label.isEmpty { r.label = r.kind == "alcohol" ? "Drink" : "Coffee" }
                        done(r)
                        dismiss()
                    }
                }
            }
        }
    }

    private func dayBinding(_ i: Int) -> Binding<Bool> {
        Binding<Bool>(get: { routine.days.contains(i) }, set: { (on: Bool) in
            var d: [Int] = routine.days.filter { $0 != i }
            if on { d.append(i) }
            routine.days = d.sorted()
        })
    }

    static func date(_ hhmm: String) -> Date {
        let parts: [String] = hhmm.split(separator: ":").map { String($0) }
        let h: Int = parts.count > 0 ? (Int(parts[0]) ?? 8) : 8
        let m: Int = parts.count > 1 ? (Int(parts[1]) ?? 0) : 0
        return Calendar.current.date(bySettingHour: h, minute: m, second: 0, of: Date()) ?? Date()
    }

    static func hhmm(_ d: Date) -> String {
        let c: DateComponents = Calendar.current.dateComponents([.hour, .minute], from: d)
        return String(format: "%02d:%02d", c.hour ?? 0, c.minute ?? 0)
    }
}
