import SwiftUI

// The Bed tab's cards that are not the hero or the temperature control: the offline card and
// the alarm (both take the top over), the morning light, tonight's session, a small stat tile.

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

/// The alarm, from the smart window's start (lights rising) until an hour after it: Snooze,
/// I'm awake, Lights off, Alarm off. Takes the top of the Bed tab. One line under the buttons
/// says where the last tap is ("Sending…" → "Sent" → "Bed applied ✓").
struct SnoozeCard: View {
    @Environment(AppModel.self) private var model
    /// nil while the lights come up before the alarm time (the box calls it ringing only then).
    let alert: WakeAlert?

    var body: some View {
        let _ = PerfProbe.render("SnoozeCard")
        let mins: Int = alert?.snoozeMin ?? 9
        let ringing: Bool = alert?.ringing == true
        let last: (name: String, phase: SendPhase)? = model.latest(["snooze", "wake", "lights", "alarm-off"])
        let lightsOff: Bool = model.lightsOffAt != nil
        Card {
            HStack {
                Text(title(ringing: ringing)).font(.headline).lineLimit(1).minimumScaleFactor(0.8)
                Spacer()
                if let n = alert?.snoozeCount, n > 0 {
                    Text("snoozed \(n)×").font(.caption).foregroundStyle(.secondary)
                }
            }
            HStack(spacing: 10) {
                Button {
                    Task { await model.snooze(minutes: mins) }
                } label: {
                    Text(snoozeLabel(mins)).frame(maxWidth: .infinity, minHeight: 56)
                }
                .buttonStyle(.bordered)
                .disabled(model.phase("snooze").inFlight)
                .accessibilityIdentifier("alarm.snooze")
                Button {
                    Task { await model.wakeUp() }
                } label: {
                    Text(model.phase("wake").inFlight ? "Ending the night…" : "I'm awake")
                        .frame(maxWidth: .infinity, minHeight: 56)
                }
                .buttonStyle(.borderedProminent)
                .disabled(model.phase("wake").inFlight)
                .accessibilityIdentifier("alarm.awake")
            }
            HStack(spacing: 10) {
                Button {
                    Task { await model.lightsOff() }
                } label: {
                    Label(lightsOff ? "Lights are off" : "Lights off", systemImage: "lightbulb.slash")
                        .frame(maxWidth: .infinity, minHeight: 44)
                }
                .buttonStyle(.bordered)
                .disabled(lightsOff || model.phase("lights").inFlight)
                .accessibilityIdentifier("alarm.lightsOff")
                Button {
                    Task { await model.alarmOff() }
                } label: {
                    Label("Alarm off", systemImage: "alarm.waves.left.and.right")
                        .frame(maxWidth: .infinity, minHeight: 44)
                }
                .buttonStyle(.bordered)
                .disabled(model.phase("alarm-off").inFlight)
                .accessibilityIdentifier("alarm.off")
            }
            SendStateLine(phase: last?.phase ?? .idle, retry: { retry(last?.name, mins) })
            Text("Snooze quiets the bed, the lights and your phone, then wakes you again. Alarm off stops it all and keeps the lights off; you stay in bed. I'm awake ends the night and starts your morning light.")
                .font(.caption).foregroundStyle(.secondary)
        }
    }

    private func title(ringing: Bool) -> String {
        if let u = alert?.snoozedUntil, let d = AlarmNotifications.parse(u) {
            return "Snoozed until \(d.formatted(date: .omitted, time: .shortened))"
        }
        return ringing ? "Time to get up" : "Your alarm is waking you"
    }

    private func snoozeLabel(_ mins: Int) -> String {
        if model.phase("snooze").inFlight { return "Snoozing…" }
        return alert?.snoozedUntil != nil ? "Snooze again" : "Snooze \(mins) min"
    }

    private func retry(_ name: String?, _ mins: Int) {
        switch name {
        case "snooze": Task { await model.snooze(minutes: mins) }
        case "wake": Task { await model.wakeUp() }
        case "lights": Task { await model.lightsOff() }
        case "alarm-off": Task { await model.alarmOff() }
        default: break
        }
    }
}

/// After "I'm awake": the morning light dose is on -- one tap turns it off. A compact row under
/// the temperature control (nothing above it moves when it comes or goes).
struct MorningLightRow: View {
    @Environment(AppModel.self) private var model

    var body: some View {
        let _ = PerfProbe.render("MorningLightRow")
        Card {
            HStack(spacing: 10) {
                Label("Your morning light is on", systemImage: "sun.max.fill")
                    .font(.subheadline.weight(.semibold))
                    .lineLimit(1).minimumScaleFactor(0.8)
                Spacer(minLength: 6)
                Button {
                    Task { await model.lightsOff() }
                } label: {
                    Label("Lights off", systemImage: "lightbulb.slash").frame(minHeight: 36)
                }
                .buttonStyle(.bordered)
                .disabled(model.phase("lights").inFlight)
                .accessibilityIdentifier("morning.lightsOff")
            }
            SendStateLine(phase: model.phase("lights"),
                          idle: "Bright light now helps set your body clock for tonight.",
                          retry: { Task { await model.lightsOff() } })
        }
    }

