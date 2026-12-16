import SwiftUI

/// The day's own card, like the Watch (ios/Shared/DayContext.swift): the morning's "why" and
/// readiness, the day's caffeine and daylight, the evening's bedtime (and an early meeting's
/// alarm), bedtime's "Going to sleep". Away from home: the travel plan's light times. Its
/// headline is the Bed tab's hero when the box has no /insights/now (Hero.fallback); the whole
/// card is on Bed > More > Today's plan.
struct DayCard: View {
    @Environment(AppModel.self) private var model

    var body: some View {
        let _ = PerfProbe.render("DayCard")
        Ticking { tl in
            let t = model.today
            let phase = DayContext.phase(now: tl.date, sessionRunning: model.status?.isSessionRunning ?? false,
                                         today: t)
            let away = model.place == .away || (t?.away ?? false)
            if phase != .night {
                Card {
                    SectionLabel(text: title(phase, away: away))
                    if away, let tr = t?.travelToday?.destination {
                        if let s = tr.seekLight, s.count == 2 { Text("Seek bright light \(s[0])–\(s[1])") }
                        if let a = tr.avoidLight, a.count == 2 {
                            Text("Avoid light \(a[0])–\(a[1])").foregroundStyle(.secondary)
                        }
                        if let b = tr.bed, let w = tr.wake { Text("Sleep \(b)–\(w) local").font(.footnote) }
                    }
                    switch phase {
                    case .morning: morning(t)
                    case .day: day(t, now: tl.date)
                    case .evening: evening(t, now: tl.date)
                    case .bedtime: bedtime(t, now: tl.date)
                    case .night: EmptyView()
                    }
                    if let e = t?.experiment, let label = e.label {
                        Label("Experiment tonight: \(label)", systemImage: "flask")
                            .font(.footnote).foregroundStyle(.purple)
                    }
                }
            }
        }
    }

    private func title(_ p: DayPhase, away: Bool) -> String {
        let name = ["morning": "This morning", "day": "Today", "evening": "This evening",
                    "bedtime": "Bedtime", "night": "Tonight"][p.rawValue] ?? ""
        return away ? "\(name) · away" : name
    }

    @ViewBuilder private func morning(_ t: WatchToday?) -> some View {
        if let r = t?.readiness, let call = r.call {
            HStack(spacing: 14) {
                if let s = r.score { ReadinessRing(score: s, call: call) }
                VStack(alignment: .leading, spacing: 4) {
                    Text(call).font(.title2.bold())
                        .foregroundStyle(call == "Easy day" ? Color.orange : call == "Ready" ? Theme.good : Color.primary)
                    if let a = r.advice { Text(a.prefix(1).uppercased() + a.dropFirst()).font(.subheadline) }
                }
            }
            if let why = r.reasons, !why.isEmpty {
                Text(why.joined(separator: " · ")).font(.footnote).foregroundStyle(.secondary)
            }
            if r.illnessWatch == true, let txt = r.illnessText {
                Label(txt, systemImage: "thermometer.medium").font(.footnote).foregroundStyle(.orange)
            }
        }
        if let w = t?.why { Text(w).font(.footnote) }
    }

    @ViewBuilder private func day(_ t: WatchToday?, now: Date) -> some View {
        let cutoff = t?.cutoffToday ?? "14:00"
        if let m = DayContext.minutesUntil(cutoff, now: now), m > 0 {
            Text("Caffeine until \(cutoff) · \(DayContext.span(m)) left")
        } else {
            Text("No more caffeine today (past \(cutoff))").foregroundStyle(.orange)
        }
        if let d = t?.daylightMin, let g = t?.daylightGoalMin {
            ProgressView(value: min(d, g), total: max(g, 1)) {
                Text("Daylight \(Int(d)) of \(Int(g)) min").font(.footnote)
            }
            .tint(.yellow)
        }
        calendarLine(t)
    }

    @ViewBuilder private func evening(_ t: WatchToday?, now: Date) -> some View {
        if let bed = t?.tonight?.inBedBy, let m = DayContext.minutesUntil(bed, now: now), m > 0 {
            Text("In bed by \(bed)").font(.title3.bold())
            Text("in \(DayContext.span(m))\(t?.tonight?.lightsDownBy.map { " · lights down \($0)" } ?? "")")
                .font(.footnote).foregroundStyle(.secondary)
        }
        calendarLine(t)
        if let r = t?.room, let f = r.tempF {
            Text("Bedroom \(Int(f.rounded()))°F\(r.humidity.map { " · \(Int($0))% humidity" } ?? "")"
                 + (r.co2Ppm.map { " · CO2 \(Int($0)) ppm" + ($0 >= 1000 ? " (stale: open a window)" : "") } ?? ""))
                .font(.footnote).foregroundStyle(.secondary)
        }
    }

    @ViewBuilder private func bedtime(_ t: WatchToday?, now: Date) -> some View {
        if let bed = t?.tonight?.inBedBy, let m = DayContext.minutesUntil(bed, now: now) {
            Text(m > 0 ? "Bed in \(DayContext.span(m))" : "Bedtime was \(bed)").font(.title3.bold())
        }
        Button {
            Task { await model.bedtime() }
        } label: {
            Label("Going to sleep", systemImage: "bed.double.fill").frame(maxWidth: .infinity)
        }
        .buttonStyle(.borderedProminent).tint(.indigo)
        .accessibilityIdentifier("day.sleep")
        calendarLine(t)
    }

    /// An early first meeting tomorrow: the plan already follows it; the alarm is one tap.
    @ViewBuilder private func calendarLine(_ t: WatchToday?) -> some View {
        if let c = t?.calendar, c.earlierThanUsual == true, let wake = c.suggestedWake {
            HStack {
                Label("Tomorrow \(c.first ?? "") \(c.title ?? "")", systemImage: "calendar")
                    .font(.footnote).lineLimit(1)
                Spacer()
                if model.status?.wake?.wakeTime == nil {
                    Button("Alarm \(wake)") {
                        Task { await model.setWake(time: wake, windowMin: nil, vibrationPower: nil) }
                    }
                    .font(.footnote).buttonStyle(.bordered)
                }
            }
        }
    }
}
