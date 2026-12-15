import HealthKit
import SwiftUI

/// The Watch changes with the day (ios/Shared/DayContext.swift):
///   morning  - how rested, mood, last night, morning light
///   day      - daylight so far, caffeine taps with today's cutoff
///   evening  - in bed by / lights down, caffeine done, drinks
///   bedtime  - "Going to sleep" first
///   night    - the dial and "I'm awake" only, dark
/// ...and with the place: at home the bed's controls; away, the travel plan's light times and
/// "Track my sleep" (the Watch stream without the bed), the bed folded under "Bed at home".
struct WatchContextView: View {
    @Environment(WatchModel.self) private var model
    @Environment(HeartStreamer.self) private var heart

    var body: some View {
        TimelineView(.periodic(from: .now, by: 60)) { tl in
            let phase = DayContext.phase(now: tl.date,
                                         sessionRunning: model.status?.isSessionRunning ?? false,
                                         today: model.today)
            let away = model.place == .away || (model.today?.away ?? false)
            VStack(spacing: 10) {
                PhaseHeader(phase: phase, away: away)
                if away {
                    AwayCard(phase: phase, now: tl.date)
                    if phase == .bedtime || phase == .night { TrackSleepButton() }
                    if model.status != nil {
                        NavigationLink("Bed at home") {
                            ScrollView { VStack(spacing: 10) { WatchDial(); WatchSleepControls() } }
                        }
                    }
                } else {
                    switch phase {
                    case .night:
                        WatchNightScreen()
                    case .bedtime:
                        BedtimeCard(now: tl.date)
                        WatchSleepControls()
                        NavigationLink("Breathe") { WatchBreatheView() }
                        WatchDial()
                    case .morning:
                        WatchCheckin()
                        LastNightCard()
                        WatchDayPlanCard()
                        DaylightCard(morning: true)
                        WatchDial()
                    case .day:
                        WatchDayPlanCard()
                        DaylightCard(morning: false)
                        WatchMovementLine()
                        CaffeineCard(now: tl.date)
                        WatchDayCoachCard()
                        WatchDial()
                    case .evening:
                        EveningCard(now: tl.date)
                        NavigationLink("Breathe") { WatchBreatheView() }
                        DrinksCard()
                        WatchDial()
                        WatchSleepControls()
                    }
                }
            }
        }
    }
}

private struct PhaseHeader: View {
    let phase: DayPhase
    let away: Bool
    var body: some View {
        let name: String = {
            switch phase {
            case .night: return "Night"
            case .morning: return "Morning"
            case .day: return "Today"
            case .evening: return "Evening"
            case .bedtime: return "Bedtime"
            }
        }()
        Label(away ? "\(name) · away" : name, systemImage: away ? "airplane" : "house.fill")
            .font(.caption2).foregroundStyle(.secondary)
    }
}

private struct LastNightCard: View {
    @Environment(WatchModel.self) private var model
    var body: some View {
        if let r = model.today?.readiness, let call = r.call {
            VStack(spacing: 2) {
                if let sc = r.score {
                    Gauge(value: max(0, min(100, sc)), in: 0...100) {
                        Text("Ready")
                    } currentValueLabel: {
                        Text("\(Int(sc))")
                    }
                    .gaugeStyle(.accessoryCircular)
                    .tint(Gradient(colors: [.orange, .yellow, .green]))
                }
                Text(call).font(.headline)
                    .foregroundStyle(call == "Easy day" ? Color.orange : call == "Ready" ? Color.green : Color.white)
                if r.illnessWatch == true {
                    Label("Rest today: you may be fighting something", systemImage: "thermometer.medium")
                        .font(.caption2).foregroundStyle(.orange).multilineTextAlignment(.center)
                } else if let a = r.advice {
                    Text(a).font(.caption2).foregroundStyle(.secondary).multilineTextAlignment(.center)
                }
            }
        }
        if let w = model.today?.why {
            Text(w).font(.caption2).multilineTextAlignment(.center)
        }
        if let n = model.today?.lastNight, let h = n.sleepH {
            VStack(spacing: 2) {
                Text(String(format: "%.1f h asleep", h)).font(.headline)
                if let w = n.wakeUps { Text("\(Int(w)) wake-ups").font(.caption2).foregroundStyle(.secondary) }
                if let d = model.today?.debtH, d >= 0.5 {
                    Text(String(format: "Sleep debt %.1f h", d)).font(.caption2).foregroundStyle(.orange)
                }
            }
        }
    }
}

