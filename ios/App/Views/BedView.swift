import SwiftUI

// The Bed tab (Home and Tonight in one): ONE thing now. From the top: a hero card of a fixed
// size (the box's GET /insights/now, else the day's own card; an alarm, the offline card or a
// bed alert take its place), the temperature control (always at the same spot), Alarm and
// Control as two rows that open sheets, the insight feed (top 3), and everything else as a
// compact "More" list of rows opening a screen each. During a night it is the black night
// screen (NightViews.swift) until "Full app" is tapped.

/// What the Bed tab presents as a sheet.
enum BedSheet: String, Identifiable {
    case alarm, control
    var id: String { rawValue }
}

struct BedView: View {
    @Environment(AppModel.self) private var model
    @State private var path: [BedScreen] = []
    @State private var sheet: BedSheet?

    var body: some View {
        let _ = PerfProbe.render("BedView")
        NavigationStack(path: $path) {
            Ticking { (tl: Tick) in
                let running: Bool = model.status?.isSessionRunning ?? false
                let phase: DayPhase = DayContext.phase(now: tl.date, sessionRunning: running,
                                                       today: model.today)
                // From the smart window's start the full screen comes back, alarm controls on top
                // (2026-12-14: the dim night screen offered only "I'm awake" while the lights rose).
                let night: Bool = NightMode.showsNightScreen(phase: phase,
                                                             alarmNear: model.alarmNear(now: tl.date),
                                                             offline: model.boxUnreachable,
                                                             fullSince: model.nightFullSince,
                                                             sheetOpen: sheet != nil, now: tl.date)
                let bars: Visibility = night ? .hidden : .visible
                Group {
                    if night {
                        NightHomeView(open: { (s: BedScreen) in open(s) })
                    } else {
                        BedContent(phase: phase, now: tl.date, go: { (r: InsightRoute) in go(r) })
                    }
                }
                .toolbar(bars, for: .tabBar)
                .toolbar(bars, for: .navigationBar)
            }
            .navigationDestination(for: BedScreen.self) { (s: BedScreen) in
                BedDetail(screen: s)
            }
        }
        .countsOpen("tab.bed")
        .sheet(item: $sheet) { (s: BedSheet) in
            sheetView(s)
        }
        // every action's tap, its confirmation by the bed, and a failure can be felt
        .sensoryFeedback(.impact(weight: .light), trigger: model.actionTaps)
        .sensoryFeedback(.success, trigger: model.actionConfirms)
        .sensoryFeedback(.error, trigger: model.actionFailures)
        .onChange(of: model.status?.isSessionRunning ?? false) { (_: Bool, running: Bool) in
            if running {
                // a night has started: the night screen, whatever was open
                model.nightFullSince = nil
                path.removeAll()
            }
        }
        .task { await SetupProgress.shared.refresh() }
    }

    @ViewBuilder private func sheetView(_ s: BedSheet) -> some View {
        switch s {
        case .alarm:
            AlarmEditor().presentationDetents([.medium, .large])
        case .control:
            BedControlSheet().presentationDetents([.medium, .large])
        }
    }

    private func open(_ s: BedScreen) {
        switch s {
        case .alarm: sheet = .alarm
        case .control: sheet = .control
        default: path.append(s)
        }
    }

    /// Where a hero or insight button leads.
    private func go(_ r: InsightRoute) {
        switch r {
        case .nowhere:
            break
        case .screen(let s):
            open(s)
        case .goingToSleep:
            Task { await model.bedtime() }
        case .startExperiment(let key):
            Task { await model.startExperiment(key, mark: "hero.experiment") }
        case .tab(let t, let section):
            if t == .data, let name = section, let sec = DataSection.named(name) {
                DataCenterStore.shared.section = sec
            }
            model.tab = t
        }
    }
}

/// The Bed tab by day (and at night after "Full app").
struct BedContent: View {
    @Environment(AppModel.self) private var model
    let phase: DayPhase
    let now: Date
    let go: (InsightRoute) -> Void

