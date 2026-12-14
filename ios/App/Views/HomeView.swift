import SwiftUI

/// Home: what the bed is doing (on the Eight Sleep dial), the +/- dial, the room, the alarm,
/// and the one button that matters right now (Snooze / I'm awake / Help me fall asleep).
struct HomeView: View {
    @Environment(AppModel.self) private var model

    var body: some View {
        NavigationStack {
            ScrollView {
                VStack(spacing: 16) {
                    if model.boxUnreachable {
                        OfflineCard()
                    } else if let e = model.error { ErrorBanner(text: e) }
                    if let alert = model.status?.wakeAlert,
                       alert.ringing == true || alert.snoozedUntil != nil {
                        SnoozeCard(alert: alert)
                    } else {
                        DayCard()
                    }
                    DialCard()
                    AlarmCard()
                    SessionCard()
                }
                .padding(16)
            }
            .background(Color.black)
            .navigationTitle(Fmt.stateText(model.status))
            .toolbar {
                ToolbarItem(placement: .topBarTrailing) {
                    if let t = model.lastUpdated {
                        Text(t, style: .relative).font(.caption2).foregroundStyle(.secondary)
                    }
                }
            }
            .refreshable { await model.refresh() }
        }
    }
}

/// Shown when the bed's computer can't be reached. The Pod keeps its last setting; this card
/// opens the Eight Sleep app, and (once you sign in to Eight Sleep in Settings) steers the bed
/// directly through Eight Sleep's cloud.
struct OfflineCard: View {
    @Environment(\.openURL) private var openURL
    @State private var eight = EightModel.shared

    var body: some View {
        Card {
            Label("Bed computer is off or out of reach", systemImage: "wifi.slash")
                .font(.headline)
            Text("The bed is holding its last setting. Smart steering, the alarm program and the live sensors are paused until the computer is back.")
                .font(.footnote).foregroundStyle(.secondary)
            if eight.signedIn {
                directControls
            } else {
                Text("Sign in to Eight Sleep in Settings to change the bed's temperature from here.")
                    .font(.footnote).foregroundStyle(.secondary)
            }
            Button {
                openURL(URL(string: "eightsleep://")!) { ok in
                    if !ok { openURL(URL(string: "https://www.eightsleep.com")!) }
                }
            } label: {
                Text("Open the Eight Sleep app").frame(maxWidth: .infinity, minHeight: 44)
            }
            .buttonStyle(.bordered)
        }
        .task { if eight.signedIn { await eight.reload() } }
    }

    @ViewBuilder private var directControls: some View {
        if let st = eight.state {
            let dial = Dial.dial(level: Double(st.level))
            HStack {
                Text(st.isOn ? "Dial \(Dial.format(dial))" : "Off").font(.title2.bold())
                Spacer()
                if st.isOn {
                    Text("\(Int(Dial.fahrenheit(level: Double(st.level)).rounded()))°F water")
                        .font(.caption).foregroundStyle(.secondary)
                }
            }
        }
        HStack(spacing: 10) {
            Button { Task { await eight.step(-1) } } label: {
                Image(systemName: "minus").frame(maxWidth: .infinity, minHeight: 48)
            }
            .buttonStyle(.bordered)
            Button { Task { await eight.step(1) } } label: {
                Image(systemName: "plus").frame(maxWidth: .infinity, minHeight: 48)
            }
            .buttonStyle(.bordered)
            Button(role: .destructive) { Task { await eight.off() } } label: {
                Text("Off").frame(maxWidth: .infinity, minHeight: 48)
            }
            .buttonStyle(.bordered)
        }
        .disabled(eight.busy)
        if let e = eight.error { ErrorBanner(text: e) }
    }
}

struct SnoozeCard: View {
    @Environment(AppModel.self) private var model
    let alert: WakeAlert

