import Foundation
import Observation

/// The Data tab's sections, in the order of its top control.
enum DataSection: String, CaseIterable, Identifiable {
    case summary, lastNight, rhythms, trends, biomarkers, drivers

    var id: String { rawValue }

    /// A section by name, including the names of sections that were folded into others
    /// (insight links from an older box can still say "today" or "records").
    static func named(_ name: String) -> DataSection? {
        if let s = DataSection(rawValue: name) { return s }
        switch name {
        case "today": return .summary
        case "records": return .trends
        default: return nil
        }
    }

    var title: String {
        switch self {
        case .summary: return "Summary"
        case .lastNight: return "Last night"
        case .rhythms: return "Rhythms"
        case .trends: return "Trends"
        case .biomarkers: return "Biomarkers"
        case .drivers: return "What moves you"
        }
    }
}

/// One event under a trend chart: where (0...1 across the chart), its symbol and its words.
struct TrendMark: Equatable {
    let x: Double
    let symbol: String
    let text: String
    let date: String
}

/// What the Data tab has fetched, kept in memory while the app runs: each section loads when
/// it is first shown, again after 5 minutes, or on pull-to-refresh. Also a night's timeline and
/// report (by date), the System screen's read and the nights history. A missing endpoint (404,
/// a box not updated yet) is "collecting data", not an error. Decoding and the hypnogram's
/// segments are worked out off the main actor (APIClient's functions are not isolated).
@MainActor
@Observable
final class DataCenterStore {
    static let shared = DataCenterStore()

    enum Load: Equatable {
        case idle, loading, ready, missing
        case failed(String)

        var failure: String? {
            if case .failed(let why) = self { return why }
            return nil
        }
    }

    var section: DataSection = .summary
    var trendDays = 90

    /// GET /datacenter/summary: the verdict, what is outside the usual, what waits and why, and
    /// the freshness of every section. nil on a box without it (the sections still work).
    var summary: DataSummary?
    /// Last night: tiles that match your usual are hidden until "Show all"
    var lastNightShowAll = false
    /// Patterns (top of Trends): each loads on its own, with its geometry worked out off the main actor
    var deviationLayout: DeviationLayout?
    /// each deviation row's kind ("biomarker" / "night") by row key
    var deviationKinds: [String: String] = [:]
    var stackedLayout: StackedNightLayout?
    var weekLayout: WeekCompareLayout?
    /// event marks under each trend chart, by metric id
    var trendMarks: [String: [TrendMark]] = [:]
    /// each driver finding's dot plot, by its index in `drivers.findings`
    var driverLayouts: [Int: DriverDotsLayout] = [:]
    /// GET /datacenter/profiles?days=: the rhythms, with each chart's geometry worked out when
    /// the reply arrives (by signal key)
    var profiles: [SignalProfile] = []
    var profileLayouts: [String: ProfileLayout] = [:]
    var rhythmDays = 30
    var rhythmKey: String?
    /// the span `profiles` holds
    private(set) var profilesDays: Int?
    /// the biomarkers in three buckets, worked out when the reply arrives
    var markersOutside: [Biomarker] = []
    var markersInRange: [Biomarker] = []
    var markersWaiting: [Biomarker] = []

    var lastNight: LastNightReport?
    var lastNightSegments: [StageSegment] = []
    var today: TodayReport?
    var trends: TrendsReport?
    var trendPoints: [String: [DayPoint]] = [:]
    /// each trend's sparkline, thinned and scaled when the reply arrives
    var trendSparks: [String: SparkLayout] = [:]
    /// your usual range for each measure (Records, else Trends), by `DCKey.norm` of its key
    var usuals: [String: MetricUsual] = [:]
    /// a night's minute-by-minute timeline, by night date (the last few opened)
    var timelines: [String: NightTimeline] = [:]
    /// a past night's report (opened from Records, the nights list, History), by night date
    var nightReports: [String: LastNightReport] = [:]
    private var nightOrder: [String] = []
    /// GET /datacenter/system, and the same as the screen's rows
    var system: SystemReport?
    var systemScreen: SystemScreen?
    /// the last 90 nights, newest first (System > Nights)
    var history: [NightBrief] = []
    /// the span `trends` holds
    private(set) var trendsDays: Int?
    var biomarkers: BiomarkersReport?
    var drivers: DriversReport?
    var records: RecordsReport?
    /// /biomarkers/{key}?days=90, by key
    var series: [String: [DayPoint]] = [:]
    var seriesBaseline: [String: DCBaseline] = [:]

    // the classic reports (the old Sleep tab): recent nights, disruptors, the week
    var nights: [NightBrief] = []
    var disruptors: DisruptorReport?
    var week: WeeklyReview?
    /// this week against last week, worked out when the nights arrive (not in a body)
    var weekTrends: [Trend] = []

