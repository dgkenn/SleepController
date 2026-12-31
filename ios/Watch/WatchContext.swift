import HealthKit
import SwiftUI

/// The Watch changes with the day (ios/Shared/DayContext.swift):
///   morning  - how rested, mood, last night, morning light
///   day      - daylight so far, caffeine taps with today's cutoff
///   evening  - in bed by / lights down, caffeine done, drinks
///   bedtime  - "Going to sleep" first
///   night    - the dial and "I'm awake" only, dark
/// ...and with the place: at home the bed's controls; away, the day's own cards (plan, daylight,
/// caffeine, travel light times), "Track my sleep" (the Watch stream without the bed), the bed
/// folded under "Bed at home". A night running on the bed while you are away is not yours.
struct WatchContextView: View {
    @Environment(WatchModel.self) private var model

    var body: some View {
        WatchTicking { tl in
            let away: Bool = model.away
            let phase: DayPhase = DayContext.phase(now: tl.date,
                                                   sessionRunning: model.status?.isSessionRunning ?? false,
                                                   today: model.today, away: away)
            VStack(spacing: 10) {
                PhaseHeader(phase: phase, away: away)
                WatchRightNow(phase: phase, now: tl.date, away: away)
                if away {
                    AwayContent(phase: phase, now: tl.date)
                } else {
                    switch phase {
                    case .night:
                        WatchNightScreen()
                    case .bedtime:
                        BedtimeCard(now: tl.date)
                        WatchSleepControls()
                        WatchBedPrep()
                        NavigationLink("Breathe") { WatchBreatheView() }
                        WatchDial()
                    case .morning:
                        WatchComfortCheck()
                        WatchCheckin()
                        LastNightCard()
                        WatchMoreToday(phase: phase, now: tl.date, away: false)
                        WatchBedPrep()
                        WatchDial()
                    case .day:
                        CaffeineCard(now: tl.date)
                        WatchMoreToday(phase: phase, now: tl.date, away: false)
                        WatchBedPrep()
                        WatchDial()
                    case .evening:
                        EveningCard(now: tl.date)
                        WatchEveningCheckin()
                        NavigationLink("Breathe") { WatchBreatheView() }
                        WatchQuickLogRow()
                        WatchBedPrep()
                        WatchDial()
                        WatchSleepControls()
                    }
                }
            }
        }
    }
}

/// Away from home: what is useful anywhere, from the cached day, and the bed folded under
/// "Bed at home". No dial on top, and nothing here changes the bed.
private struct AwayContent: View {
    @Environment(WatchModel.self) private var model
    @Environment(HeartStreamer.self) private var heart
    let phase: DayPhase
    let now: Date

    var body: some View {
        let bare: Bool = model.today == nil
        let asleepTime: Bool = phase == .bedtime || phase == .night
        VStack(spacing: 10) {
            TripCard()
            switch phase {
            case .morning:
                if NightAtHome.wasHome(marked: UserDefaults.standard.string(forKey: NightAtHome.key), now: now) {
                    WatchComfortCheck()
                    WatchCheckin()
                }
                LastNightCard()
                WatchMoreToday(phase: phase, now: now, away: true)
            case .day:
                CaffeineCard(now: now)
                WatchMoreToday(phase: phase, now: now, away: true)
            case .evening:
                EveningCard(now: now)
                if !bare { WatchQuickLogRow() }
                NavigationLink("Breathe") { WatchBreatheView(bed: false) }
            case .bedtime, .night:
                BedtimeCard(now: now)
                TrackSleepButton()
                NavigationLink("Breathe") { WatchBreatheView(bed: false) }
            }
            // nothing cached yet: at least the caffeine cutoff and the quick log
            if bare && phase != .day { CaffeineCard(now: now) }
            // a night tracked away can be stopped at any hour
            if heart.running && !asleepTime { TrackSleepButton() }
            if model.status != nil {
                NavigationLink("Bed at home") {
                    ScrollView { BedAtHome() }
                }
            }
        }
    }
}

/// The one thing worth doing at this hour, the same as the phone's (Shared/RightNow.swift).
/// Words only: the button for it is in the cards below. Bedtime has its own card.
private struct WatchRightNow: View {
    @Environment(WatchModel.self) private var model
    let phase: DayPhase
    let now: Date
    let away: Bool

    var body: some View {
        if phase != .night, phase != .bedtime,
           let c = RightNow.card(now: now, today: model.today, status: model.status, away: away) {
            VStack(spacing: 2) {
                Label(c.title, systemImage: c.icon).font(.headline)
                    .multilineTextAlignment(.center)
                    .accessibilityIdentifier("watch.now")
                if let l = c.line {
                    Text(l).font(.caption2).foregroundStyle(.secondary)
                        .multilineTextAlignment(.center)
                }
            }
        }
    }
}

/// The rest of the day's cards, one tap away.
private struct WatchMoreToday: View {
    let phase: DayPhase
    let now: Date
    let away: Bool

    var body: some View {
        NavigationLink("More today") {
            ScrollView {
                VStack(spacing: 10) {
                    WatchDayPlanCard()
                    DaylightCard(morning: phase == .morning)
                    WatchMovementLine()
                    WatchDayCoachCard(bed: !away)
                }
            }
            .navigationTitle("More today")
        }
        .accessibilityIdentifier("watch.more.today")
    }
}

private struct BedAtHome: View {
    var body: some View {
        VStack(spacing: 10) {
            WatchDial()
            WatchBedPrep()
            WatchSleepControls()
        }
    }
}