    var body: some View {
        let mins = alert.snoozeMin ?? 9
        Card {
            HStack {
                if let u = alert.snoozedUntil, let d = AlarmNotifications.parse(u) {
                    Text("Snoozed until \(d.formatted(date: .omitted, time: .shortened))")
                        .font(.headline)
                } else {
                    Text("Time to get up").font(.headline)
                }
                Spacer()
                if let n = alert.snoozeCount, n > 0 {
                    Text("snoozed \(n)×").font(.caption).foregroundStyle(.secondary)
                }
            }
            HStack(spacing: 10) {
                Button {
                    Task { await model.snooze(minutes: mins) }
                } label: {
                    Text(alert.snoozedUntil != nil ? "Snooze again" : "Snooze \(mins) min")
                        .frame(maxWidth: .infinity, minHeight: 52)
                }
                .buttonStyle(.bordered)
                Button {
                    Task { await model.wakeUp() }
                } label: {
                    Text("I'm awake").frame(maxWidth: .infinity, minHeight: 52)
                }
                .buttonStyle(.borderedProminent)
            }
            .disabled(model.busy != nil)
            Text("Snooze stops the bed vibrating, turns the lights off and quiets your phone, then wakes you again.")
                .font(.caption).foregroundStyle(.secondary)
        }
    }
}

struct DialCard: View {
    @Environment(AppModel.self) private var model

    var body: some View {
        let s = model.status
        let on = s?.powerOn ?? true
        let canChange = on && (s?.mode ?? "auto") != "view" && model.busy == nil
        let heading = s?.headingLevel
        Card {
            SectionLabel(text: "Bed")
            HStack(alignment: .center) {
                DialButton(symbol: "minus", enabled: canChange) {
                    Task { await model.dialStep(-1) }
                }
                Spacer()
                VStack(spacing: 2) {
                    Text(on ? Fmt.dial(level: heading) : "Off")
                        .font(.system(size: 64, weight: .bold, design: .rounded))
                        .monospacedDigit()
                        .contentTransition(.numericText())
                    Text(on ? "\(Fmt.f(heading.map { Dial.fahrenheit(level: $0) })) water" : " ")
                        .font(.footnote).foregroundStyle(.secondary)
                }
                Spacer()
                DialButton(symbol: "plus", enabled: canChange) {
                    Task { await model.dialStep(1) }
                }
            }
            if on, let b = s?.bedNow {
                HStack(spacing: 10) {
                    // The Pod's level on the dial; a measured cover surface (warmed by your body,
                    // so not the dial's water) is shown as what it is.
                    MiniStat(title: "Bed now",
                             value: b.nowLevel != nil ? Fmt.dial(level: b.nowLevel) : Fmt.f(b.nowF),
                             sub: b.nowMeasured == true
                                ? "surface \(Int((b.nowF ?? 0).rounded()))°F (measured)"
                                : "\(Fmt.f(b.nowLevel.map { Dial.fahrenheit(level: $0) })) water")
                    MiniStat(title: "Heading to", value: Fmt.dial(level: b.headingLevel),
                             sub: [Fmt.f(b.headingF), b.trend.map { trendWord($0) }]
                                .compactMap { $0 }.joined(separator: " · "),
                             tint: b.trend == "warming" ? .orange : b.trend == "cooling" ? .cyan : .primary)
                }
            }
            if let r = s?.room, let f = r.f {
                Text(roomLine(r, f)).font(.caption).foregroundStyle(.secondary)
            }
            if s?.mode == "auto" && (s?.isSessionRunning ?? false) {
                Text("A change holds for an hour, then Autopilot takes over again (and learns from it).")
                    .font(.caption2).foregroundStyle(.secondary)
            }
        }
    }

    private func trendWord(_ t: String) -> String {
        t == "warming" ? "warming" : t == "cooling" ? "cooling" : "holding"
    }

    private func roomLine(_ r: RoomInfo, _ f: Double) -> String {
        var parts = ["Room \(Int(f.rounded()))°F"]
        if let u = r.usualF, abs(f - u) >= 0.5 {
            parts.append("\(Int(abs(f - u).rounded()))° \(f < u ? "colder" : "warmer") than usual")
        }
        if let b = r.biasF, abs(b) >= 0.05 {
            parts.append(String(format: "bed %@%.1f°F for it", b > 0 ? "+" : "−", abs(b)))
        }
        return parts.joined(separator: " · ")
    }
}

