import SwiftUI
import UserNotifications
import WatchConnectivity

// Home's coaching cards: connection, bed alerts, setup, the morning check-in and last night,
// the evening's wind-down, and the alarm with its sleep math.

// MARK: - connection

/// Home · Away · Offline, and how fresh the numbers are.
struct ConnectionPill: View {
    @Environment(AppModel.self) private var model
    var body: some View {
        let _ = PerfProbe.render("ConnectionPill")
        TimelineView(.periodic(from: .now, by: 15)) { tl in
            let info = state
            let text = info.text
            let color = info.color
            let icon = info.icon
            HStack(spacing: 4) {
                Image(systemName: icon)
                Text(text)
                if let t = model.lastUpdated, tl.date.timeIntervalSince(t) > 30 {
                    Text("· \(Self.ago(t, tl.date))").foregroundStyle(.secondary)
                }
            }
            .font(.caption2.weight(.semibold))
            .foregroundStyle(color)
            .padding(.horizontal, 8).padding(.vertical, 4)
            .background(color.opacity(0.14), in: Capsule())
            .accessibilityLabel("\(text)")
        }
    }

    private var state: (text: String, color: Color, icon: String) {
        if model.boxUnreachable { return ("Offline", .orange, "wifi.slash") }
        switch model.place {
        case .away: return ("Away", Theme.mid, "airplane")
        case .home: return ("Home", Theme.good, "house.fill")
        case .unknown: return ("Connected", Theme.good, "dot.radiowaves.left.and.right")
        }
    }

    static func ago(_ t: Date, _ now: Date) -> String {
        let s = Int(now.timeIntervalSince(t))
        if s < 60 { return "\(s) s ago" }
        if s < 3600 { return "\(s / 60) min ago" }
        return "\(s / 3600) h ago"
    }
}

// MARK: - alerts

struct AlertsBanner: View {
    @Environment(AppModel.self) private var model
    var body: some View {
        let _ = PerfProbe.render("AlertsBanner")
        ForEach(model.alerts) { a in
            Label(a.text.replacingOccurrences(of: "Bed alert: ", with: ""),
                  systemImage: "exclamationmark.octagon.fill")
                .font(.footnote.weight(.medium))
                .foregroundStyle(.white)
                .padding(12)
                .frame(maxWidth: .infinity, alignment: .leading)
                .background(Color.red.opacity(0.35), in: RoundedRectangle(cornerRadius: 14))
        }
    }
}

// MARK: - setup

/// Until everything that makes the system work is switched on (hide it any time).
struct SetupChecklist: View {
    @Environment(AppModel.self) private var model
    @AppStorage("setup.hidden") private var hidden = false
    @State private var notifications: Bool?
    @State private var eight = EightModel.shared

    private struct Item: Identifiable {
        let id: String
        let title: String
        let done: Bool
        let action: (() -> Void)?
    }

    private var items: [Item] {
        let watch = WCSession.isSupported() && WCSession.default.isPaired
            && WCSession.default.isWatchAppInstalled
        return [
            Item(id: "health", title: "Apple Health connected", done: HealthSync.shared.lastSync != nil) {
                Task {
                    try? await HealthSync.shared.requestAuthorization()
                    HealthSync.shared.enableBackgroundDelivery()
                    _ = await HealthSync.shared.sync()
                }
            },
            Item(id: "notify", title: "Alarm notifications allowed", done: notifications ?? false) {
                Task {
                    notifications = await AlarmNotifications.shared.requestPermission()
                }
            },
            Item(id: "watch", title: "SleepCtl on your Apple Watch", done: watch) {
                WatchBridge.shared.pushConfig()
            },
            Item(id: "alarm", title: "An alarm set", done: model.status?.wake?.wakeTime != nil, action: nil),
            Item(id: "eight", title: "Eight Sleep backup sign-in (Settings)", done: eight.signedIn, action: nil),
        ]
    }

