import SwiftUI

/// The Data tab: a night-and-day data center. A control along the top picks the section:
/// Summary · Last night · Rhythms · Trends · Biomarkers · What moves you. Each section loads its
/// own endpoint the first time it shows (DataCenterStore keeps the replies in memory) and pulls
/// to refresh. The old Sleep tab's reports live on inside the sections: recent nights and the
/// sleep window in Last night; the week, the month, fitness, the nightly charts and the records
/// in Trends;
/// the disruptor analysis and mood & alcohol in What moves you. Top left: System (SystemView:
/// health, the Pod, what has been learned, every night). Top right: the web dashboard, for what
/// is still web-only ("Advanced").
struct DataCenterView: View {
    @State private var showDashboard = false
    private var store: DataCenterStore { DataCenterStore.shared }

    var body: some View {
        let _ = PerfProbe.render("DataCenterView")
        let current: DataSection = store.section
        NavigationStack {
            ScrollView {
                VStack(alignment: .leading, spacing: 16) {
                    DataSectionContent(section: current)
                }
                .padding()
            }
            .safeAreaInset(edge: .top, spacing: 0) {
                DataSectionBar(selected: current) { (s: DataSection) in
                    store.section = s
                }
            }
            .nightBackground()
            .navigationTitle("Data")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .topBarLeading) {
                    NavigationLink {
                        SystemView()
                    } label: {
                        Label("System", systemImage: "stethoscope")
                    }
                    .accessibilityIdentifier("data.system")
                }
                ToolbarItem(placement: .topBarTrailing) {
                    Button { showDashboard = true } label: {
                        Label("Advanced (web dashboard)", systemImage: "rectangle.grid.2x2")
                    }
                    .accessibilityIdentifier("sleep.dashboard")
                }
            }
            .sheet(isPresented: $showDashboard) { DashboardView() }
            .refreshable { await DataCenterStore.shared.refresh(current) }
        }
        .countsOpen("tab.data")
    }
}

/// The section picker: a row of chips that scrolls sideways (six names do not fit a
/// segmented control on an iPhone).
struct DataSectionBar: View {
    let selected: DataSection
    let pick: (DataSection) -> Void
    @Environment(\.accessibilityReduceMotion) private var reduceMotion

    var body: some View {
        let _ = PerfProbe.render("DataSectionBar")
        ScrollViewReader { (proxy: ScrollViewProxy) in
        ScrollView(.horizontal, showsIndicators: false) {
            HStack(spacing: 8) {
                ForEach(DataSection.allCases) { (s: DataSection) in
                    let on = s == selected
                    Button {
                        pick(s)
                    } label: {
                        Text(s.title)
                            .font(.subheadline.weight(on ? .semibold : .regular))
                            .padding(.horizontal, 14)
                            .padding(.vertical, 7)
                            .foregroundStyle(on ? Theme.night : Color.primary)
                            .background(on ? Theme.moon : Color.white.opacity(0.08), in: Capsule())
                            // a full-size touch target around the chip
                            .frame(minHeight: 44)
                            .contentShape(Rectangle())
                    }
                    .buttonStyle(.plain)
                    .id(s)
                    .accessibilityIdentifier("data.tab." + s.rawValue)
                    .accessibilityAddTraits(on ? .isSelected : [])
                }
            }
            .padding(.horizontal)
            .padding(.vertical, 2)
        }
        .accessibilityIdentifier("data.chips")
        // the chosen section's chip stays in view (six do not fit across a phone)
        .onChange(of: selected) { (_: DataSection, now: DataSection) in
            if reduceMotion {
                proxy.scrollTo(now, anchor: .center)
            } else {
                withAnimation(.easeOut(duration: 0.2)) { proxy.scrollTo(now, anchor: .center) }
            }
        }
        }
        .background(.ultraThinMaterial)
    }
}

/// The section showing. Each one starts its own load in `.task`, so only what is shown is
/// fetched.
struct DataSectionContent: View {
    let section: DataSection

    var body: some View {
        let _ = PerfProbe.render("DataSectionContent")
        switch section {
        case .summary:
            DataSummarySection()
                .accessibilityElement(children: .contain)
                .accessibilityIdentifier("data.section.summary")
                .countsOpen("data.summary")
        case .lastNight:
            DataLastNightSection()
                .accessibilityElement(children: .contain)
                .accessibilityIdentifier("data.section.lastNight")
                .countsOpen("data.lastnight")
        case .rhythms:
            DataRhythmsSection()
                .accessibilityElement(children: .contain)
                .accessibilityIdentifier("data.section.rhythms")
                .countsOpen("data.rhythms")
        case .trends:
            DataTrendsSection()
                .accessibilityElement(children: .contain)
                .accessibilityIdentifier("data.section.trends")
                .countsOpen("data.trends")
        case .biomarkers:
            DataBiomarkersSection()
                .accessibilityElement(children: .contain)
                .accessibilityIdentifier("data.section.biomarkers")
                .countsOpen("data.biomarkers")
        case .drivers:
            DataDriversSection()
                .accessibilityElement(children: .contain)
                .accessibilityIdentifier("data.section.drivers")
                .countsOpen("data.drivers")
        }
    }
}