    var body: some View {
        let _ = PerfProbe.render("BedContent")
        let light: Bool = MorningLightRow.shows(wokeAt: model.wokeAt, lightsOffAt: model.lightsOffAt,
                                                now: now)
        ScrollView {
            VStack(spacing: 14) {
                BedTopSlot(phase: phase, now: now, go: go)
                TempControlCard()
                NightSourceLine()
                if let check = DataCenterStore.shared.eveningCheck, check.showsOnBed(now: now) {
                    EveningCheckCard(check: check)
                }
                if BedPrep.shows(info: model.status?.bedPrep,
                                 sessionRunning: model.status?.isSessionRunning ?? false,
                                 away: model.presence == .away) {
                    BedPrepCard()
                }
                if model.pollTrouble { TroubleRow() }
                if light { MorningLightRow() }
                QuickRows(now: now, go: go)
                SplitSidesCard()
                InsightFeedSection(go: go)
                MoreList(phase: phase)
                if phase == .night {
                    Button("Back to night mode") { model.nightFullSince = nil }
                        .font(.footnote).foregroundStyle(.secondary)
                        .frame(minHeight: 44)
                }
            }
            .padding(16)
        }
        .nightBackground()
        .task(id: now) { await DataCenterStore.shared.loadEveningCheck() }
        .navigationTitle("Bed")
        .navigationBarTitleDisplayMode(.inline)
        .toolbar {
            ToolbarItem(placement: .topBarTrailing) { ConnectionPill() }
        }
        .refreshable {
            await model.refresh()
            await model.refreshDay(force: true)
            await model.refreshInsights(force: true)
        }
    }
}

/// The top of the Bed tab: the alarm's buttons while it is near, the offline card while the
/// bed's computer can't be reached, else the hero (which a bed alert takes over at its size).
struct BedTopSlot: View {
    @Environment(AppModel.self) private var model
    let phase: DayPhase
    let now: Date
    let go: (InsightRoute) -> Void

    var body: some View {
        let _ = PerfProbe.render("BedTopSlot")
        let top: BedTop = BedTop.now(alarmNear: model.alarmNear(now: now),
                                     offline: model.boxUnreachable, alerts: model.alerts.count)
        switch top {
        case .alarm:
            SnoozeCard(alert: model.status?.wakeAlert)
        case .offline:
            OfflineCard()
        case .alert, .hero:
            HeroCard(phase: phase, now: now, go: go)
        }
    }
}

/// The one card: a label, a headline (two lines held), a detail (two lines held), one or two
/// buttons. It is always this size, whatever it says, so the temperature control under it
/// never moves; while the first GET /insights/now is out it shows as a placeholder.
struct HeroCard: View {
    @Environment(AppModel.self) private var model
    let phase: DayPhase
    let now: Date
    let go: (InsightRoute) -> Void
    /// When the buttons last changed (HeroTap).
    @State private var changedAt: Date = .distantPast

    var body: some View {
        let _ = PerfProbe.render("HeroCard")
        let c: HeroContent = content
        let ids: [String] = c.actions.map { (a: HeroAction) -> String in a.id }
        let waiting: Bool = model.heroPending && !c.alert
        let sleep: SendPhase = model.phase("bedtime")
        let detail: String = sleep == .idle ? c.detail : sleepLine(sleep)
        Card {
            SectionLabel(text: c.eyebrow)
            Text(c.headline)
                .font(.title3.weight(.bold))
                .foregroundStyle(c.alert ? Color.orange : Color.primary)
                .lineLimit(2, reservesSpace: true)
            Text(detail.isEmpty ? " " : detail)
                .font(.footnote)
                .foregroundStyle(sleep.isFailed ? Color.orange : Color.secondary)
                .lineLimit(2, reservesSpace: true)
            HStack(spacing: 10) {
                ForEach(Array(c.actions.enumerated()), id: \.element.id) { item in
                    HeroButton(action: item.element, primary: item.offset == 0, go: tapped)
                }
            }
            .frame(maxWidth: .infinity, minHeight: 46)
        }
        .redacted(reason: waiting ? .placeholder : [])
        .disabled(waiting)
        .onChange(of: ids) { changedAt = Date() }
    }

    private func tapped(_ r: InsightRoute) {
        guard HeroTap.accepts(r, shownFor: Date().timeIntervalSince(changedAt)) else { return }
        go(r)
    }

    private var content: HeroContent {
        let s: BedStatus? = model.status
        let running: Bool = s?.isSessionRunning ?? false
        let away: Bool = model.place == .away || (model.today?.away ?? false)
        let base: HeroContent = Hero.fallback(phase: phase, today: model.today, status: s, away: away,
                                              checkinDue: model.checkinDue,
                                              lastNightH: BedMore.lastNightHours(model.recentNights),
                                              now: now,
                                              clock: { (t: String) -> String in Fmt.clock(t) })
        var c: HeroContent = Hero.content(insight: model.insightNow, fallback: base, phase: phase,
                                          sessionRunning: running)
        if let a = model.alerts.first {
            let title: String = (a.title ?? a.text).replacingOccurrences(of: "Bed alert: ", with: "")
            let message: String? = a.message?.replacingOccurrences(of: "Bed alert: ", with: "")
            c = Hero.alert(title: title, message: a.title == nil ? nil : message,
                           more: model.alerts.count - 1, base: c)
        }
        return c
    }

