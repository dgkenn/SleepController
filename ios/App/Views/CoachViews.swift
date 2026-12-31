import Observation
import SwiftUI
import UserNotifications
import WatchConnectivity

// The Bed tab's coaching pieces: the connection pill, setup, the morning check-in, the
// evening's wind-down, and the alarm editor. Each opens from a row or a button on Bed.

// MARK: - connection

/// One pill for the connection: Home · Away · Connected · Offline · Not answering, and how
/// fresh the numbers are once they are over 30 s old. Amber at worst, never a red banner; a
/// single dropped poll changes nothing here.
struct ConnectionPill: View {
    @Environment(AppModel.self) private var model
    var body: some View {
        let _ = PerfProbe.render("ConnectionPill")
        Ticking { (tl: Tick) in
            let link: BedLink = ConnectionStatus.link(unreachable: model.boxUnreachable,
                                                      failing: model.pollTrouble, place: model.place)
            let text: String = ConnectionStatus.label(link)
            let color: Color = Self.color(link)
            let age: String? = ConnectionStatus.freshness(lastUpdated: model.lastUpdated, now: tl.date)
            HStack(spacing: 4) {
                Image(systemName: Self.icon(link))
                Text(text)
                if let a = age {
                    Text("· \(a)").foregroundStyle(.secondary)
                }
            }
            .font(.caption2.weight(.semibold))
            .monospacedDigit()
            .foregroundStyle(color)
            .padding(.horizontal, 8).padding(.vertical, 4)
            .background(color.opacity(0.14), in: Capsule())
            .accessibilityElement(children: .ignore)
            .accessibilityLabel(age == nil ? text : "\(text), updated \(age ?? "")")
            .accessibilityIdentifier("bed.connection")
        }
    }

    static func color(_ l: BedLink) -> Color {
        switch l {
        case .home, .connected: return Theme.good
        case .away: return Theme.mid
        case .offline, .trouble: return Color.orange
        }
    }

    static func icon(_ l: BedLink) -> String {
        switch l {
        case .home: return "house.fill"
        case .away: return "airplane"
        case .connected: return "dot.radiowaves.left.and.right"
        case .offline: return "wifi.slash"
        case .trouble: return "exclamationmark.circle"
        }
    }
}

// MARK: - setup

/// What makes the system work, and whether each is switched on. Read by the Bed tab's "More"
/// row ("Finish setting up · 3 of 5") and by the setup screen. Reading the notification
/// setting never asks for permission.
@MainActor
@Observable
final class SetupProgress {
    static let shared = SetupProgress()
    var notifications: Bool?
    private init() {}

    struct Item: Identifiable {
        let id: String
        let title: String
        let done: Bool
        /// Has a "Turn on" button (the others are done elsewhere).
        let canTurnOn: Bool
    }

    func items(alarmSet: Bool, eightSignedIn: Bool) -> [Item] {
        let watch: Bool = WCSession.isSupported() && WCSession.default.isPaired
            && WCSession.default.isWatchAppInstalled
        return [
            Item(id: "health", title: "Apple Health connected",
                 done: HealthSync.shared.lastSync != nil, canTurnOn: true),
            Item(id: "notify", title: "Alarm notifications allowed",
                 done: notifications ?? false, canTurnOn: true),
            Item(id: "watch", title: "SleepCtl on your Apple Watch", done: watch, canTurnOn: true),
            Item(id: "alarm", title: "An alarm set", done: alarmSet, canTurnOn: false),
            Item(id: "eight", title: "Eight Sleep backup sign-in (Settings)", done: eightSignedIn,
                 canTurnOn: false),
        ]
    }

    func refresh() async {
        let s = await UNUserNotificationCenter.current().notificationSettings()
        notifications = s.authorizationStatus == .authorized
            || s.authorizationStatus == .provisional
    }
}