    var body: some View {
        let _ = PerfProbe.render("SetupChecklist")
        let list = items
        let done = list.filter(\.done).count
        if !hidden && done < list.count && model.status != nil {
            Card {
                HStack {
                    SectionLabel(text: "Set up · \(done) of \(list.count)")
                    Spacer()
                    Button("Hide") { hidden = true }.font(.caption).foregroundStyle(.secondary)
                }
                ProgressView(value: Double(done), total: Double(list.count)).tint(Theme.good)
                ForEach(list) { i in
                    HStack {
                        Image(systemName: i.done ? "checkmark.circle.fill" : "circle")
                            .foregroundStyle(i.done ? Theme.good : .secondary)
                        Text(i.title).font(.subheadline)
                            .foregroundStyle(i.done ? .secondary : .primary)
                        Spacer()
                        if !i.done, let a = i.action {
                            Button("Turn on", action: a).font(.caption).buttonStyle(.bordered)
                                .accessibilityIdentifier("setup.turnon.\(i.id)")
                        }
                    }
                }
            }
            .task {
                let s = await UNUserNotificationCenter.current().notificationSettings()
                notifications = s.authorizationStatus == .authorized
                    || s.authorizationStatus == .provisional
            }
        }
    }
}

// MARK: - morning

/// The morning check-in: everything the box's learners read (wake tuning, the thermal wake
/// ramp, felt-vs-measured, the ML reward and its confounders). Only "rested" is required.
struct CheckinCard: View {
    @Environment(AppModel.self) private var model
    @State private var rested: Int?
    @State private var groggy: Double?
    @State private var wakes: Int?
    @State private var onset: String?
    @State private var factors: Set<String> = []
    @State private var saved = false

    private let chips: [(String, String)] = [("stress", "Stress"), ("late_work", "Worked late"),
                                             ("alcohol", "Alcohol"), ("caffeine", "Late caffeine"),
                                             ("illness", "Unwell"), ("travel", "Travel")]

    var body: some View {
        let _ = PerfProbe.render("CheckinCard")
        if model.checkinDue || saved {
            Card {
                SectionLabel(text: "Morning check-in")
                if saved {
                    Label("Saved. Your bed learns from every answer.", systemImage: "checkmark.circle.fill")
                        .font(.subheadline).foregroundStyle(Theme.good)
                } else {
                    Text("How rested do you feel?").font(.headline)
                    HStack(spacing: 8) {
                        ForEach(1...5, id: \.self) { n in
                            choice(["😫", "🥱", "😐", "🙂", "😄"][n - 1] + "\n\(n)", selected: rested == n,
                                   id: "checkin.rested.\(n)") {
                                rested = n
                            }
                        }
                    }
                    question("Groggy on waking?")
                    HStack(spacing: 8) {
                        ForEach([("Clear", 1.0), ("A bit", 4.0), ("Very", 8.0)], id: \.0) { o in
                            choice(o.0, selected: groggy == o.1, id: "checkin.groggy.\(o.0)") { groggy = o.1 }
                        }
                    }
                    question("Wake-ups you remember")
                    HStack(spacing: 8) {
                        ForEach(0...3, id: \.self) { n in
                            choice(n == 3 ? "3+" : "\(n)", selected: wakes == n, id: "checkin.wakes.\(n)") { wakes = n }
                        }
                    }
                    question("Fell asleep")
                    HStack(spacing: 8) {
                        ForEach([("Quickly", "quick"), ("Normally", "normal"), ("Slowly", "slow")], id: \.1) { o in
                            choice(o.0, selected: onset == o.1, id: "checkin.onset.\(o.1)") { onset = o.1 }
                        }
                    }
                    question("Anything unusual yesterday?")
                    LazyVGrid(columns: [GridItem(.flexible()), GridItem(.flexible()), GridItem(.flexible())],
                              spacing: 8) {
                        ForEach(chips, id: \.0) { c in
                            choice(c.1, selected: factors.contains(c.0), id: "checkin.factor.\(c.0)") {
                                if factors.contains(c.0) { factors.remove(c.0) } else { factors.insert(c.0) }
                            }
                        }
                    }
                    Button {
                        guard let r = rested else { return }
                        Task {
                            // the chip set is sent only if one was touched: an untouched set
                            // must not clear what the web card already recorded
                            let f: [String: Bool]? = factors.isEmpty ? nil
                                : Dictionary(uniqueKeysWithValues: chips.map { ($0.0, factors.contains($0.0)) })
                            await model.submitCheckin(rested: r, grogginess: groggy, awakenings: wakes,
                                                      onset: onset, factors: f)
                            if model.error == nil { saved = true }
                        }
                    } label: {
                        Text("Save").frame(maxWidth: .infinity, minHeight: 44)
                    }
                    .buttonStyle(.borderedProminent).tint(Theme.mid)
                    .disabled(rested == nil || model.busy != nil)
                    .accessibilityIdentifier("checkin.save")
                    .sensoryFeedback(.success, trigger: saved)
                    Text("Only \"rested\" is needed. The rest teaches the alarm and the bed what works for you.")
                        .font(.caption2).foregroundStyle(.secondary)
                }
            }
        }
    }