private struct DaylightCard: View {
    @Environment(WatchModel.self) private var model
    let morning: Bool
    var body: some View {
        let got = model.today?.daylightMin ?? 0
        let goal = max(1, model.today?.daylightGoalMin ?? 30)
        VStack(spacing: 4) {
            Gauge(value: min(got, goal), in: 0...goal) {
                Image(systemName: "sun.max.fill")
            } currentValueLabel: {
                Text("\(Int(got))")
            }
            .gaugeStyle(.accessoryCircularCapacity)
            .tint(.yellow)
            if let seek = model.today?.travelToday?.home?.seekLight, seek.count == 2 {
                Text("Bright light \(seek[0])–\(seek[1]) today").font(.caption2)
            } else if got < goal {
                Text(morning ? "10 min outside this morning sets your clock" :
                        "\(Int(goal - got)) min of daylight to go")
                    .font(.caption2).foregroundStyle(.secondary).multilineTextAlignment(.center)
            }
        }
    }
}

private struct CaffeineCard: View {
    @Environment(WatchModel.self) private var model
    let now: Date
    @State private var note: String?
    var body: some View {
        let cutoff = model.today?.cutoffToday ?? "14:00"
        let left = DayContext.minutesUntil(cutoff, now: now) ?? 0
        VStack(spacing: 4) {
            if left > 0 {
                Text("Caffeine until \(cutoff) · \(DayContext.span(left))").font(.caption2)
                HStack {
                    Button("☕︎") { log(95, "Coffee") }.accessibilityIdentifier("watch.caffeine.coffee")
                    Button("Esp") { log(63, "Espresso") }.accessibilityIdentifier("watch.caffeine.espresso")
                    Button("Tea") { log(47, "Tea") }.accessibilityIdentifier("watch.caffeine.tea")
                }
                .font(.footnote)
            } else {
                Text("No more caffeine today (past \(cutoff))").font(.caption2).foregroundStyle(.orange)
            }
            if let mg = model.today?.caffeineMg, mg > 0 {
                Text("\(Int(mg)) mg so far").font(.caption2).foregroundStyle(.secondary)
            }
            if let board = model.today?.caffeineOnBoardMg {
                let atBed = (model.today?.caffeineBedtimeMg).map { " · ~\(Int($0)) at bed" } ?? ""
                Text("\(Int(board)) mg on board\(atBed)")
                    .font(.caption2).foregroundStyle(.secondary)
            }
            if let n = note { Text(n).font(.caption2) }
        }
    }

    private func log(_ mg: Double, _ what: String) {
        Task {
            note = await WatchLog.caffeine(mg: mg) ? "\(what) logged" : "Couldn't save to Health"
            model.invalidateToday()
        }
    }
}

private struct DrinksCard: View {
    @Environment(WatchModel.self) private var model
    @State private var note: String?
    var body: some View {
        VStack(spacing: 4) {
            Button("Log a drink") {
                Task {
                    note = await WatchLog.drink() ? "Drink logged" : "Couldn't save to Health"
                    model.invalidateToday()
                }
            }
            .font(.footnote)
            .accessibilityIdentifier("watch.drink")
            if let n = note { Text(n).font(.caption2) }
        }
    }
}

