import SwiftUI

/// Today's top card: the one thing worth doing at this hour (Shared/RightNow.swift), with its
/// button when there is something to press.
struct RightNowSection: View {
    @Environment(AppModel.self) private var model
    @State private var note: String?
    @State private var busy = false

    var body: some View {
        let _ = PerfProbe.render("RightNowSection")
        Section {
            Ticking { tl in
                let away: Bool = model.place == .away || (model.today?.away ?? false)
                let card: RightNowCard? = RightNow.card(now: tl.date, today: model.today,
                                                        status: model.status, away: away)
                VStack(alignment: .leading, spacing: 10) {
                    if let c = card {
                        content(c)
                    } else if model.status?.isSessionRunning ?? false {
                        Text("Your night is running. Nothing to do.").font(.subheadline)
                    } else {
                        Text("Getting your day…").font(.subheadline).foregroundStyle(.secondary)
                    }
                    if let n = note { Text(n).font(.footnote).foregroundStyle(.secondary) }
                }
                .frame(maxWidth: .infinity, minHeight: 64, alignment: .leading)
            }
        } header: { Text("Right now") }
    }

    @ViewBuilder private func content(_ c: RightNowCard) -> some View {
        Label {
            VStack(alignment: .leading, spacing: 4) {
                Text(c.title).font(.headline).fixedSize(horizontal: false, vertical: true)
                    .accessibilityIdentifier("now.title")
                if let l = c.line {
                    Text(l).font(.subheadline).foregroundStyle(.secondary)
                        .fixedSize(horizontal: false, vertical: true)
                }
            }
        } icon: {
            Image(systemName: c.icon).foregroundStyle(Theme.mid)
        }
        switch c.action {
        case .none:
            EmptyView()
        case .nap:
            Button("Nap 20 min on the bed") { nap() }
                .buttonStyle(.borderedProminent).tint(.indigo)
                .disabled(busy)
                .accessibilityIdentifier("now.nap")
        case .prep:
            HStack(spacing: 10) {
                Button("Warm +3") { Task { await model.setPrep(BedPrep.warm) } }
                    .accessibilityIdentifier("now.warm")
                Button("Cool −3") { Task { await model.setPrep(BedPrep.cool) } }
                    .accessibilityIdentifier("now.cool")
            }
            .buttonStyle(.bordered)
        case .sleep:
            Button("Going to sleep") { Task { await model.bedtime() } }
                .buttonStyle(.borderedProminent).tint(.indigo)
                .accessibilityIdentifier("now.sleep")
        }
    }

    private func nap() {
        busy = true
        Task {
            defer { busy = false }
            do {
                let r = try await APIClient.shared.armCoachNap(minutes: 20, override: false)
                note = r.wake?.method == "phone_alarm"
                    ? "Nap armed. Lie down; your phone wakes you."
                    : "Nap armed. Lie down; the bed vibrates to wake you."
            } catch {
                note = error.localizedDescription
            }
        }
    }
}

/// This week's effort against your usual, and how it split by heart rate.
struct TrainingLoadSection: View {
    @Environment(AppModel.self) private var model

    var body: some View {
        let _ = PerfProbe.render("TrainingLoadSection")
        Section {
            if let l = model.today?.dayPlan?.load {
                VStack(alignment: .leading, spacing: 4) {
                    if let t = l.label { Text(t).font(.headline) }
                    Text(l.text ?? "").font(.subheadline)
                        .fixedSize(horizontal: false, vertical: true)
                    Text("\(Int(l.weekMin ?? 0)) min of exercise in 7 days")
                        .font(.footnote).foregroundStyle(.secondary)
                    if let z = l.zonesLine {
                        Text(z).font(.footnote).foregroundStyle(.secondary)
                    }
                }
                .accessibilityIdentifier("today.load")
            } else {
                Text("Shows once Health has sent some exercise.")
                    .font(.footnote).foregroundStyle(.secondary)
            }
        } header: { Text("Training this week") } footer: {
            Text("Effort is minutes weighted by your heart rate, against your own last four weeks. The same workout from two apps counts once, and a workout left running stops where your heart rate came down.")
        }
    }
}

// The rest of the day, one tap from Today.

struct YourDayView: View {
    var body: some View {
        Form { BriefSection() }
            .nightBackground().navigationTitle("Your day")
        .countsOpen("today.day")
    }
}

struct IntakeAndLightView: View {
    var body: some View {
        Form {
            Section { CaffeineTodayRow() }
            Section { DaylightCard(); MealTimingCard() }
                .listRowBackground(Color.clear)
        }
        .nightBackground().navigationTitle("Coffee, light and meals")
        .countsOpen("today.intake")
    }
}

struct MoveAndTrainView: View {
    var body: some View {
        Form {
            TrainingLoadSection()
            MovementTargetSection()
        }
        .nightBackground().navigationTitle("Movement and training")
        .countsOpen("movement")
    }
}

struct NapAndShowerView: View {
    var body: some View {
        Form { DayCoachSections() }
            .nightBackground().navigationTitle("Nap, shower and air")
        .countsOpen("today.rest")
    }
}

struct BodyClockView: View {
    @State private var clock: CircadianModelView?
    @State private var showClock = false

    var body: some View {
        Form {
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
            }
        }
        .nightBackground().navigationTitle("Body clock")
        .countsOpen("bodyclock")
        .task { clock = try? await APIClient.shared.bodyClock() }
    }
}
