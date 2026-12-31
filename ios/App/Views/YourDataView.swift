import SwiftUI
import UIKit

/// Settings > Your data: every source the system can learn from, what switching it on gives
/// you, a button that asks at that moment, and how much of it your bed's computer actually has
/// (the coverage meter). Replaces the Home setup checklist; `SetupSummaryRow` is the small
/// "Finish setup (n left)" row that leads here.
struct YourDataView: View {
    @Environment(\.openURL) private var openURL
    @State private var model = DataSourcesModel.shared
    @State private var showWaiting = false

    var body: some View {
        let _ = PerfProbe.render("YourDataView")
        Form {
            Section {
                VStack(alignment: .leading, spacing: 8) {
                    Text(CoverageMath.headline(model.report)).font(.headline)
                        .fixedSize(horizontal: false, vertical: true)
                    if let m = CoverageMath.meter(model.report) {
                        ProgressView(value: m).tint(Theme.good)
                            .accessibilityLabel("Data coverage")
                            .accessibilityValue("\(Int((m * 100).rounded())) percent")
                    }
                    if let c = CoverageMath.counts(model.report) {
                        Text(c).font(.footnote).foregroundStyle(.secondary)
                            .fixedSize(horizontal: false, vertical: true)
                    }
                }
                .accessibilityIdentifier("data.coverage")
            }
            Section {
                ForEach(model.sources) { s in
                    DataSourceRow(source: s, arriving: CoverageMath.arriving(s, report: model.report)) {
                        action(for: s)
                    }
                }
            } header: { Text("Switch on") } footer: {
                Text("Nothing is asked until you tap a button. Everything goes to your own bed's computer and nowhere else.")
            }
            let told = toldFeeds
            if !told.isEmpty {
                Section {
                    ForEach(told) { f in
                        FeedRow(feed: f)
                    }
                } header: { Text("What you tell it, and the bed itself") }
            }
            let waiting = model.report?.biomarkers?.waiting ?? []
            if !waiting.isEmpty {
                Section {
                    DisclosureGroup(isExpanded: $showWaiting) {
                        ForEach(waiting) { w in
                            VStack(alignment: .leading, spacing: 2) {
                                Text(w.name ?? w.key ?? "").font(.subheadline)
                                Text(w.reason ?? "no value yet").font(.footnote).foregroundStyle(.secondary)
                                    .fixedSize(horizontal: false, vertical: true)
                            }
                        }
                    } label: {
                        Text("\(waiting.count) biomarker\(waiting.count == 1 ? "" : "s") still waiting for data")
                    }
                    .accessibilityIdentifier("data.waiting")
                }
            }
        }
        .nightBackground()
        .navigationTitle("Your data")
        .countsOpen("settings.yourdata")
        .task { await model.refresh(force: true) }
        .refreshable { await model.refresh(force: true) }
    }

    /// What you log, the check-in and the bed's own data: no permission, so no button.
    private var toldFeeds: [CoverageFeed] {
        guard let r = model.report else { return [] }
        return r.items(from: "logs") + r.items(from: "checkin") + r.items(from: "bed")
    }

    @ViewBuilder
    private func action(for s: DataSource) -> some View {
        switch s.id {
        case "health":
            if s.state == .off {
                Button("Allow Health access") { Task { await model.askHealth() } }
                    .accessibilityIdentifier("data.ask.health")
            } else {
                NavigationLink("Sync and history") { HealthView() }
                    .accessibilityIdentifier("data.open.health")
            }
        case "watch":
            if s.state == .off {
                Text("Install Home Base from the Watch app on this phone (Available Apps), then open it once.")
                    .font(.footnote).foregroundStyle(.secondary)
            } else if s.state == .on {
                Button("Send settings to the Watch") { Task { await model.sendToWatch() } }
            }
        case "notifications":
            if s.state == .off {
                Button("Allow notifications") { Task { await model.askNotifications() } }
            } else if s.state == .blocked {
                settingsButton
            } else {
                NavigationLink("Choose what you get") { NotificationCentreView() }
                    .accessibilityIdentifier("data.open.notifications")
            }
        case "eight":
            let eightTitle: String = s.state == .on ? "Signed in" : "Sign in to Eight Sleep"
            NavigationLink(eightTitle) { EightSleepScreen() }
                .accessibilityIdentifier("data.open.eight")
        case "microphone":
            if s.state == .off {
                Button("Allow the microphone") { Task { await model.askMicrophone() } }
                    .accessibilityIdentifier("data.ask.microphone")
            } else if s.state == .blocked {
                settingsButton
            }
        case "homekit":
            if s.state != .unavailable {
                let roomTitle: String = s.state == .on ? "Change the room" : "Choose the bedroom"
                NavigationLink(roomTitle) { HomeAndRoomsView() }
                    .accessibilityIdentifier("data.open.rooms")
            }
        case "home":
            NavigationLink("Also notice with the app closed") { HomeAndRoomsView() }
                .accessibilityIdentifier("data.open.home")
        default:
            EmptyView()
        }
    }

    private var settingsButton: some View {
        Button("Open iOS Settings") {
            if let url = URL(string: UIApplication.openSettingsURLString) { openURL(url) }
        }
    }
}

