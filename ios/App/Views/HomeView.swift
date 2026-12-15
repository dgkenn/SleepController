import SwiftUI

/// Home: what the bed is doing (on the Eight Sleep dial), the +/- dial, the room, the alarm,
/// and the one button that matters right now (Snooze / I'm awake / Help me fall asleep).
struct HomeView: View {
    @Environment(AppModel.self) private var model
    @State private var showFull = false

    var body: some View {
        let _ = PerfProbe.render("HomeView")
        NavigationStack {
            TimelineView(.periodic(from: .now, by: 60)) { tl in
                let phase = DayContext.phase(now: tl.date,
                                             sessionRunning: model.status?.isSessionRunning ?? false,
                                             today: model.today)
                // From the smart window's start the full Home comes back, alarm controls on top
                // (2026-12-14: the dim night screen offered only "I'm awake" while the lights rose).
                let alarm = model.alarmNear(now: tl.date)
                if phase == .night && !showFull && !alarm && !model.boxUnreachable {
                    NightHomeView(showFull: $showFull)
                } else {
                    content(phase)
                }
            }
            .onChange(of: model.status?.isSessionRunning ?? false) { _, running in
                if running { showFull = false }
            }
        }
    }

    @ViewBuilder private func content(_ phase: DayPhase) -> some View {
        ScrollView {
            VStack(spacing: 16) {
                AlertsBanner()
                if model.boxUnreachable {
                    OfflineCard()
                } else if let e = model.error { ErrorBanner(text: e) }
                if model.alarmNear() {
                    SnoozeCard(alert: model.status?.wakeAlert)
                }
                MorningLightCard()
                SetupChecklist()
                if phase == .morning {
                    CheckinCard()
                    DayCard()
                    LastNightCard()
                } else if phase == .evening || phase == .bedtime {
                    DayCard()
                    WindDownCard()
                } else {
                    DayCard()
                }
                DialCard()
                AlarmCard()
                SessionCard()
                if phase == .night {
                    Button("Back to night mode") { showFull = false }
                        .font(.footnote).foregroundStyle(.secondary)
                }
            }
            .padding(16)
        }
        .nightBackground()
        .navigationTitle(Fmt.stateText(model.status))
        .toolbar {
            ToolbarItem(placement: .topBarTrailing) { ConnectionPill() }
        }
        .refreshable {
            await model.refresh()
            await model.refreshDay(force: true)
        }
    }
}

/// Shown when the bed's computer can't be reached. The Pod keeps its last setting; this card
/// opens the Eight Sleep app, and (once you sign in to Eight Sleep in Settings) steers the bed
/// directly through Eight Sleep's cloud.
struct OfflineCard: View {
    @Environment(AppModel.self) private var model
    @Environment(\.openURL) private var openURL
    @State private var eight = EightModel.shared