/// "Preheat +3" / "Pre-cool −3" before you get in (Shared/BedPrep.swift).
private struct WatchBedPrep: View {
    @Environment(WatchModel.self) private var model

    var body: some View {
        let info: BedPrepInfo? = model.status?.bedPrep
        let line: String? = BedPrep.line(info, clock: { (d: Date) -> String in
            d.formatted(date: .omitted, time: .shortened)
        })
        if BedPrep.shows(info: info, sessionRunning: model.status?.isSessionRunning ?? false, away: false) {
            VStack(spacing: 4) {
                HStack(spacing: 4) {
                    button(BedPrep.warm, name: "Preheat", level: "+3", tint: WatchTemp.hotter, id: "watch.prep.warm")
                    button(BedPrep.cool, name: "Pre-cool", level: "−3", tint: WatchTemp.colder, id: "watch.prep.cool")
                }
                if model.prepSending { Text("Sending…").font(.caption2).foregroundStyle(.secondary) }
                if let line {
                    Text(line).font(.caption2).multilineTextAlignment(.center)
                    Button("Stop") { Task { await model.setPrep(nil) } }
                        .tint(.gray)
                        .disabled(model.prepSending)
                        .accessibilityIdentifier("watch.prep.stop")
                }
                if model.prepFailed {
                    Text(BedPrep.failed).font(.caption2).foregroundStyle(.orange)
                        .multilineTextAlignment(.center)
                }
            }
        }
    }

    private func button(_ dial: Int, name: String, level: String, tint: Color, id: String) -> some View {
        Button {
            Task { await model.setPrep(dial) }
        } label: {
            VStack(spacing: 0) {
                Text(name).font(.caption2.weight(.semibold)).lineLimit(1).minimumScaleFactor(0.7)
                Text(level).font(.headline)
            }
            .frame(maxWidth: .infinity, minHeight: 40)
        }
        .tint(tint)
        .disabled(model.prepSending)
        .accessibilityIdentifier(id)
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

/// The day's caffeine in words (the cutoff, what's in you), over the one-tap logging row.
private struct CaffeineCard: View {
    @Environment(WatchModel.self) private var model
    let now: Date
    var body: some View {
        let cutoff = model.today?.cutoffToday ?? "14:00"
        let left = Hero.minutesUntilToday(cutoff, now: now) ?? 0
        VStack(spacing: 4) {
            if left > 0 {
                Text("Coffee is fine until \(cutoff)").font(.caption2)
            } else {
                Text("No more caffeine today (past \(cutoff))").font(.caption2).foregroundStyle(.orange)
            }
            WatchQuickLogRow()
            if let board = model.today?.caffeineOnBoardMg {
                let atBed = (model.today?.caffeineBedtimeMg).map { " · ~\(Int($0)) at bed" } ?? ""
                Text("\(Int(board)) mg in you\(atBed)")
                    .font(.caption2).foregroundStyle(.secondary)
            } else if let mg = model.today?.caffeineMg, mg > 0 {
                Text("\(Int(mg)) mg so far").font(.caption2).foregroundStyle(.secondary)
            }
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

/// The travel plan's light and sleep times, while there is a trip.
private struct TripCard: View {
    @Environment(WatchModel.self) private var model
    var body: some View {
        if let tr = model.today?.travelToday {
            let dest = tr.destination
            VStack(spacing: 3) {
                if let s = dest?.seekLight, s.count == 2 { Text("Seek light \(s[0])–\(s[1])").font(.caption2) }
                if let a = dest?.avoidLight, a.count == 2 {
                    Text("Avoid light \(a[0])–\(a[1])").font(.caption2).foregroundStyle(.secondary)
                }
                if let b = dest?.bed, let w = dest?.wake { Text("Sleep \(b)–\(w) local").font(.caption2) }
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
            Button("Track my sleep") { Task { await heart.start(awayTracking: true) } }.tint(.indigo)
                .accessibilityIdentifier("watch.track.start")
        }
    }
}

/// Health entries from the Watch (the phone's Health sync passes them on to the bed's computer).
enum WatchLog {
    private static let store = HKHealthStore()

    private static func sampleType(for target: QuickLogItem.Target) -> HKSampleType? {
        switch target {
        case .caffeine: return HKQuantityType.quantityType(forIdentifier: .dietaryCaffeine)
        case .alcohol: return HKQuantityType.quantityType(forIdentifier: .numberOfAlcoholicBeverages)
        case .mood, .meal: return nil
        }
    }

    /// Save one tap's sample; its UUID (for Undo), nil if Health refused.
    static func log(_ item: QuickLogItem, at date: Date) async -> UUID? {
        guard let t = sampleType(for: item.target), let q = t as? HKQuantityType else { return nil }
        let unit: HKUnit = item.target == .caffeine ? .gramUnit(with: .milli) : .count()
        let sample = HKQuantitySample(type: q, quantity: HKQuantity(unit: unit, doubleValue: item.amount),
                                      start: date, end: date)
        do {
            try await store.ask(toShare: [t], read: [])
            try await store.save(sample)
            return sample.uuid
        } catch {
            return nil
        }
    }

    /// Undo: delete the sample this Watch saved.
    static func remove(uuid: UUID, target: QuickLogItem.Target) async -> Bool {
        guard let t = sampleType(for: target) else { return false }
        do {
            _ = try await store.deleteObjects(of: t, predicate: HKQuery.predicateForObject(with: uuid))
            return true
        } catch {
            return false
        }
    }
}