    private func question(_ t: String) -> some View {
        Text(t).font(.subheadline.weight(.medium)).padding(.top, 2)
    }

    private func choice(_ label: String, selected: Bool, id: String,
                        _ action: @escaping () -> Void) -> some View {
        Button(action: action) {
            Text(label)
                .font(.footnote.weight(selected ? .semibold : .regular))
                .multilineTextAlignment(.center)
                .frame(maxWidth: .infinity, minHeight: 40)
                .background(selected ? Theme.mid.opacity(0.35) : Color.white.opacity(0.06),
                            in: RoundedRectangle(cornerRadius: 10))
                .overlay(RoundedRectangle(cornerRadius: 10).stroke(selected ? Theme.mid : .clear))
        }
        .buttonStyle(.plain)
        .sensoryFeedback(.selection, trigger: selected)
        .accessibilityIdentifier(id)
        .accessibilityAddTraits(selected ? .isSelected : [])
    }
}

/// The readiness score as a ring.
struct ReadinessRing: View {
    let score: Double
    let call: String
    var body: some View {
        let _ = PerfProbe.render("ReadinessRing")
        let color: Color = call == "Ready" ? Theme.good : call == "Easy day" ? .orange : Theme.mid
        ZStack {
            Circle().stroke(Color.white.opacity(0.08), lineWidth: 9)
            Circle().trim(from: 0, to: max(0.02, min(1, score / 100)))
                .stroke(color, style: StrokeStyle(lineWidth: 9, lineCap: .round))
                .rotationEffect(.degrees(-90))
            Text("\(Int(score))").font(.title2.bold().monospacedDigit())
        }
        .frame(width: 72, height: 72)
        .accessibilityLabel("Readiness \(Int(score)), \(call)")
    }
}

/// Last night against your usual, with the way into the night's detail.
struct LastNightCard: View {
    @Environment(AppModel.self) private var model

    var body: some View {
        let _ = PerfProbe.render("LastNightCard")
        let ns = model.recentNights
        let last = ns.filter { $0.date != nil }.max { ($0.date ?? "") < ($1.date ?? "") }
        if let n = last, let total = n.totalSleepMin {
            NavigationLink {
                NightDetailView(night: n)
            } label: {
                Card {
                    HStack {
                        SectionLabel(text: "Last night")
                        Spacer()
                        Image(systemName: "chevron.right").font(.caption).foregroundStyle(.secondary)
                    }
                    HStack(alignment: .firstTextBaseline) {
                        Text(String(format: "%.1f h", total / 60)).font(.title.bold())
                        if let v = Trends.versusUsual(ns, \.totalSleepMin) {
                            Delta(diff: (v.last - v.usual) / 60, format: "%+.1f h vs usual", higherIsBetter: true)
                        }
                    }
                    HStack(spacing: 10) {
                        MiniStat(title: "Deep", value: mins(n.deepMin), sub: usual(ns, \.deepMin))
                        MiniStat(title: "REM", value: mins(n.remMin), sub: usual(ns, \.remMin))
                        MiniStat(title: "Wake-ups", value: n.wakeEvents.map { "\(Int($0))" } ?? "--",
                                 sub: usual(ns, \.wakeEvents, unit: ""))
                    }
                }
            }
            .buttonStyle(.plain)
            .accessibilityIdentifier("home.lastNight")
        }
    }