    var body: some View {
        let _ = PerfProbe.render("OfflineCard")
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
            if model.place != .away {
                VStack(alignment: .leading, spacing: 6) {
                    Text("At home? The usual cause is the phone not being allowed on the home network, or not being on your Wi-Fi.")
                        .font(.footnote)
                    Button {
                        if let u = URL(string: UIApplication.openSettingsURLString) { openURL(u) }
                    } label: {
                        Label("Check Local Network access for SleepCtl", systemImage: "network")
                            .font(.footnote.weight(.semibold))
                    }
                }
                .padding(10)
                .background(Color.white.opacity(0.05), in: RoundedRectangle(cornerRadius: 12))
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
                Label("Colder", systemImage: "arrow.down").font(.headline)
                    .frame(maxWidth: .infinity, minHeight: 48)
            }
            .buttonStyle(.borderedProminent).tint(Theme.colder)
            Button { Task { await eight.step(1) } } label: {
                Label("Hotter", systemImage: "arrow.up").font(.headline)
                    .frame(maxWidth: .infinity, minHeight: 48)
            }
            .buttonStyle(.borderedProminent).tint(Theme.hotter)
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
    /// nil while the lights come up before the alarm time (the box calls it ringing only then).
    let alert: WakeAlert?

    var body: some View {
        let _ = PerfProbe.render("SnoozeCard")
        let mins = alert?.snoozeMin ?? 9
        let ringing = alert?.ringing == true
        Card {
            HStack {
                if let u = alert?.snoozedUntil, let d = AlarmNotifications.parse(u) {
                    Text("Snoozed until \(d.formatted(date: .omitted, time: .shortened))")
                        .font(.headline)
                } else if ringing {
                    Text("Time to get up").font(.headline)
                } else {
                    Text("Your alarm is waking you").font(.headline)
                }
                Spacer()
                if let n = alert?.snoozeCount, n > 0 {
                    Text("snoozed \(n)×").font(.caption).foregroundStyle(.secondary)
                }
            }
            HStack(spacing: 10) {
                Button {
                    Task { await model.snooze(minutes: mins) }
                } label: {
                    Text(alert?.snoozedUntil != nil ? "Snooze again" : "Snooze \(mins) min")
                        .frame(maxWidth: .infinity, minHeight: 52)
                }
                .buttonStyle(.bordered)
                .accessibilityIdentifier("alarm.snooze")
                Button {
                    Task { await model.wakeUp() }
                } label: {
                    Text("I'm awake").frame(maxWidth: .infinity, minHeight: 52)
                }
                .buttonStyle(.borderedProminent)
                .accessibilityIdentifier("alarm.awake")
            }
            HStack(spacing: 10) {
                Button {
                    Task { await model.lightsOff() }
                } label: {
                    Label(model.lightsOffAt != nil ? "Lights are off" : "Lights off",
                          systemImage: "lightbulb.slash")
                        .frame(maxWidth: .infinity, minHeight: 44)
                }
                .buttonStyle(.bordered)
                .disabled(model.lightsOffAt != nil)
                .accessibilityIdentifier("alarm.lightsOff")
                Button {
                    Task { await model.alarmOff() }
                } label: {
                    Label("Alarm off", systemImage: "alarm.waves.left.and.right")
                        .frame(maxWidth: .infinity, minHeight: 44)
                }
                .buttonStyle(.bordered)
                .accessibilityIdentifier("alarm.off")
            }
            .disabled(model.busy == "lights" || model.busy == "alarm-off")
            .sensoryFeedback(.success, trigger: model.lightsOffAt)
            Text("Snooze quiets the bed, the lights and your phone, then wakes you again. Alarm off stops it all and keeps the lights off; you stay in bed. I'm awake ends the night and starts your morning light.")
                .font(.caption).foregroundStyle(.secondary)
        }
    }
}

/// After "I'm awake": the morning light dose is on -- one tap turns it off.
struct MorningLightCard: View {
    @Environment(AppModel.self) private var model
    var body: some View {
        let _ = PerfProbe.render("MorningLightCard")
        TimelineView(.periodic(from: .now, by: 60)) { tl in
            if AlarmWindow.morningLightOn(wokeAt: model.wokeAt, now: tl.date),
               model.lightsOffAt.map({ $0 < (model.wokeAt ?? .distantPast) }) ?? true {
                Card {
                    Label("Your morning light is on", systemImage: "sun.max.fill").font(.headline)
                    Text("Bright light now helps set your body clock for tonight.")
                        .font(.footnote).foregroundStyle(.secondary)
                    Button {
                        Task { await model.lightsOff() }
                    } label: {
                        Label("Lights off", systemImage: "lightbulb.slash")
                            .frame(maxWidth: .infinity, minHeight: 44)
                    }
                    .buttonStyle(.bordered)
                    .disabled(model.busy == "lights")
                    .accessibilityIdentifier("morning.lightsOff")
                }
            }
        }
    }
}

struct DialCard: View {
    @Environment(AppModel.self) private var model