/// Until everything that makes the system work is switched on (hide it any time). Opened from
/// the Bed tab's "More" list. Permissions are asked for only by a "Turn on" tap.
struct SetupChecklist: View {
    @Environment(AppModel.self) private var model
    @AppStorage("setup.hidden") private var hidden = false
    @State private var setup = SetupProgress.shared
    @State private var eight = EightModel.shared

    var body: some View {
        let _ = PerfProbe.render("SetupChecklist")
        let list: [SetupProgress.Item] = setup.items(alarmSet: model.status?.wake?.wakeTime != nil,
                                                    eightSignedIn: eight.signedIn)
        let done: Int = list.filter { (i: SetupProgress.Item) -> Bool in i.done }.count
        Card {
            HStack {
                SectionLabel(text: "Set up · \(done) of \(list.count)")
                Spacer()
                if !hidden && done < list.count {
                    Button("Hide") { hidden = true }.font(.caption).foregroundStyle(.secondary)
                }
            }
            ProgressView(value: Double(done), total: Double(max(list.count, 1))).tint(Theme.good)
            ForEach(list) { (i: SetupProgress.Item) in
                HStack {
                    Image(systemName: i.done ? "checkmark.circle.fill" : "circle")
                        .foregroundStyle(i.done ? Theme.good : Color.secondary)
                    Text(i.title).font(.subheadline)
                        .foregroundStyle(i.done ? Color.secondary : Color.primary)
                    Spacer()
                    if !i.done && i.canTurnOn {
                        Button("Turn on") { turnOn(i.id) }.font(.caption).buttonStyle(.bordered)
                            .accessibilityIdentifier("setup.turnon.\(i.id)")
                    }
                }
                .frame(minHeight: 34)
            }
            if hidden {
                Text("Hidden from the Bed tab. Settings can show it again.")
                    .font(.caption).foregroundStyle(.secondary)
            }
        }
        .task { await setup.refresh() }
    }