    private func mins(_ m: Double?) -> String { m.map { "\(Int($0.rounded())) min" } ?? "--" }

    private func usual(_ ns: [NightBrief], _ k: KeyPath<NightBrief, Double?>, unit: String = " min") -> String {
        guard let v = Trends.versusUsual(ns, k) else { return " " }
        return "usual \(Int(v.usual.rounded()))\(unit)"
    }
}

/// "+0.4 h vs usual" in green or orange.
struct Delta: View {
    let diff: Double
    let format: String
    let higherIsBetter: Bool
    var body: some View {
        let _ = PerfProbe.render("Delta")
        let good = (diff >= 0) == higherIsBetter
        Text(String(format: format, diff))
            .font(.caption.weight(.semibold))
            .foregroundStyle(abs(diff) < 0.05 ? .secondary : (good ? Theme.good : .orange))
    }
}

// MARK: - evening

/// The evening's checklist: what the box can see is ticked for you, the rest you tick.
struct WindDownCard: View {
    @Environment(AppModel.self) private var model
    @State private var ticked: Set<String> = []

    private var dayKey: String {
        let f = DateFormatter()
        f.dateFormat = "yyyy-MM-dd"
        // the evening belongs to the day it started on, also after midnight
        return "winddown." + f.string(from: Date().addingTimeInterval(-6 * 3600))
    }

    var body: some View {
        let _ = PerfProbe.render("WindDownCard")
        let items = WindDown.items(today: model.today, alarmSet: model.status?.wake?.wakeTime != nil,
                                   now: Date())
        let done = items.filter { $0.auto ?? ticked.contains($0.id) }.count
        Card {
            HStack {
                SectionLabel(text: "Wind down")
                Spacer()
                Text("\(done)/\(items.count)").font(.caption.monospacedDigit()).foregroundStyle(.secondary)
            }
            ForEach(items) { i in
                let isDone = i.auto ?? ticked.contains(i.id)
                Button {
                    guard i.auto == nil else { return }
                    if ticked.contains(i.id) { ticked.remove(i.id) } else { ticked.insert(i.id) }
                    UserDefaults.standard.set(Array(ticked), forKey: dayKey)
                } label: {
                    HStack(alignment: .firstTextBaseline) {
                        Image(systemName: isDone ? "checkmark.circle.fill" : "circle")
                            .foregroundStyle(isDone ? Theme.good : .secondary)
                        VStack(alignment: .leading, spacing: 1) {
                            Text(i.title).font(.subheadline)
                            if let d = i.detail {
                                Text(d).font(.caption2).foregroundStyle(isDone ? Color.secondary : Color.orange)
                            }
                        }
                        Spacer()
                    }
                    .contentShape(Rectangle())
                }
                .buttonStyle(.plain)
                .sensoryFeedback(.selection, trigger: isDone)
                .accessibilityIdentifier("winddown.\(i.id)")
            }
            NavigationLink {
                BreatheView()
            } label: {
                Label("Breathe for 5 minutes", systemImage: "wind").font(.subheadline)
            }
        }
        .onAppear {
            ticked = Set(UserDefaults.standard.stringArray(forKey: dayKey) ?? [])
        }
    }
}

// MARK: - alarm

struct AlarmCard: View {
    @Environment(AppModel.self) private var model
    @State private var editing = false