    var body: some View {
        let _ = PerfProbe.render("DialCard")
        let s = model.status
        let on = model.shownPower
        let canChange = on && model.shownMode != "view"
        let shown = model.shownLevel
        let pending = model.batch.pending
        Card {
            HStack {
                SectionLabel(text: "Bed")
                Spacer()
                if model.sending || pending != 0 {
                    Label(pending != 0 ? String(format: "%+d pending", pending) : "Sending…",
                          systemImage: "arrow.up.arrow.down")
                        .font(.caption2).foregroundStyle(.secondary)
                }
            }
            ZStack {
                ThermalArc(level: on ? shown : nil, nowLevel: on ? s?.bedNow?.nowLevel : nil)
                    .frame(width: 210, height: 210)
                VStack(spacing: 2) {
                    Text(on ? Fmt.dial(level: shown) : "Off")
                        .font(.system(size: 56, weight: .bold, design: .rounded))
                        .monospacedDigit()
                        .contentTransition(.numericText())
                        .foregroundStyle(pending != 0 || model.optimisticLevel != nil
                                         ? Theme.thermal(level: shown ?? 0) : .primary)
                        .animation(.snappy, value: shown)
                    Text(on ? "\(Fmt.f(shown.map { Dial.fahrenheit(level: $0) })) water" : " ")
                        .font(.footnote).foregroundStyle(.secondary)
                }
            }
            .frame(maxWidth: .infinity)
            .accessibilityElement(children: .ignore)
            .accessibilityLabel("Bed temperature")
            .accessibilityValue(on ? "dial \(Fmt.dial(level: shown))" : "off")
            .accessibilityAdjustableAction { dir in
                guard canChange else { return }
                model.tapDial(dir == .increment ? 1 : -1)
            }
            HStack(spacing: 14) {
                DialButton(symbol: "minus", enabled: canChange) { model.tapDial(-1) }
                DialButton(symbol: "plus", enabled: canChange) { model.tapDial(1) }
            }
            .sensoryFeedback(.selection, trigger: pending)
            .sensoryFeedback(.error, trigger: model.dialRefusals)
            if let n = model.dialNote {
                Text(n).font(.caption).foregroundStyle(.orange)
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
                             tint: b.trend == "warming" ? Theme.warm : b.trend == "cooling" ? Theme.cool : .primary)
                }
            }
            if let r = s?.room, let f = r.f {
                Text(roomLine(r, f)).font(.caption).foregroundStyle(.secondary)
            }
            HoldLine()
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

/// "Your setting holds until 11:04 pm, then Autopilot" while an app change is being held.
struct HoldLine: View {
    @Environment(AppModel.self) private var model
    var body: some View {
        let _ = PerfProbe.render("HoldLine")
        TimelineView(.periodic(from: .now, by: 30)) { tl in
            if (model.status?.mode ?? "auto") == "auto", let until = model.holdUntil, until > tl.date {
                Label("Your setting holds until \(until.formatted(date: .omitted, time: .shortened)), then Autopilot takes over (and learns from it).",
                      systemImage: "hand.raised.fill")
                    .font(.caption2).foregroundStyle(.secondary)
            } else if model.status?.mode == "manual" {
                Label("Manual: the bed stays where you set it.", systemImage: "slider.horizontal.3")
                    .font(.caption2).foregroundStyle(.secondary)
            }
        }
    }
}

/// The dial as an arc, cool to warm, with a dot where the bed is heading and a tick where it is now.
struct ThermalArc: View {
    let level: Double?
    let nowLevel: Double?
    private let sweep = 270.0

    var body: some View {
        let _ = PerfProbe.render("ThermalArc")
        GeometryReader { g in
            let size = min(g.size.width, g.size.height)
            let r = size / 2 - 10
            let c = CGPoint(x: g.size.width / 2, y: g.size.height / 2)
            ZStack {
                Circle()
                    .trim(from: 0, to: sweep / 360)
                    .stroke(Color.white.opacity(0.08), style: StrokeStyle(lineWidth: 14, lineCap: .round))
                    .rotationEffect(.degrees(135))
                if let level {
                    Circle()
                        .trim(from: 0, to: fraction(level) * sweep / 360)
                        .stroke(Theme.thermalGradient, style: StrokeStyle(lineWidth: 14, lineCap: .round))
                        .rotationEffect(.degrees(135))
                        .animation(.snappy, value: level)
                    Circle()
                        .fill(Theme.thermal(level: level))
                        .overlay(Circle().stroke(Color.white, lineWidth: 3))
                        .frame(width: 24, height: 24)
                        .position(point(level, r, c))
                        .animation(.snappy, value: level)
                }
                if let n = nowLevel {
                    Capsule().fill(Color.white.opacity(0.85))
                        .frame(width: 4, height: 18)
                        .rotationEffect(.degrees(angle(n) + 90))
                        .position(point(n, r, c))
                }
            }
            .frame(width: size, height: size)
        }
    }