private struct EveningCard: View {
    @Environment(WatchModel.self) private var model
    let now: Date
    var body: some View {
        let t = model.today?.tonight
        VStack(spacing: 3) {
            if let bed = t?.inBedBy, let m = DayContext.minutesUntil(bed, now: now), m > 0 {
                Text("In bed by \(bed)").font(.headline)
                Text("in \(DayContext.span(m))").font(.caption2).foregroundStyle(.secondary)
            }
            if let dim = t?.lightsDownBy, let m = DayContext.minutesUntil(dim, now: now) {
                Text(m > 0 ? "Lights down at \(dim)" : "Lights down now: screens away, lamps low")
                    .font(.caption2)
            }
            if let dlmo = model.today?.bodyClock?.dlmo {
                Text("Melatonin rises ~\(dlmo)").font(.caption2).foregroundStyle(.secondary)
            }
            if let c = model.today?.calendar, c.earlierThanUsual == true, let w = c.suggestedWake {
                Text("Early start \(c.first ?? "") · alarm \(w)?").font(.caption2).foregroundStyle(.orange)
            }
            if let e = model.today?.experiment?.label {
                Text("Experiment: \(e)").font(.caption2).foregroundStyle(.purple)
            }
        }
    }
}

private struct BedtimeCard: View {
    @Environment(WatchModel.self) private var model
    let now: Date
    var body: some View {
        if let bed = model.today?.tonight?.inBedBy, let m = DayContext.minutesUntil(bed, now: now) {
            Text(m > 0 ? "Bed in \(DayContext.span(m))" : "Bedtime was \(bed)")
                .font(.footnote)
        }
        if let w = model.status?.wake?.wakeTime ?? model.today?.tonight?.wake {
            Text("Wake \(w)").font(.caption2).foregroundStyle(.secondary)
        }
    }
}

private struct AwayCard: View {
    @Environment(WatchModel.self) private var model
    let phase: DayPhase
    let now: Date
    var body: some View {
        VStack(spacing: 3) {
            if let tr = model.today?.travelToday {
                let dest = tr.destination
                if let s = dest?.seekLight, s.count == 2 { Text("Seek light \(s[0])–\(s[1])").font(.caption2) }
                if let a = dest?.avoidLight, a.count == 2 {
                    Text("Avoid light \(a[0])–\(a[1])").font(.caption2).foregroundStyle(.secondary)
                }
                if let b = dest?.bed, let w = dest?.wake { Text("Sleep \(b)–\(w) local").font(.caption2) }
            } else {
                Text("Away from home: the bed is idle.").font(.caption2).foregroundStyle(.secondary)
            }
        }
    }
}

/// Away: the Watch's overnight stream without the bed (it reaches the box when it can).
private struct TrackSleepButton: View {
    @Environment(HeartStreamer.self) private var heart
    var body: some View {
        if heart.running {
            Button("Stop tracking") { Task { await heart.stopByUser() } }.tint(.gray)
                .accessibilityIdentifier("watch.track.stop")
        } else {
            Button("Track my sleep") { Task { await heart.start() } }.tint(.indigo)
                .accessibilityIdentifier("watch.track.start")
        }
    }
}

/// Health entries from the Watch.
enum WatchLog {
    private static let store = HKHealthStore()

    static func caffeine(mg: Double) async -> Bool {
        guard let t = HKQuantityType.quantityType(forIdentifier: .dietaryCaffeine) else { return false }
        return await save(HKQuantitySample(type: t, quantity: HKQuantity(unit: .gramUnit(with: .milli),
                                                                          doubleValue: mg),
                                           start: Date(), end: Date()), t)
    }

    static func drink() async -> Bool {
        guard let t = HKQuantityType.quantityType(forIdentifier: .numberOfAlcoholicBeverages) else { return false }
        return await save(HKQuantitySample(type: t, quantity: HKQuantity(unit: .count(), doubleValue: 1),
                                           start: Date(), end: Date()), t)
    }

    private static func save(_ s: HKSample, _ t: HKSampleType) async -> Bool {
        do {
            try await store.requestAuthorization(toShare: [t], read: [])
            try await store.save(s)
            return true
        } catch {
            return false
        }
    }
}