    private(set) var states: [String: Load] = [:]
    private var loadedAt: [String: Date] = [:]
    private let maxAge: TimeInterval = 300

    private init() {}

    func state(_ key: String) -> Load { states[key] ?? .idle }

    /// Should this load run? Marks it loading when it should.
    private func begin(_ key: String, force: Bool) -> Bool {
        if state(key) == .loading { return false }
        if !force, let at = loadedAt[key], Date().timeIntervalSince(at) < maxAge {
            let s = state(key)
            if s == .ready || s == .missing { return false }
        }
        states[key] = .loading
        return true
    }

    private func finish(_ key: String, _ error: Error?) {
        guard let error else {
            states[key] = .ready
            loadedAt[key] = Date()
            return
        }
        if Task.isCancelled || error is CancellationError {
            // the section was left before the reply came: try again next time it shows
            states[key] = .idle
            return
        }
        if let api = error as? APIError, case .http(let code, _) = api,
           code == 404 || code == 405 || code == 501 {
            states[key] = .missing
            loadedAt[key] = Date()
            return
        }
        states[key] = .failed(error.localizedDescription)
    }

    // MARK: loads

    func loadSummary(force: Bool = false) async {
        guard begin("summary", force: force) else { return }
        do {
            summary = try await APIClient.shared.dataSummary()
            finish("summary", nil)
        } catch {
            finish("summary", error)
        }
    }

    /// The summary's status for one section ("lastNight", "rhythms", ...), if the box sent one.
    func status(_ section: String) -> SectionStatus? { summary?.status(for: section) }

    /// Why a section is empty and when it will fill: its pending status, else `fallback`.
    func waiting(_ section: String, fallback: String) -> (why: String, when: String?) {
        if let st = status(section), let why = st.why,
           !why.trimmingCharacters(in: .whitespaces).isEmpty {
            return (why, st.when)
        }
        return (fallback, nil)
    }

    var rhythmsKey: String { "rhythms.\(rhythmDays)" }

    func loadProfiles(force: Bool = false) async {
        let days = rhythmDays
        let key = "rhythms.\(days)"
        // one span is kept: coming back to another span fetches it again
        guard begin(key, force: force || profilesDays != days) else { return }
        do {
            let r = try await APIClient.shared.profiles(days: days)
            let list: [SignalProfile] = r.profiles ?? []
            let layouts = await Self.layouts(of: list)
            profiles = list
            profileLayouts = layouts
            profilesDays = days
            if rhythmKey == nil || !list.contains(where: { (p: SignalProfile) -> Bool in p.id == rhythmKey }) {
                rhythmKey = list.first?.id
            }
            finish(key, nil)
        } catch {
            finish(key, error)
        }
    }

    func loadLastNight(force: Bool = false) async {
        if begin("lastNight", force: force) {
            do {
                let r = try await APIClient.shared.lastNightReport(date: nil)
                let segs = await DataCenterMath.segmentsAsync(r)
                lastNight = r
                lastNightSegments = segs
                finish("lastNight", nil)
            } catch {
                finish("lastNight", error)
            }
        }
        // its timeline too (kept for the last few nights opened: fetched again if it was dropped)
        if let d = lastNight?.date, d.count >= 10 {
            await loadTimeline(date: String(d.prefix(10)), force: force)
        }
    }

    /// A night's report, whichever way it was loaded.
    func report(for date: String) -> LastNightReport? {
        if let r = nightReports[date] { return r }
        if let r = lastNight, let d = r.date, d.hasPrefix(date), !date.isEmpty { return r }
        return nil
    }

    /// A past night in full: its report and its timeline.
    func loadNight(date: String, force: Bool = false) async {
        guard date.count >= 10 else { return }
        let key = "night." + date
        if report(for: date) != nil && !force {
            if state(key) == .idle { states[key] = .ready }
        } else if begin(key, force: force) {
            do {
                let r = try await APIClient.shared.lastNightReport(date: date)
                nightReports[date] = r
                remember(date)
                finish(key, nil)
            } catch {
                finish(key, error)
            }
        }
        await loadTimeline(date: date, force: force)
    }

    /// GET /datacenter/night-timeline?date= (from the night's samples on a box without it),
    /// thinned for the charts off the main actor.
    func loadTimeline(date: String, force: Bool = false) async {
        let key = "timeline." + date
        guard begin(key, force: force) else { return }
        do {
            let t = try await Self.timeline(date: date, report: report(for: date))
            timelines[date] = t
            remember(date)
            finish(key, nil)
        } catch {
            finish(key, error)
        }
    }

    /// The last few nights opened stay in memory; older ones are fetched again.
    private func remember(_ date: String) {
        nightOrder.removeAll { (d: String) -> Bool in d == date }
        nightOrder.append(date)
        while nightOrder.count > 6 {
            let old = nightOrder.removeFirst()
            timelines[old] = nil
            nightReports[old] = nil
            states["timeline." + old] = nil
            states["night." + old] = nil
        }
    }