    private func turnOn(_ id: String) {
        switch id {
        case "health":
            Task {
                try? await HealthSync.shared.requestAuthorization()
                HealthSync.shared.enableBackgroundDelivery()
                _ = await HealthSync.shared.sync()
            }
        case "notify":
            Task {
                setup.notifications = await AlarmNotifications.shared.requestPermission()
            }
        case "watch":
            WatchBridge.shared.pushConfig()
        default:
            break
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
    /// "How was the bed?": the answer tapped here, and whether it was already answered
    /// elsewhere (then it is not asked).
    @State private var bedWord: String?
    @State private var bedAnswered = false
    /// On its own screen (opened from the Bed tab): says so when nothing is due.
    var standalone = false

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
                    if !bedAnswered { bedQuestion }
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
                            if !model.phase("checkin").isFailed { saved = true }
                        }
                    } label: {
                        Text("Save").frame(maxWidth: .infinity, minHeight: 44)
                    }
                    .buttonStyle(.borderedProminent).tint(Theme.mid)
                    .disabled(rested == nil || model.phase("checkin").inFlight)
                    .accessibilityIdentifier("checkin.save")
                    .sensoryFeedback(.success, trigger: saved)
                    SendStateLine(phase: model.phase("checkin"))
                    Text("Only \"rested\" is needed. The rest teaches the alarm and the bed what works for you.")
                        .font(.caption2).foregroundStyle(.secondary)
                }
            }
            .task {
                if bedWord == nil { bedAnswered = await model.comfortAnswered() }
            }
        } else if standalone {
            Card {
                SectionLabel(text: "Morning check-in")
                Text("Nothing to check in right now. It opens each morning after a night in bed.")
                    .font(.subheadline).foregroundStyle(.secondary)
            }
        }
    }

    /// Asked first, saved on the tap: the same three answers as the notification and the Watch.
    @ViewBuilder private var bedQuestion: some View {
        Text(CheckinQuestion.temperature.title).font(.headline)
        HStack(spacing: 8) {
            ForEach(CheckinQuestion.temperature.answers) { (c: CheckinChoice) in
                bedChoice(c)
            }
        }
        SendStateLine(phase: model.phase("comfort"))
    }

    @ViewBuilder private func bedChoice(_ c: CheckinChoice) -> some View {
        if case .temperature(let w) = c.action {
            choice(c.title, selected: bedWord == w, id: "checkin.bed.\(w)") {
                guard let t = CheckinAction.boxTemperature(w) else { return }
                bedWord = w
                Task {
                    await model.answerComfort(t)
                    if model.phase("comfort").isFailed { bedWord = nil }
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

/// The alarm's time, smart window and vibration, as a sheet from the Bed tab's Alarm row.
/// "Set" closes it once the bed's computer has the alarm; if it could not be reached the sheet
/// stays and says so (the Alarm row then shows "Sent" → "Bed applied ✓").
struct AlarmEditor: View {
    @Environment(AppModel.self) private var model
    @Environment(\.dismiss) private var dismiss
    @State private var time = Calendar.current.date(bySettingHour: 7, minute: 0, second: 0, of: Date()) ?? Date()
    @State private var window = 30
    @State private var vibration = 50

    var body: some View {
        let _ = PerfProbe.render("AlarmEditor")
        let phase: SendPhase = model.phase("setWake")
        NavigationStack {
            Form {
                if AlarmLine.canTurnOff(model.status) {
                    Section {
                        Button {
                            turnOff()
                        } label: {
                            Label("Turn off tonight's alarm", systemImage: "bell.slash.fill")
                                .font(.headline)
                                .frame(maxWidth: .infinity, minHeight: 44)
                        }
                        .buttonStyle(.borderedProminent)
                        .tint(.red)
                        .accessibilityIdentifier("alarm.turnOff")
                    }
                }
                if let s = model.status {
                    Section {
                        Text(AlarmLine.text(s, clock: { (t: String) -> String in Fmt.clock(t) }))
                            .font(.subheadline)
                        if let from = AlarmLine.sourceLine(s) {
                            Text(from).font(.caption).foregroundStyle(.secondary)
                        }
                    }
                }
                DatePicker("Wake at", selection: $time, displayedComponents: .hourAndMinute)
                    .datePickerStyle(.wheel)
                Picker("Smart window", selection: $window) {
                    ForEach([0, 10, 20, 30, 45, 60], id: \.self) { (w: Int) in
                        Text(w == 0 ? "Auto" : "\(w) min").tag(w)
                    }
                }
                Picker("Vibration", selection: $vibration) {
                    Text("Off").tag(0)
                    Text("Low").tag(20)
                    Text("Medium").tag(50)
                    Text("High").tag(100)
                }
                Section {
                    SendStateLine(phase: phase.isFailed || phase.inFlight ? phase : .idle,
                                  idle: sleepLeft,
                                  retry: { if model.alarmChangeWasOff { turnOff() } else { save() } })
                }
            }
            .nightBackground()
            .navigationTitle("Alarm")
            .countsOpen("bed.alarm")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .cancellationAction) { Button("Cancel") { dismiss() } }
                ToolbarItem(placement: .confirmationAction) {
                    Button("Set") { save() }
                        .bold()
                        .disabled(phase.inFlight)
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

    private func turnOff() {
        Task {
            await model.clearWake()
            if !model.phase("setWake").isFailed { dismiss() }
        }
    }

    private var hhmm: String {
        let c = Calendar.current.dateComponents([.hour, .minute], from: time)
        return String(format: "%02d:%02d", c.hour ?? 7, c.minute ?? 0)
    }

    /// "7 h 40 min from now" for the time on the wheel.
    private var sleepLeft: String {
        let alarm: Date? = DayContext.morning(hhmm, now: Date())
        guard let m = SleepWindow.opportunityMin(alarm: alarm, now: Date()) else { return "" }
        return "\(DayContext.span(m)) from now"
    }

    private func save() {
        let t: String = hhmm
        let w: Int? = window == 0 ? nil : window
        let v: Int = vibration
        Task {
            await model.setWake(time: t, windowMin: w, vibrationPower: v)
            if !model.phase("setWake").isFailed { dismiss() }
        }
    }
}