    /// The light is on: within 45 min of "I'm awake" and not switched off since.
    static func shows(wokeAt: Date?, lightsOffAt: Date?, now: Date) -> Bool {
        guard AlarmWindow.morningLightOn(wokeAt: wokeAt, now: now) else { return false }
        guard let off = lightsOffAt else { return true }
        return off < (wokeAt ?? .distantPast)
    }
}

/// Tonight's session: Going to sleep, or (while a night runs) I'm awake / End session.
struct SessionCard: View {
    @Environment(AppModel.self) private var model

    var body: some View {
        let _ = PerfProbe.render("SessionCard")
        let running: Bool = model.status?.isSessionRunning ?? false
        let last: (name: String, phase: SendPhase)? = model.latest(["bedtime", "wake", "end"])
        Card {
            if running {
                Button {
                    Task { await model.wakeUp() }
                } label: {
                    Label(model.phase("wake").inFlight ? "Ending the night…" : "I'm awake",
                          systemImage: "sun.max.fill")
                        .frame(maxWidth: .infinity, minHeight: 52)
                }
                .buttonStyle(.borderedProminent)
                .disabled(model.phase("wake").inFlight)
                .accessibilityIdentifier("session.awake")
                Button(role: .destructive) {
                    Task { await model.endSession() }
                } label: {
                    Text("End session (no morning light)").frame(maxWidth: .infinity, minHeight: 44)
                }
                .buttonStyle(.bordered)
                .disabled(model.phase("end").inFlight)
                .accessibilityIdentifier("session.end")
            } else {
                Button {
                    Task { await model.bedtime() }
                } label: {
                    Label(model.phase("bedtime").inFlight ? "Starting your night…" : "Going to sleep",
                          systemImage: "moon.zzz.fill")
                        .frame(maxWidth: .infinity, minHeight: 52)
                }
                .buttonStyle(.borderedProminent)
                .disabled(model.phase("bedtime").inFlight)
                .accessibilityIdentifier("session.sleep")
                Text("Starts your bedtime curve, the Watch's heart rate and the nightstand sensors. "
                     + "Leave the phone on its charger by the bed.")
                    .font(.caption).foregroundStyle(.secondary)
            }
            SendStateLine(phase: last?.phase ?? .idle, retry: { retry(last?.name) })
            NightstandLine()
        }
    }

    private func retry(_ name: String?) {
        switch name {
        case "bedtime": Task { await model.bedtime() }
        case "wake": Task { await model.wakeUp() }
        case "end": Task { await model.endSession() }
        default: break
        }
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
                 + " · pickups \(c["pickup"] ?? 0)" + (mon.sonarOn ? " · sonar breathing (standing in for the Watch)" : ""))
                .font(.caption2).foregroundStyle(.secondary)
        } else if let e = mon.error {
            Text(e).font(.caption2).foregroundStyle(.orange)
        }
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

/// Preheat or pre-cool before you get in (Shared/BedPrep.swift).
struct BedPrepCard: View {
    @Environment(AppModel.self) private var model

    var body: some View {
        let _ = PerfProbe.render("BedPrepCard")
        let info: BedPrepInfo? = model.status?.bedPrep
        let phase: SendPhase = model.phase("prep")
        let line: String? = BedPrep.line(info, clock: { (d: Date) -> String in
            d.formatted(date: .omitted, time: .shortened)
        })
        Card {
            SectionLabel(text: "Before you get in")
            HStack(spacing: 10) {
                button(BedPrep.warm, tint: Theme.hotter, id: "bed.prep.warm")
                button(BedPrep.cool, tint: Theme.colder, id: "bed.prep.cool")
            }
            if let line {
                HStack(spacing: 8) {
                    Text(line).font(.subheadline)
                    Spacer(minLength: 4)
                    Button("Stop") { Task { await model.setPrep(nil) } }
                        .buttonStyle(.bordered)
                        .disabled(phase.inFlight)
                        .accessibilityIdentifier("bed.prep.stop")
                }
            }
            if phase.isFailed {
                Text(BedPrep.failed).font(.footnote).foregroundStyle(.orange)
            } else if phase.inFlight {
                Text(SendLine.text(phase)).font(.footnote).foregroundStyle(.secondary)
            }
            Text(BedPrep.footnote).font(.caption2).foregroundStyle(.secondary)
        }
    }

    private func button(_ dial: Int, tint: Color, id: String) -> some View {
        Button {
            Task { await model.setPrep(dial) }
        } label: {
            Text(BedPrep.title(dial))
                .font(.headline)
                .lineLimit(1)
                .minimumScaleFactor(0.7)
                .frame(maxWidth: .infinity, minHeight: 48)
        }
        .buttonStyle(.borderedProminent)
        .tint(tint)
        .disabled(model.phase("prep").inFlight)
        .accessibilityIdentifier(id)
    }
}
