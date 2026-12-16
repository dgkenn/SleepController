import Foundation
import Observation

/// The Data tab's sections, in the order of its top control.
enum DataSection: String, CaseIterable, Identifiable {
    case lastNight, today, trends, biomarkers, drivers, records

    var id: String { rawValue }

    var title: String {
        switch self {
        case .lastNight: return "Last night"
        case .today: return "Today"
        case .trends: return "Trends"
        case .biomarkers: return "Biomarkers"
        case .drivers: return "What moves you"
        case .records: return "Records"
        }
    }
}

/// What the Data tab has fetched, kept in memory while the app runs: each section loads when
/// it is first shown, again after 5 minutes, or on pull-to-refresh. A missing endpoint (404,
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

    var section: DataSection = .lastNight
    var trendDays = 90

    var lastNight: LastNightReport?
    var lastNightSegments: [StageSegment] = []
    var today: TodayReport?
    var trends: TrendsReport?
    var trendPoints: [String: [DayPoint]] = [:]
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

    func loadLastNight(force: Bool = false) async {
        guard begin("lastNight", force: force) else { return }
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
            trends = r
            trendPoints = pts
            trendsDays = days
            finish(key, nil)
        } catch {
            finish(key, error)
        }
    }

    var trendsKey: String { "trends.\(trendDays)" }

    func loadBiomarkers(force: Bool = false) async {
        guard begin("biomarkers", force: force) else { return }
        do {
            biomarkers = try await APIClient.shared.biomarkers()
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
            drivers = try await APIClient.shared.driversReport()
            finish("drivers", nil)
        } catch {
            finish("drivers", error)
        }
    }

    func loadRecords(force: Bool = false) async {
        guard begin("records", force: force) else { return }
        do {
            records = try await APIClient.shared.recordsReport()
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
        switch s {
        case .lastNight:
            await loadLastNight(force: true)
            await loadNights(force: true)
        case .today:
            await loadToday(force: true)
        case .trends:
            await loadTrends(force: true)
            await loadNights(force: true)
        case .biomarkers:
            await loadBiomarkers(force: true)
        case .drivers:
            await loadDrivers(force: true)
            await loadNights(force: true)
        case .records:
            await loadRecords(force: true)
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
}