    func loadSystem(force: Bool = false) async {
        guard begin("system", force: force) else { return }
        do {
            let r = try await APIClient.shared.systemReport()
            let screen = await Self.screen(of: r)
            system = r
            systemScreen = screen
            finish("system", nil)
        } catch {
            finish("system", error)
        }
    }

    func loadHistory(force: Bool = false) async {
        guard begin("history", force: force) else { return }
        do {
            let list = try await APIClient.shared.nightHistory(limit: 90)
            history = list.sorted { (a: NightBrief, b: NightBrief) -> Bool in (a.date ?? "") > (b.date ?? "") }
            finish("history", nil)
        } catch {
            finish("history", error)
        }
    }

    func loadToday(force: Bool = false) async {
        guard begin("today", force: force) else { return }
        do {
            today = try await APIClient.shared.todayReport()
            finish("today", nil)
        } catch {
            finish("today", error)
        }
    }

    func loadTrends(force: Bool = false) async {
        let days = trendDays
        let key = "trends.\(days)"
        // one span is kept: coming back to another span fetches it again
        guard begin(key, force: force || trendsDays != days) else { return }
        do {
            let r = try await APIClient.shared.trendsReport(days: days)
            let pts = await Self.points(of: r)
            let sparks = await Self.sparks(of: r, points: pts)
            let marks = await Self.marks(of: r)
            trends = r
            trendPoints = pts
            trendSparks = sparks
            trendMarks = marks
            trendsDays = days
            usuals = MetricGrammar.usuals(records: records, trends: r)
            finish(key, nil)
        } catch {
            finish(key, error)
        }
    }

    func loadDeviations(force: Bool = false) async {
        guard begin("deviations", force: force) else { return }
        do {
            let r = try await APIClient.shared.deviations(days: 30)
            let layout = await Self.deviations(of: r)
            var kinds: [String: String] = [:]
            for row in r.rows ?? [] { kinds[row.id] = row.kind ?? "" }
            deviationLayout = layout
            deviationKinds = kinds
            finish("deviations", nil)
        } catch {
            finish("deviations", error)
        }
    }

    func loadStacked(force: Bool = false) async {
        guard begin("stacked", force: force) else { return }
        do {
            let r = try await APIClient.shared.stackedNights(days: 14)
            let layout = await Self.stacked(of: r)
            stackedLayout = layout
            finish("stacked", nil)
        } catch {
            finish("stacked", error)
        }
    }

    func loadWeeks(force: Bool = false) async {
        guard begin("weeks", force: force) else { return }
        do {
            let r = try await APIClient.shared.weeks()
            let layout = await Self.weeks(of: r)
            weekLayout = layout
            finish("weeks", nil)
        } catch {
            finish("weeks", error)
        }
    }

    var trendsKey: String { "trends.\(trendDays)" }

    func loadBiomarkers(force: Bool = false) async {
        guard begin("biomarkers", force: force) else { return }
        do {
            let r = try await APIClient.shared.biomarkers()
            let split = await Self.buckets(of: r.markers ?? [])
            biomarkers = r
            markersOutside = split.outside
            markersInRange = split.inRange
            markersWaiting = split.waiting
            finish("biomarkers", nil)
        } catch {
            finish("biomarkers", error)
        }
    }

    func loadSeries(key: String, force: Bool = false) async {
        let k = "series." + key
        guard begin(k, force: force) else { return }
        do {
            let r = try await APIClient.shared.biomarker(key: key, days: 90)
            let pts = await Self.points(of: r.series)
            series[key] = pts
            if let b = r.baseline { seriesBaseline[key] = b }
            finish(k, nil)
        } catch {
            finish(k, error)
        }
    }

    func loadDrivers(force: Bool = false) async {
        guard begin("drivers", force: force) else { return }
        do {
            let r = try await APIClient.shared.driversReport()
            let dots = await Self.dotLayouts(of: r)
            drivers = r
            driverLayouts = dots
            finish("drivers", nil)
        } catch {
            finish("drivers", error)
        }
    }

    func loadRecords(force: Bool = false) async {
        guard begin("records", force: force) else { return }
        do {
            let r = try await APIClient.shared.recordsReport()
            records = r
            usuals = MetricGrammar.usuals(records: r, trends: trends)
            finish("records", nil)
        } catch {
            finish("records", error)
        }
    }