/// One source: what it is, whether it's on, what it unlocks, what has arrived, and its button.
struct DataSourceRow<Action: View>: View {
    let source: DataSource
    let arriving: String?
    @ViewBuilder var action: Action

    var body: some View {
        let _ = PerfProbe.render("DataSourceRow")
        VStack(alignment: .leading, spacing: 6) {
            HStack(alignment: .firstTextBaseline, spacing: 8) {
                Image(systemName: source.symbol).foregroundStyle(tint).frame(width: 24)
                Text(source.title).font(.body.weight(.medium))
                    .fixedSize(horizontal: false, vertical: true)
                Spacer(minLength: 4)
                Text(CoverageMath.stateWord(source.state))
                    .font(.caption.weight(.semibold))
                    .foregroundStyle(tint)
                    .lineLimit(1)
                    .minimumScaleFactor(0.7)
            }
            Text(source.unlocks).font(.footnote).foregroundStyle(.secondary)
                .fixedSize(horizontal: false, vertical: true)
            if let a = arriving {
                Label(a, systemImage: "arrow.down.circle").font(.caption)
                    .foregroundStyle(.secondary)
                    .fixedSize(horizontal: false, vertical: true)
            }
            action
        }
        .padding(.vertical, 2)
    }

    private var tint: Color {
        switch source.state {
        case .on: return Theme.good
        case .off: return Theme.moon
        case .blocked: return .orange
        case .unavailable: return .secondary
        }
    }
}

/// One kind of data the box has (or hasn't) received this week.
struct FeedRow: View {
    let feed: CoverageFeed

    var body: some View {
        let _ = PerfProbe.render("FeedRow")
        let has = feed.hasData == true
        VStack(alignment: .leading, spacing: 2) {
            HStack(alignment: .firstTextBaseline) {
                Image(systemName: has ? "checkmark.circle.fill" : "circle")
                    .foregroundStyle(has ? Theme.good : Color.secondary)
                Text(feed.label ?? "").font(.subheadline)
                    .fixedSize(horizontal: false, vertical: true)
                Spacer(minLength: 4)
                Text(has ? "This week" : "Not this week").font(.caption).foregroundStyle(.secondary)
                    .lineLimit(1).minimumScaleFactor(0.7)
            }
            if let u = feed.unlocks {
                Text("Unlocks " + u + ".").font(.footnote).foregroundStyle(.secondary)
                    .fixedSize(horizontal: false, vertical: true)
            }
        }
    }
}

/// "Finish setup (2 left)": the small row for the Bed tab that opens Settings > Your data.
/// Shows nothing once everything essential is on, unless `always` is set. Put it inside a
/// NavigationStack; `chevron` draws its own arrow (for a card; a Form row has one already).
struct SetupSummaryRow: View {
    var always: Bool = false
    var chevron: Bool = false
    @State private var model = DataSourcesModel.shared

    var body: some View {
        let _ = PerfProbe.render("SetupSummaryRow")
        let left = model.left
        VStack(spacing: 0) {
            if left > 0 || always {
                NavigationLink {
                    YourDataView()
                } label: {
                    SetupSummaryLabel(always: always, chevron: chevron)
                }
                .accessibilityIdentifier("setup.summary")
            }
        }
        .task { await model.refresh() }
    }
}

/// The row's content: "Finish setup (2 left)" or "Your data", and the coverage percentage.
struct SetupSummaryLabel: View {
    var always: Bool = false
    var chevron: Bool = false
    @State private var model = DataSourcesModel.shared

    var body: some View {
        let _ = PerfProbe.render("SetupSummaryLabel")
        let left = model.left
        let title: String = (always && left == 0) ? "Your data" : CoverageMath.setupTitle(left: left)
        HStack(spacing: 8) {
            Image(systemName: left > 0 ? "checklist" : "checkmark.seal.fill")
                .foregroundStyle(left > 0 ? Theme.moon : Theme.good)
            Text(title)
                .font(.subheadline.weight(.medium))
                .lineLimit(2)
                .minimumScaleFactor(0.8)
            Spacer(minLength: 4)
            if let m = CoverageMath.meter(model.report) {
                Text("\(Int((m * 100).rounded()))%")
                    .font(.subheadline.monospacedDigit()).foregroundStyle(.secondary)
            }
            if chevron {
                Image(systemName: "chevron.right").font(.caption).foregroundStyle(.secondary)
            }
        }
        .task { await model.refresh() }
    }
}

/// Eight Sleep sign-in on its own screen (from Your data).
struct EightSleepScreen: View {
    var body: some View {
        let _ = PerfProbe.render("EightSleepScreen")
        Form { EightSleepSection() }
            .nightBackground()
            .navigationTitle("Eight Sleep")
            .countsOpen("settings.eightsleep")
    }
}

/// Home, the bedroom sensor and the work room on their own screen: HomeKit and location are
/// asked for here, when you come to choose, not when Settings opens.
struct HomeAndRoomsView: View {
    var body: some View {
        let _ = PerfProbe.render("HomeAndRoomsView")
        Form {
            HomeAndBedroomSection()
            WorkRoomSection()
        }
        .nightBackground()
        .navigationTitle("Home and rooms")
        .countsOpen("settings.rooms")
    }
}
