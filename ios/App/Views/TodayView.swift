import SwiftUI

/// Today: one-tap logs for what affects tonight (caffeine, drinks, mood) and the travel planner.
/// Logs go to Apple Health and on to the box's disruptor analysis.
struct TodayView: View {
    @State private var note: String?
    @State private var error: String?
    @State private var clock: CircadianModelView?

    private let drinks: [(String, String, Double)] = [
        ("Coffee", "cup.and.saucer.fill", 95), ("Espresso", "cup.and.saucer", 63),
        ("Tea", "mug.fill", 47), ("Cola", "takeoutbag.and.cup.and.straw.fill", 34),
        ("Energy drink", "bolt.fill", 80),
    ]
    private let moods: [(String, Double)] = [("😣", -1), ("🙁", -0.5), ("😐", 0), ("🙂", 0.5), ("😄", 1)]

    var body: some View {
        let _ = PerfProbe.render("TodayView")
        NavigationStack {
            Form {
                MovementTargetSection()
                Section {
                    ForEach(drinks, id: \.0) { d in
                        Button { log(done: "\(d.0) logged (\(Int(d.2)) mg)") { try await HealthLog.caffeine(mg: d.2) } } label: {
                            Label("\(d.0) · \(Int(d.2)) mg", systemImage: d.1)
                        }
                    }
                    NavigationLink("Caffeine on board") { CaffeineView() }
                } header: { Text("Caffeine") } footer: {
                    Text("After 2 pm it counts as late caffeine in your sleep analysis.")
                }
                Section { DaylightCard(); MealTimingCard() }
                    .listRowBackground(Color.clear)
                Section("Drinks") {
                    Button { log(done: "1 drink logged") { try await HealthLog.alcohol(drinks: 1) } } label: {
                        Label("One drink", systemImage: "wineglass.fill")
                    }
                    Button { log(done: "2 drinks logged") { try await HealthLog.alcohol(drinks: 2) } } label: {
                        Label("Two drinks", systemImage: "wineglass")
                    }
                }
                Section {
                    Button { log(done: "Meal logged") {
                        try await APIClient.shared.meal(kind: "meal")
                        MovementCoach.shared.mealLogged()       // the walk prompt, ~12 min later
                    } } label: {
                        Label("I just ate", systemImage: "fork.knife")
                    }
                    Button { log(done: "Snack logged") { try await APIClient.shared.meal(kind: "snack") } } label: {
                        Label("Snack", systemImage: "carrot.fill")
                    }
                } header: { Text("Food") } footer: {
                    Text("Tap when you finish eating; a meal after 9 pm counts as a late meal in your sleep analysis.")
                }
                if #available(iOS 18.0, *) {
                    Section {
                        HStack {
                            ForEach(moods, id: \.0) { m in
                                Button(m.0) {
                                    log(done: "Mood saved to Health") { try await HealthLog.mood(valence: m.1) }
                                }
                                .font(.largeTitle).buttonStyle(.borderless)
                                .frame(maxWidth: .infinity)
                            }
                        }
                    } header: { Text("How's your day?") } footer: {
                        Text("Saved to Health as your State of Mind; low-mood days are compared with your nights.")
                    }
                }
                DayCoachSections()
                if let n = note { Section { Text(n).font(.footnote) } }
                if let e = error { Section { ErrorBanner(text: e) } }
                Section("Body clock") {
                    if let c = clock, c.cbtminClock != nil {
                        LabeledContent("Melatonin rises (DLMO)", value: c.dlmoClock ?? "–")
                        LabeledContent("Body temperature low", value: c.cbtminClock ?? "–")
                        LabeledContent("Natural wake", value: c.naturalWakeClock ?? "–")
                    } else {
                        Text("Needs a week of nights and Health daylight; it runs once a day.")
                            .font(.footnote).foregroundStyle(.secondary)
                    }
                    NavigationLink("Plan a trip or a schedule change") { TravelView() }
                    NavigationLink("Your experiments") { ExperimentsView() }
                }
                Section {
                    NavigationLink("Pulse check (60 s, fingertip)") { PulseCheckView() }
                } header: { Text("Morning check") } footer: {
                    Text("Optional. The stand test runs by itself when you get out of bed with the Watch on.")
                }
                Section { NavigationLink("Apple Health sync") { HealthView() } }
            }
            .nightBackground()
            .navigationTitle("Today")
            .task { clock = try? await APIClient.shared.bodyClock() }
        }
    }

    private func log(done: String, _ op: @escaping () async throws -> Void) {
        Task {
            do {
                try await op()
                note = done
                error = nil
            } catch {
                self.error = error.localizedDescription
            }
        }
    }
}

/// Jet lag and schedule shifts: light and sleep timing day by day (box: /circadian/shift-plan).
struct TravelView: View {
    @State private var hours: Double = 6
    @State private var depart = Calendar.current.date(byAdding: .day, value: 4, to: Date()) ?? Date()
    @State private var plan: ShiftPlan?
    @State private var error: String?
    @State private var busy = false

    private static let day: DateFormatter = {
        let f = DateFormatter()
        f.locale = Locale(identifier: "en_US_POSIX")
        f.dateFormat = "yyyy-MM-dd"
        return f
    }()

    var body: some View {
        let _ = PerfProbe.render("TravelView")
        Form {
            Section {
                Stepper(value: $hours, in: -12...12, step: 1) {
                    LabeledContent("Time difference",
                                   value: hours == 0 ? "none" : String(format: "%+.0f h", hours))
                }
                DatePicker("Leaving", selection: $depart, displayedComponents: .date)
                Button(busy ? "Planning…" : "Make my plan") { make() }.disabled(busy || hours == 0)
            } footer: {
                Text("+ if the destination's clock is ahead (flying east, or an earlier schedule).")
            }
            if let e = error { Section { ErrorBanner(text: e) } }
            if let p = plan {
                if let s = p.summary { Section { Text(s).font(.footnote) } }
                ForEach(p.days ?? []) { d in
                    Section(header: Text("\(d.date ?? "") · \(d.phase ?? "")")) {
                        if let h = d.home {
                            LabeledContent("Sleep (home clock)", value: "\(h.bed ?? "–")–\(h.wake ?? "–")")
                            LabeledContent("Seek bright light", value: (h.seekLight ?? []).joined(separator: "–"))
                            LabeledContent("Avoid light", value: (h.avoidLight ?? []).joined(separator: "–"))
                        }
                        if let x = d.destination, d.phase != "before" {
                            LabeledContent("Sleep (local)", value: "\(x.bed ?? "–")–\(x.wake ?? "–")")
                        }
                    }
                }
                Section {
                    Text("While the days before you leave run, the bed's no-alarm wake follows this plan.")
                        .font(.footnote).foregroundStyle(.secondary)
                    Button("Clear plan", role: .destructive) {
                        Task { try? await APIClient.shared.clearShiftPlan(); plan = nil }
                    }
                    if let n = p.notIncluded { Text(n).font(.caption).foregroundStyle(.secondary) }
                }
            }
        }
        .nightBackground()
        .navigationTitle("Travel")
        .task { plan = try? await APIClient.shared.activeShiftPlan() }
    }

    private func make() {
        busy = true
        Task {
            defer { busy = false }
            do {
                plan = try await APIClient.shared.makeShiftPlan(hours: hours,
                                                                depart: Self.day.string(from: depart))
                error = nil
            } catch { self.error = error.localizedDescription }
        }
    }
}