    /// The old Sleep tab's data: 21 nights, the disruptor analysis, the week's review.
    func loadNights(force: Bool = false) async {
        guard begin("nights", force: force) else { return }
        do {
            let list = try await APIClient.shared.nights(limit: 21)
            let sorted = list.sorted { (a: NightBrief, b: NightBrief) -> Bool in (a.date ?? "") < (b.date ?? "") }
            nights = sorted
            weekTrends = Trends.weekOverWeek(sorted)
            disruptors = try? await APIClient.shared.disruptors()
            week = try? await APIClient.shared.weeklyReview()
            finish("nights", nil)
        } catch {
            finish("nights", error)
        }
    }

    /// Pull-to-refresh: the section showing, fetched again.
    func refresh(_ s: DataSection) async {
        await loadSummary(force: true)
        switch s {
        case .summary:
            break
        case .lastNight:
            await loadLastNight(force: true)
            await loadNights(force: true)
        case .rhythms:
            await loadProfiles(force: true)
        case .trends:
            await loadTrends(force: true)
            await loadNights(force: true)
            await loadRecords(force: true)
            await loadDeviations(force: true)
            await loadStacked(force: true)
            await loadWeeks(force: true)
        case .biomarkers:
            await loadBiomarkers(force: true)
        case .drivers:
            await loadDrivers(force: true)
            await loadNights(force: true)
        }
    }

    // MARK: off the main actor

    nonisolated private static func points(of r: TrendsReport) async -> [String: [DayPoint]] {
        var out: [String: [DayPoint]] = [:]
        for m in r.metrics ?? [] {
            out[m.id] = DataCenterMath.points(m.series)
        }
        return out
    }

    nonisolated private static func points(of s: [DCDayValue]?) async -> [DayPoint] {
        DataCenterMath.points(s)
    }

    nonisolated private static func sparks(of r: TrendsReport, points: [String: [DayPoint]]) async
        -> [String: SparkLayout] {
        var out: [String: SparkLayout] = [:]
        for m in r.metrics ?? [] {
            let values: [Double] = (points[m.id] ?? []).map { (p: DayPoint) -> Double in p.value }
            out[m.id] = MetricGrammar.spark(values, low: m.baseline?.low, high: m.baseline?.high)
        }
        return out
    }

    nonisolated private static func marks(of r: TrendsReport) async -> [String: [TrendMark]] {
        let events: [TrendEvent] = r.events ?? []
        var out: [String: [TrendMark]] = [:]
        guard !events.isEmpty else { return out }
        for m in r.metrics ?? [] {
            let dates: [String] = (m.series ?? []).compactMap { (d: DCDayValue) -> String? in d.date }
            let placed: [(event: TrendEvent, x: Double)] = events.marks(dates: dates)
            if placed.isEmpty { continue }
            out[m.id] = placed.map { (p: (event: TrendEvent, x: Double)) -> TrendMark in
                TrendMark(x: p.x, symbol: p.event.symbol, text: p.event.text, date: p.event.date ?? "")
            }
        }
        return out
    }

    nonisolated private static func deviations(of r: DeviationReport) async -> DeviationLayout {
        DeviationLayout.make(r)
    }

    nonisolated private static func stacked(of r: StackedNightsReport) async -> StackedNightLayout {
        StackedNightLayout.make(r)
    }

    nonisolated private static func weeks(of r: WeekReport) async -> WeekCompareLayout {
        WeekCompareLayout.make(r)
    }

    nonisolated private static func dotLayouts(of r: DriversReport) async -> [Int: DriverDotsLayout] {
        var out: [Int: DriverDotsLayout] = [:]
        for (i, f) in (r.findings ?? []).enumerated() { out[i] = DriverDotsLayout.make(f) }
        return out
    }

    nonisolated private static func layouts(of list: [SignalProfile]) async -> [String: ProfileLayout] {
        var out: [String: ProfileLayout] = [:]
        for p in list { out[p.id] = ProfileLayout.make(p) }
        return out
    }

    nonisolated private static func buckets(of markers: [Biomarker]) async
        -> (outside: [Biomarker], inRange: [Biomarker], waiting: [Biomarker]) {
        BiomarkerBuckets.split(markers)
    }

    nonisolated private static func screen(of r: SystemReport) async -> SystemScreen {
        SystemMath.screen(r)
    }

    nonisolated private static func timeline(date: String, report: LastNightReport?) async throws
        -> NightTimeline? {
        do {
            let r = try await APIClient.shared.nightTimeline(date: date)
            return NightTimelineMath.prepare(r)
        } catch let e as APIError {
            // a box without the endpoint yet: the same night from its samples
            guard case .http(let code, _) = e, code == 404 || code == 405 else { throw e }
            let samples = try await APIClient.shared.nightSamples(date: date)
            let base: Date? = DataCenterMath.moment(report?.inBed?.start)
            let r = NightTimelineMath.reply(fromSamples: samples, date: date,
                                            awakenings: report?.awakenings ?? [], base: base)
            return NightTimelineMath.prepare(r)
        }
    }
}
