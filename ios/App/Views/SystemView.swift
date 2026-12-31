import SwiftUI

// SYSTEM: the native replacement for the read-mostly parts of the web dashboard
// (Diagnostics, Admin's health, Learning's status, Data's nights), from one read:
// GET /datacenter/system (docs/DATA_CENTER.md section 8).
//
//   Health      the verdict in words, what needs attention and how to fix it, every check
//   The bed     the Pod: connection, water, priming, firmware, what it is doing now
//   Controller  the control loop and the heart sensor
//   Learning    autopilot, the comfort band in force, staging trust, the personal stager,
//               the night model, the thermal strategy, biomarker coverage
//   Alerts      what the box has raised
//   Nights      every night on the box -> that night's aligned timeline
//   Advanced    the web dashboard, for what is still web-only
//
// Use it from any NavigationStack: `NavigationLink("System") { SystemView() }`. It does not
// make its own stack. Reached from the Data tab's top-left button.
// The words come from Shared/SystemModels.swift (SystemMath, pure, tested).

struct SystemView: View {
    @State private var showDashboard = false
    private var store: DataCenterStore { DataCenterStore.shared }

    var body: some View {
        let _ = PerfProbe.render("SystemView")
        let screen: SystemScreen? = store.systemScreen
        let load: DataCenterStore.Load = store.state("system")
        ScrollView {
            VStack(alignment: .leading, spacing: 16) {
                DCLoadNote(load: load, hasData: screen != nil,
                           collecting: "The system summary isn't on the bed's computer yet (it arrives with its next update). The web dashboard below has it in the meantime.")
                if let s = screen {
                    SystemHealthCard(screen: s)
                }
                if let check = store.eveningCheck, check.shows {
                    EveningCheckCard(check: check)
                }
                if let s = screen {
                    SystemRowsCard(title: "The bed", icon: "bed.double.fill", rows: s.device,
                                   empty: "The Pod's status isn't known yet.")
                    SystemRowsCard(title: "Controller and sensors", icon: "cpu", rows: s.control,
                                   empty: "The controller's status isn't known yet.")
                    SystemRowsCard(title: "What it has learned", icon: "brain.head.profile", rows: s.learning,
                                   empty: "Nothing learned yet: it needs a few nights.")
                    if !s.alerts.isEmpty {
                        SystemRowsCard(title: "Alerts", icon: "bell.fill", rows: s.alerts, empty: "")
                    }
                }
                SystemLinksCard(nightsLine: screen?.nightsLine) {
                    showDashboard = true
                }
                if let v = screen?.version {
                    Text("Running " + v)
                        .font(.caption2)
                        .foregroundStyle(.secondary)
                }
            }
            .padding()
        }
        .nightBackground()
        .accessibilityIdentifier("screen.system")
        .navigationTitle("System")
        .navigationBarTitleDisplayMode(.inline)
        .sheet(isPresented: $showDashboard) { DashboardView() }
        .refreshable {
            await DataCenterStore.shared.loadSystem(force: true)
            await DataCenterStore.shared.loadEveningCheck(force: true)
        }
        .task { await DataCenterStore.shared.loadEveningCheck(force: true) }
        .countsOpen("system")
        // opened on purpose and read as "now": always fresh (what is shown stays while it loads)
        .task { await DataCenterStore.shared.loadSystem(force: true) }
    }
}

/// The verdict (a shape and a word as well as a colour), what needs attention, and the way to
/// every check.
struct SystemHealthCard: View {
    let screen: SystemScreen