    private func fraction(_ level: Double) -> Double { max(0, min(1, (level + 100) / 200)) }
    private func angle(_ level: Double) -> Double { 135 + fraction(level) * sweep }
    private func point(_ level: Double, _ r: CGFloat, _ c: CGPoint) -> CGPoint {
        let a = angle(level) * .pi / 180
        return CGPoint(x: c.x + r * CGFloat(cos(a)), y: c.y + r * CGFloat(sin(a)))
    }
}

/// Colder (blue, down arrow) / Hotter (red, up arrow). `symbol` "minus"/"plus" only names the
/// button for the UI tests (dial.minus / dial.plus).
struct DialButton: View {
    let symbol: String
    let enabled: Bool
    let action: () -> Void
    var body: some View {
        let _ = PerfProbe.render("DialButton")
        let hotter = symbol == "plus"
        let tint = hotter ? Theme.hotter : Theme.colder
        Label(hotter ? "Hotter" : "Colder", systemImage: hotter ? "arrow.up" : "arrow.down")
            .font(.title3.weight(.bold))
            .foregroundStyle(.white)
            .frame(maxWidth: .infinity, minHeight: 60)
            .background(tint, in: RoundedRectangle(cornerRadius: 18))
            .rapidTap(enabled: enabled, action)
            .opacity(enabled ? 1 : 0.4)
        .accessibilityLabel(hotter ? "Hotter" : "Colder")
        .accessibilityIdentifier("dial.\(symbol)")
    }
}

struct MiniStat: View {
    let title: String
    let value: String
    let sub: String
    var tint: Color = .primary
    var body: some View {
        let _ = PerfProbe.render("MiniStat")
        VStack(spacing: 2) {
            Text(title.uppercased()).font(.caption2).foregroundStyle(.secondary)
            Text(value).font(.title3.weight(.semibold)).monospacedDigit().foregroundStyle(tint)
            Text(sub).font(.caption2).foregroundStyle(.secondary).lineLimit(1)
        }
        .frame(maxWidth: .infinity)
        .padding(.vertical, 10)
        .background(Color.white.opacity(0.06), in: RoundedRectangle(cornerRadius: 14))
    }
}

struct SessionCard: View {
    @Environment(AppModel.self) private var model
    var body: some View {
        let _ = PerfProbe.render("SessionCard")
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
                .accessibilityIdentifier("session.awake")
                Button(role: .destructive) {
                    Task { await model.endSession() }
                } label: {
                    Text("End session (no morning light)").frame(maxWidth: .infinity)
                }
                .buttonStyle(.bordered)
                .accessibilityIdentifier("session.end")
            } else {
                Button {
                    Task { await model.bedtime() }
                } label: {
                    Label("Going to sleep", systemImage: "moon.zzz.fill")
                        .frame(maxWidth: .infinity, minHeight: 48)
                }
                .buttonStyle(.borderedProminent)
                .accessibilityIdentifier("session.sleep")
                Text("Starts your bedtime curve, the Watch's heart rate and the nightstand sensors. "
                     + "Leave the phone on its charger by the bed.")
                    .font(.caption).foregroundStyle(.secondary)
            }
            NightstandLine()
        }
        .disabled(model.busy == "bedtime" || model.busy == "wake" || model.busy == "end")
    }
}

/// What the nightstand phone has heard tonight (labels only; nothing is recorded).
struct NightstandLine: View {
    private var mon: NightstandMonitor { NightstandMonitor.shared }
    var body: some View {
        let _ = PerfProbe.render("NightstandLine")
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