    /// "Going to sleep" confirms itself in the card's own detail line.
    private func sleepLine(_ p: SendPhase) -> String {
        switch p {
        case .sending: return "Starting your night…"
        case .sent: return "Sent. The bed is starting your night."
        case .applied: return "Bed applied ✓"
        case .failed(let why): return why + ". Tap Going to sleep to try again."
        default: return SendLine.text(p)
        }
    }
}

struct HeroButton: View {
    @Environment(AppModel.self) private var model
    let action: HeroAction
    let primary: Bool
    let go: (InsightRoute) -> Void

    var body: some View {
        let _ = PerfProbe.render("HeroButton")
        let sleep: Bool = action.route == .goingToSleep
        let busy: Bool = sleep && model.phase("bedtime").inFlight
        let tint: Color = sleep ? Color.indigo : Theme.mid
        if primary {
            Button { go(action.route) } label: { label(busy) }
                .buttonStyle(.borderedProminent)
                .tint(tint)
                .disabled(busy)
                .accessibilityIdentifier(action.id)
        } else {
            Button { go(action.route) } label: { label(busy) }
                .buttonStyle(.bordered)
                .tint(tint)
                .disabled(busy)
                .accessibilityIdentifier(action.id)
        }
    }

    private func label(_ busy: Bool) -> some View {
        Label(busy ? "Starting…" : action.label, systemImage: action.icon)
            .font(.subheadline.weight(.semibold))
            .lineLimit(1)
            .minimumScaleFactor(0.75)
            .frame(maxWidth: .infinity, minHeight: 34)
    }
}

/// The bed's computer answers, but not properly (an error several polls in a row): one calm
/// line, the last known state stays on screen and every control stays usable.
struct TroubleRow: View {
    @Environment(AppModel.self) private var model
    var body: some View {
        let _ = PerfProbe.render("TroubleRow")
        HStack(spacing: 8) {
            Image(systemName: "exclamationmark.circle").foregroundStyle(.orange)
            Text("The bed's computer isn't answering properly. This is what it last said.")
                .font(.caption).foregroundStyle(.secondary)
            Spacer(minLength: 4)
            Button("Retry") { Task { await model.refresh() } }
                .font(.caption.weight(.semibold))
                .accessibilityIdentifier("bed.retry")
        }
        .padding(.horizontal, 6)
    }
}

/// Alarm and Control: two rows under the temperature control, each opening a sheet. Always
/// two rows of the same height.
struct QuickRows: View {
    @Environment(AppModel.self) private var model
    let now: Date
    let go: (InsightRoute) -> Void

    var body: some View {
        let _ = PerfProbe.render("QuickRows")
        let s: BedStatus? = model.status
        RowGroup {
            Button { go(.screen(.alarm)) } label: {
                BedRow(icon: "alarm", title: "Alarm", sub: alarmSub(s), value: alarmValue(s))
            }
            .buttonStyle(.plain)
            .accessibilityIdentifier("home.alarmCard")
            Divider().padding(.leading, 54)
            Button { go(.screen(.control)) } label: {
                BedRow(icon: "slider.horizontal.3", title: "Control", sub: controlSub, value: controlValue)
            }
            .buttonStyle(.plain)
            .accessibilityIdentifier("bed.control")
        }
    }

    /// The alarm row's second line: where a change to the alarm is, else the sleep it leaves.
    private func alarmSub(_ s: BedStatus?) -> String {
        let p: SendPhase = model.phase("setWake")
        if p != .idle { return SendLine.text(p) }
        // what the bed itself says: an alarm from elsewhere, turned off, still there, unknown
        if let s, s.wakeAlert?.bed?.state != nil {
            let line: String = AlarmLine.text(s, clock: { (t: String) -> String in Fmt.clock(t) })
            if AlarmLine.state(s) != .armed { return line }
            if s.wakeAlert?.bed?.source == "eight_sleep_app" { return AlarmLine.sourceLine(s) ?? line }
            if s.wake?.wakeTime == nil { return line }
        }
        guard s?.wake?.wakeTime != nil else { return "Tap to set one" }
        if let m = SleepWindow.opportunityMin(alarm: s?.wakeDate(now: now), now: now) {
            let running: Bool = s?.isSessionRunning ?? false
            return running ? "\(DayContext.span(m)) until your alarm"
                           : "\(DayContext.span(m)) of sleep if you're in bed now"
        }
        if let win = s?.wake?.windowMin, win > 0 { return "smart window \(win) min" }
        return "Tap to change"
    }