    var body: some View {
        let _ = PerfProbe.render("SystemHealthCard")
        let s: SystemScreen = screen
        let tone: DCTone = SystemMath.verdictTone(s.verdict)
        let color: Color = tone == .unknown ? Color.secondary : tone.valueColor
        Card {
            HStack(alignment: .firstTextBaseline, spacing: 10) {
                Image(systemName: SystemMath.verdictSymbol(s.verdict))
                    .font(.title2)
                    .foregroundStyle(color)
                    .accessibilityHidden(true)
                VStack(alignment: .leading, spacing: 3) {
                    Text(SystemMath.verdictTitle(s.verdict))
                        .font(.title3.bold())
                        .foregroundStyle(color)
                    if let h = s.headline, tone != .better {
                        Text(h).font(.subheadline).fixedSize(horizontal: false, vertical: true)
                    }
                    Text(s.countsLine).font(.footnote).foregroundStyle(.secondary)
                }
            }
            .accessibilityElement(children: .combine)
            if let r = s.remedy, !r.isEmpty, tone != .better {
                Label(r, systemImage: "wrench.and.screwdriver")
                    .font(.footnote)
                    .fixedSize(horizontal: false, vertical: true)
            }
            ForEach(s.attention) { (c: SystemCheck) in
                Divider().opacity(0.3)
                SystemCheckRow(check: c)
            }
            if !s.checks.isEmpty {
                Divider().opacity(0.3)
                NavigationLink {
                    SystemChecksView(checks: s.checks)
                } label: {
                    HStack {
                        Text("All \(s.checks.count) checks").font(.subheadline)
                        Spacer()
                        Image(systemName: "chevron.right").font(.caption).foregroundStyle(.secondary)
                            .accessibilityHidden(true)
                    }
                    .frame(minHeight: 44)
                    .contentShape(Rectangle())
                }
                .buttonStyle(.plain)
                .accessibilityIdentifier("system.checks")
            }
        }
    }
}

/// One health check: how it stands (a shape and a word), what was seen, how to fix it.
struct SystemCheckRow: View {
    let check: SystemCheck

    var body: some View {
        let _ = PerfProbe.render("SystemCheckRow")
        let c: SystemCheck = check
        let tone: DCTone = SystemMath.checkTone(c.status)
        let color: Color = tone == .attention ? Color.orange : Color.secondary
        VStack(alignment: .leading, spacing: 3) {
            HStack(alignment: .firstTextBaseline, spacing: 6) {
                Image(systemName: SystemMath.checkSymbol(c.status))
                    .foregroundStyle(color)
                    .accessibilityHidden(true)
                Text(c.name).font(.subheadline.weight(.medium))
                    .fixedSize(horizontal: false, vertical: true)
                Spacer(minLength: 4)
                Text(SystemMath.checkWord(c.status))
                    .font(.caption.weight(.semibold))
                    .foregroundStyle(color)
            }
            if let d = c.detail, !d.isEmpty {
                Text(d).font(.caption).foregroundStyle(.secondary)
                    .fixedSize(horizontal: false, vertical: true)
            }
            if let r = c.remedy, !r.isEmpty {
                Text("Fix: " + r).font(.caption)
                    .fixedSize(horizontal: false, vertical: true)
            }
        }
        .accessibilityElement(children: .combine)
    }
}

/// Every check, the ones needing attention first (the box sends them in that order).
struct SystemChecksView: View {
    let checks: [SystemCheck]

    var body: some View {
        let _ = PerfProbe.render("SystemChecksView")
        ScrollView {
            LazyVStack(alignment: .leading, spacing: 10) {
                ForEach(checks) { (c: SystemCheck) in
                    SystemCheckRow(check: c)
                    Divider().opacity(0.3)
                }
            }
            .padding()
        }
        .nightBackground()
        .accessibilityIdentifier("screen.systemChecks")
        .navigationTitle("Health checks")
        .navigationBarTitleDisplayMode(.inline)
        .countsOpen("system.checks")
    }
}

/// A titled card of rows: label, how it stands (coloured only when it needs attention), and a
/// sentence under it.
struct SystemRowsCard: View {
    let title: String
    let icon: String
    let rows: [SystemRow]
    let empty: String

    var body: some View {
        let _ = PerfProbe.render("SystemRowsCard")
        Card {
            Label(title.uppercased(), systemImage: icon)
                .font(.caption2.weight(.semibold))
                .foregroundStyle(.secondary)
            if rows.isEmpty {
                Text(empty).font(.footnote).foregroundStyle(.secondary)
            }
            ForEach(rows) { (r: SystemRow) in
                SystemRowView(row: r)
            }
        }
    }
}

struct SystemRowView: View {
    let row: SystemRow

