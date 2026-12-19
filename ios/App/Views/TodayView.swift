import SwiftUI

/// Today: log what affects tonight in one tap (the bar on top), then the day's cards, each
/// leading with one sentence; numbers and detail sit behind it. Logs go to Apple Health and on
/// to the box's analysis (App/QuickLogger.swift).
struct TodayView: View {
    @State private var clock: CircadianModelView?
    @State private var showClock = false

    var body: some View {
        let _ = PerfProbe.render("TodayView")
        NavigationStack {
            Form {
                BriefSection()
                Section {
                    QuickLogBar()
                } header: { Text("Log it") } footer: {
                    Text("Saved to Apple Health and counted in tonight's sleep. A meal after 9 pm counts as a late meal.")
                }
                Section {
                    CaffeineTodayRow()
                }
                MovementTargetSection()
                Section { DaylightCard(); MealTimingCard() }
                    .listRowBackground(Color.clear)
                DayCoachSections()
                Section {
                    if let line = PlainWords.bodyClock(sleepyFrom: clock?.dlmoClock,
                                                       naturalWake: clock?.naturalWakeClock) {
                        Text(line).font(.subheadline)
                            .fixedSize(horizontal: false, vertical: true)
                        DisclosureGroup("The details", isExpanded: $showClock) {
                            LabeledContent("Melatonin starts rising", value: clock?.dlmoClock ?? "–")
                            LabeledContent("Body temperature lowest", value: clock?.cbtminClock ?? "–")
                            LabeledContent("Natural wake-up", value: clock?.naturalWakeClock ?? "–")
                            Text("Worked out once a day from your nights and your daylight.")
                                .font(.footnote).foregroundStyle(.secondary)
                        }
                        .accessibilityIdentifier("today.clock.details")
                    } else {
                        Text("Your body clock shows here after a week of nights and daylight from Health.")
                            .font(.footnote).foregroundStyle(.secondary)
                    }
                    NavigationLink("Plan a trip or a schedule change") { TravelView() }
                    NavigationLink("Your experiments") { ExperimentsView() }
                } header: { Text("Body clock") }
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
}

/// Caffeine in one sentence ("Coffee is fine until 14:00"), the numbers under it, the curve
/// behind a tap. Re-read after each log.
struct CaffeineTodayRow: View {
    @State private var day: DayCaffeine?
    @State private var logger = QuickLogger.shared

    var body: some View {
        let _ = PerfProbe.render("CaffeineTodayRow")
        NavigationLink {
            CaffeineView()
        } label: {
            VStack(alignment: .leading, spacing: 3) {
                Text(PlainWords.caffeine(totalMg: day?.totalMg, budgetSpent: day?.budgetSpent,
                                         lastCoffeeBy: day?.lastCoffeeBy,
                                         overAtBedtime: day?.overThreshold))
                    .font(.subheadline)
                    .fixedSize(horizontal: false, vertical: true)
                if let n = PlainWords.caffeineNumbers(totalMg: day?.totalMg, nowMg: day?.nowMg) {
                    Text(n).font(.footnote).foregroundStyle(.secondary)
                }
            }
        }
        .accessibilityIdentifier("today.caffeine")
        .task(id: logger.note) { day = try? await APIClient.shared.dayCaffeine() }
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