    private func alarmValue(_ s: BedStatus?) -> String {
        switch AlarmLine.state(s) {
        case .offTonight: return "Off"
        case .unknown where s?.wakeAlert?.bed != nil: return "?"
        default: return Fmt.clock(AlarmLine.time(s))
        }
    }

    private var controlValue: String {
        if !model.shownPower { return "Off" }
        switch model.shownMode {
        case "manual": return "Manual"
        case "view": return "View only"
        default: return "Auto"
        }
    }

    private var controlSub: String {
        if let last = model.latest(["mode", "power", "temp"]), last.phase != .idle {
            return SendLine.text(last.phase)
        }
        return "Who steers the bed, and its power"
    }
}

/// Everything that used to be a card on Home, as rows opening a screen each.
struct MoreList: View {
    @Environment(AppModel.self) private var model
    @AppStorage("setup.hidden") private var setupHidden = false
    @State private var setup = SetupProgress.shared
    @State private var eight = EightModel.shared
    let phase: DayPhase

    var body: some View {
        let _ = PerfProbe.render("MoreList")
        let rows: [MoreRow] = rowList
        VStack(alignment: .leading, spacing: 8) {
            SectionLabel(text: "More").padding(.leading, 4)
            RowGroup {
                ForEach(Array(rows.enumerated()), id: \.element.id) { item in
                    if item.offset > 0 { Divider().padding(.leading, 54) }
                    NavigationLink(value: item.element.screen) {
                        BedRow(icon: item.element.icon, title: item.element.title,
                               sub: item.element.sub, value: item.element.value)
                    }
                    .buttonStyle(.plain)
                    .accessibilityIdentifier(item.element.id)
                }
            }
        }
    }

    private var rowList: [MoreRow] {
        let items: [SetupProgress.Item] = setup.items(alarmSet: model.status?.wake?.wakeTime != nil,
                                                     eightSignedIn: eight.signedIn)
        let done: Int = items.filter { (i: SetupProgress.Item) -> Bool in i.done }.count
        return BedMore.rows(phase: phase, sessionRunning: model.status?.isSessionRunning ?? false,
                            checkinDue: model.checkinDue,
                            lastNightH: BedMore.lastNightHours(model.recentNights),
                            hasLastNight: BedMore.lastNight(model.recentNights) != nil,
                            planLabel: model.today?.dayPlan?.label, setupDone: done,
                            setupTotal: items.count, setupHidden: setupHidden,
                            bedReport: model.bedReport)
    }
}

/// The screens the Bed tab's rows and buttons open.
struct BedDetail: View {
    @Environment(AppModel.self) private var model
    let screen: BedScreen

    var body: some View {
        let _ = PerfProbe.render("BedDetail")
        switch screen {
        case .checkin:
            DetailScreen(title: "Check-in") { CheckinCard(standalone: true) }.countsOpen("bed.checkin")
        case .setup:
            DetailScreen(title: "Set up") { SetupChecklist() }.countsOpen("bed.setup")
        case .lastNight:
            if let n = BedMore.lastNight(model.recentNights) {
                NightDetailView(night: n)
            } else {
                DetailScreen(title: "Last night") {
                    Card { Text("No night to show yet.").font(.subheadline).foregroundStyle(.secondary) }
                }
            }
        case .windDown:
            DetailScreen(title: "Wind down") { WindDownCard() }.countsOpen("bed.winddown")
        case .breathe:
            BreatheView()
        case .plan:
            PlanScreen().countsOpen("bed.plan")
        case .session:
            DetailScreen(title: "Tonight") { SessionCard() }.countsOpen("bed.session")
        case .cantSleep:
            CantSleepView()
        case .experiments:
            ExperimentsView()
        case .alarm:
            AlarmEditor()
        case .control:
            BedControlSheet()
        case .bedReport:
            BedReportView()
        }
    }
}

/// The day's plan and the day's card in full (the hero shows their headline).
struct PlanScreen: View {
    @Environment(AppModel.self) private var model

    var body: some View {
        let _ = PerfProbe.render("PlanScreen")
        Ticking { (tl: Tick) in
            let running: Bool = model.status?.isSessionRunning ?? false
            let phase: DayPhase = DayContext.phase(now: tl.date, sessionRunning: running,
                                                   today: model.today)
            DetailScreen(title: "Today's plan") {
                DayPlanCard(phase: phase)
                DayCard()
                if phase == .night {
                    Card {
                        Text("The day's plan comes back in the morning.")
                            .font(.subheadline).foregroundStyle(.secondary)
                    }
                }
            }
        }
    }
}