struct DialButton: View {
    let symbol: String
    let enabled: Bool
    let action: () -> Void
    var body: some View {
        Button(action: action) {
            Image(systemName: symbol)
                .font(.title.weight(.semibold))
                .frame(width: 64, height: 64)
                .background(Color(white: 0.18), in: RoundedRectangle(cornerRadius: 18))
        }
        .buttonStyle(.plain)
        .disabled(!enabled)
        .opacity(enabled ? 1 : 0.35)
        .accessibilityLabel(symbol == "plus" ? "Warmer" : "Cooler")
    }
}

struct MiniStat: View {
    let title: String
    let value: String
    let sub: String
    var tint: Color = .primary
    var body: some View {
        VStack(spacing: 2) {
            Text(title.uppercased()).font(.caption2).foregroundStyle(.secondary)
            Text(value).font(.title3.weight(.semibold)).monospacedDigit().foregroundStyle(tint)
            Text(sub).font(.caption2).foregroundStyle(.secondary).lineLimit(1)
        }
        .frame(maxWidth: .infinity)
        .padding(.vertical, 10)
        .background(Color(white: 0.16), in: RoundedRectangle(cornerRadius: 14))
    }
}

struct AlarmCard: View {
    @Environment(AppModel.self) private var model
    var body: some View {
        let w = model.status?.wake
        Card {
            SectionLabel(text: "Alarm")
            HStack(alignment: .firstTextBaseline) {
                Text(Fmt.clock(w?.wakeTime)).font(.title.weight(.semibold))
                Spacer()
                if let win = w?.windowMin, win > 0 {
                    Text("smart window \(win) min").font(.caption).foregroundStyle(.secondary)
                }
            }
            if let p = w?.vibrationPower {
                Text(p == 0 ? "No vibration (warm-up only)" : "Vibration \(p)%")
                    .font(.caption).foregroundStyle(.secondary)
            }
        }
    }
}

struct SessionCard: View {
    @Environment(AppModel.self) private var model
    var body: some View {
        let s = model.status
        Card {
            if s?.isSessionRunning ?? false {
                Button {
                    Task { await model.wakeUp() }
                } label: {
                    Label("I'm awake", systemImage: "sun.max.fill")
                        .frame(maxWidth: .infinity, minHeight: 48)
                }
                .buttonStyle(.borderedProminent)
                Button(role: .destructive) {
                    Task { await model.endSession() }
                } label: {
                    Text("End session (no morning light)").frame(maxWidth: .infinity)
                }
                .buttonStyle(.bordered)
            } else {
                Button {
                    Task { await model.bedtime() }
                } label: {
                    Label("Going to sleep", systemImage: "moon.zzz.fill")
                        .frame(maxWidth: .infinity, minHeight: 48)
                }
                .buttonStyle(.borderedProminent)
                Text("Starts your bedtime curve, the Watch's heart rate and the nightstand sensors. "
                     + "Leave the phone on its charger by the bed.")
                    .font(.caption).foregroundStyle(.secondary)
            }
            NightstandLine()
        }
        .disabled(model.busy != nil)
    }
}

/// What the nightstand phone has heard tonight (labels only; nothing is recorded).
struct NightstandLine: View {
    private var mon: NightstandMonitor { NightstandMonitor.shared }
    var body: some View {
        if mon.running {
            let c = mon.counts
            Text("Nightstand sensors on · snores \(c["snore"] ?? 0) · sounds \(c["noise_spike"] ?? 0)"
                 + " · pickups \(c["pickup"] ?? 0)" + (mon.sonarOn ? " · sonar breathing" : ""))
                .font(.caption2).foregroundStyle(.secondary)
        } else if let e = mon.error {
            Text(e).font(.caption2).foregroundStyle(.orange)
        }
    }
}