    var body: some View {
        let _ = PerfProbe.render("SystemRowView")
        let r: SystemRow = row
        let color: Color = r.tone == .attention ? Color.orange : (r.tone == .unknown ? Color.secondary : Color.primary)
        VStack(alignment: .leading, spacing: 2) {
            ViewThatFits(in: .horizontal) {
                HStack(alignment: .firstTextBaseline) {
                    Text(r.label).font(.subheadline)
                    Spacer(minLength: 8)
                    SystemRowValue(text: r.value, attention: r.tone == .attention, color: color)
                }
                VStack(alignment: .leading, spacing: 1) {
                    Text(r.label).font(.subheadline)
                    SystemRowValue(text: r.value, attention: r.tone == .attention, color: color)
                }
            }
            if let d = r.detail, !d.isEmpty {
                Text(d).font(.caption).foregroundStyle(.secondary)
                    .fixedSize(horizontal: false, vertical: true)
            }
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .accessibilityElement(children: .ignore)
        .accessibilityLabel(r.label)
        .accessibilityValue(r.spoken)
    }
}

/// The value, with a warning shape beside it when it needs attention (not colour alone).
struct SystemRowValue: View {
    let text: String
    let attention: Bool
    let color: Color

    var body: some View {
        let _ = PerfProbe.render("SystemRowValue")
        HStack(alignment: .firstTextBaseline, spacing: 4) {
            if attention {
                Image(systemName: "exclamationmark.triangle.fill")
                    .imageScale(.small)
                    .accessibilityHidden(true)
            }
            Text(text).font(.subheadline.weight(.semibold))
        }
        .foregroundStyle(color)
    }
}

/// The ways on: every night, and the web dashboard for what is still web-only.
struct SystemLinksCard: View {
    let nightsLine: String?
    let openDashboard: () -> Void

    var body: some View {
        let _ = PerfProbe.render("SystemLinksCard")
        let open: () -> Void = openDashboard
        Card {
            NavigationLink {
                NightsHistoryView()
            } label: {
                SystemLinkLabel(title: "Nights", detail: nightsLine ?? "Every night, on one timeline",
                                icon: "moon.stars.fill")
            }
            .buttonStyle(.plain)
            .accessibilityIdentifier("system.nights")
            Divider().opacity(0.3)
            Button {
                open()
            } label: {
                SystemLinkLabel(title: "Advanced (web)",
                                detail: "Settings for lights, alarm and gym, experiments, the doctor's report, logs and the bed self-test",
                                icon: "rectangle.grid.2x2")
            }
            .buttonStyle(.plain)
            .accessibilityIdentifier("system.advanced")
        }
    }
}

struct SystemLinkLabel: View {
    let title: String
    let detail: String
    let icon: String

    var body: some View {
        let _ = PerfProbe.render("SystemLinkLabel")
        HStack(alignment: .firstTextBaseline, spacing: 10) {
            Image(systemName: icon)
                .foregroundStyle(Theme.moon)
                .frame(width: 24)
                .accessibilityHidden(true)
            VStack(alignment: .leading, spacing: 2) {
                Text(title).font(.subheadline.weight(.medium))
                Text(detail).font(.caption).foregroundStyle(.secondary)
                    .fixedSize(horizontal: false, vertical: true)
            }
            Spacer(minLength: 4)
            Image(systemName: "chevron.right").font(.caption).foregroundStyle(.secondary)
                .accessibilityHidden(true)
        }
        .frame(minHeight: 44)
        .contentShape(Rectangle())
        .accessibilityElement(children: .combine)
    }
}

/// Every night on the box (the last 90), newest first; each opens its aligned timeline.
struct NightsHistoryView: View {
    private var store: DataCenterStore { DataCenterStore.shared }

    var body: some View {
        let _ = PerfProbe.render("NightsHistoryView")
        let nights: [NightBrief] = store.history
        let load: DataCenterStore.Load = store.state("history")
        ScrollView {
            LazyVStack(alignment: .leading, spacing: 0) {
                DCLoadNote(load: load, hasData: !nights.isEmpty,
                           collecting: "No nights on the bed's computer yet.")
                if load == .ready && nights.isEmpty {
                    DCCollectingCard(text: "No nights recorded yet.")
                }
                ForEach(nights) { (n: NightBrief) in
                    NavigationLink {
                        NightDetailView(night: n)
                    } label: {
                        NightRow(night: n)
                    }
                    .buttonStyle(.plain)
                    .accessibilityIdentifier("history.night.\(n.date ?? "")")
                    Divider().opacity(0.3)
                }
            }
            .padding()
        }
        .nightBackground()
        .accessibilityIdentifier("screen.nightsHistory")
        .navigationTitle("Nights")
        .navigationBarTitleDisplayMode(.inline)
        .refreshable { await DataCenterStore.shared.loadHistory(force: true) }
        .task { await DataCenterStore.shared.loadHistory() }
        .countsOpen("system.nights")
    }
}