    var body: some View {
        let _ = PerfProbe.render("AlarmCard")
        let s = model.status
        let w = s?.wake
        Button { editing = true } label: {
            Card {
                HStack {
                    SectionLabel(text: "Alarm")
                    Spacer()
                    Text("Edit").font(.caption).foregroundStyle(Theme.mid)
                }
                HStack(alignment: .firstTextBaseline) {
                    Text(Fmt.clock(w?.wakeTime)).font(.title.weight(.semibold))
                    Spacer()
                    if let win = w?.windowMin, win > 0 {
                        Text("smart window \(win) min").font(.caption).foregroundStyle(.secondary)
                    }
                }
                TimelineView(.periodic(from: .now, by: 60)) { tl in
                    if let m = SleepWindow.opportunityMin(alarm: s?.wakeDate(now: tl.date), now: tl.date) {
                        let enough = m >= 7 * 60 + 30
                        Label(s?.isSessionRunning ?? false
                              ? "\(DayContext.span(m)) until your alarm"
                              : "\(DayContext.span(m)) of sleep if you're in bed now",
                              systemImage: enough ? "bed.double.fill" : "exclamationmark.circle")
                            .font(.footnote)
                            .foregroundStyle(enough ? Color.secondary : Color.orange)
                    }
                }
                if let p = w?.vibrationPower {
                    Text(p == 0 ? "No vibration (warm-up only)" : "Vibration \(p)%")
                        .font(.caption).foregroundStyle(.secondary)
                }
            }
        }
        .buttonStyle(.plain)
        .accessibilityIdentifier("home.alarmCard")
        .sheet(isPresented: $editing) {
            AlarmEditor().presentationDetents([.medium, .large])
        }
    }
}

struct AlarmEditor: View {
    @Environment(AppModel.self) private var model
    @Environment(\.dismiss) private var dismiss
    @State private var time = Calendar.current.date(bySettingHour: 7, minute: 0, second: 0, of: Date()) ?? Date()
    @State private var window = 30
    @State private var vibration = 50

    var body: some View {
        let _ = PerfProbe.render("AlarmEditor")
        NavigationStack {
            Form {
                DatePicker("Wake at", selection: $time, displayedComponents: .hourAndMinute)
                    .datePickerStyle(.wheel)
                Picker("Smart window", selection: $window) {
                    ForEach([0, 10, 20, 30, 45, 60], id: \.self) { w in Text(w == 0 ? "Auto" : "\(w) min").tag(w) }
                }
                Picker("Vibration", selection: $vibration) {
                    Text("Off").tag(0)
                    Text("Low").tag(20)
                    Text("Medium").tag(50)
                    Text("High").tag(100)
                }
                Section {
                    let c = Calendar.current.dateComponents([.hour, .minute], from: time)
                    let alarm = DayContext.morning(String(format: "%02d:%02d", c.hour ?? 7, c.minute ?? 0), now: Date())
                    if let m = SleepWindow.opportunityMin(alarm: alarm, now: Date()) {
                        Text("\(DayContext.span(m)) from now").foregroundStyle(.secondary)
                    }
                }
                if model.status?.wake != nil {
                    Button("Clear alarm", role: .destructive) {
                        Task { await model.clearWake(); dismiss() }
                    }
                }
            }
            .nightBackground()
            .navigationTitle("Alarm")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .cancellationAction) { Button("Cancel") { dismiss() } }
                ToolbarItem(placement: .confirmationAction) {
                    Button("Set") {
                        let c = Calendar.current.dateComponents([.hour, .minute], from: time)
                        let hhmm = String(format: "%02d:%02d", c.hour ?? 7, c.minute ?? 0)
                        Task {
                            await model.setWake(time: hhmm, windowMin: window == 0 ? nil : window,
                                                vibrationPower: vibration)
                            dismiss()
                        }
                    }
                    .bold()
                }
            }
            .onAppear {
                if let w = model.status?.wake {
                    if let d = model.status?.wakeDate() { time = d }
                    window = w.windowMin ?? 30
                    vibration = w.vibrationPower ?? 50
                }
            }
        }
    }
}
