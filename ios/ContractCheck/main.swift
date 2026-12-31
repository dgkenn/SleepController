import Foundation
#if canImport(FoundationNetworking)
import FoundationNetworking
#endif

// The API contract check (ios/scripts/contract_check.sh): the app's own shared code (ios/Shared:
// the models, the decoders and APIClient), compiled for Linux, reads every screen's endpoint
// from the REAL box API running on a synthetic history (ios/scripts/fake_box.py --history).
// A read that fails or does not decode is what the app would show as "unavailable" or an error.
// Not part of the app (project.yml never lists this folder).

let base = CommandLine.arguments.count > 1 ? CommandLine.arguments[1] : "http://127.0.0.1:8000"
let api = APIClient.shared
api.store.localURL = base
api.store.remoteURL = ""

nonisolated(unsafe) var failures: [String] = []
nonisolated(unsafe) var passes = 0

func check<T>(_ name: String, _ body: () async throws -> T) async -> T? {
    do {
        let v = try await body()
        passes += 1
        print("PASS \(name)")
        return v
    } catch {
        let why = String(describing: error).prefix(400)
        failures.append("\(name): \(why)")
        print("FAIL \(name): \(why)")
        return nil
    }
}

_ = await check("GET /status") { try await api.status() }
_ = await check("GET /status night_source") {
    let data = try await api.request("GET", "/status")
    guard NightSourceStatus.parse(statusBody: data) != nil else { throw APIError.http(0, "no night_source line") }
}
_ = await check("GET /armband/backup") {
    let data = try await api.request("GET", "/armband/backup")
    guard ArmbandBackup.parse(data) != nil else { throw APIError.http(0, "unreadable") }
}
_ = await check("GET /coverage") { try await api.coverage() }
let nights = await check("GET /nights (recent)") { try await api.nights() }
_ = await check("GET /nights (history)") { try await api.nightHistory() }
let night = nights?.first?.date.map { String($0.prefix(10)) }

// the Data tab, section by section
let bm = await check("Data · Biomarkers") { try await api.biomarkers() }
if let key = bm?.markers?.first?.key {
    _ = await check("Data · Biomarker detail (\(key))") { try await api.biomarker(key: key) }
}
if let n = night {
    let marked = await check("POST /nights/{date}/shared") { try await api.markSharedNight(n, true) }
    let read = await check("GET /nights/{date}/shared") { try await api.sharedNight(n) }
    if marked?.shared != true || read?.why != "you" { fatalError("a shared night did not stick") }
    _ = await check("POST /nights/{date}/shared (off)") { try await api.markSharedNight(n, false) }
}
_ = await check("Data · Last night") { try await api.lastNightReport() }
if let n = night {
    _ = await check("Data · A past night (\(n))") { try await api.lastNightReport(date: n) }
    _ = await check("Data · Night samples (\(n))") { try await api.nightSamples(date: n) }
}
struct Empty: Error, CustomStringConvertible { let description: String }
// last night's timeline must have something in every lane (the same checks as the app's own
// BoxDataFlowTests, which only runs on a simulator)
_ = await check("Data · Night timeline") { () -> String in
    let r = try await api.nightTimeline()
    guard let t = NightTimelineMath.prepare(r) else { throw Empty(description: "last night has no timeline") }
    var missing: [String] = []
    if !t.hasStages { missing.append("stages") }
    if t.hr.isEmpty { missing.append("heart rate") }
    if t.bed.isEmpty { missing.append("bed surface") }
    if t.target.isEmpty { missing.append("what the bed was set to") }
    if t.movement.isEmpty { missing.append("movement") }
    if !t.markers.contains(where: { $0.kind == .awakening }) { missing.append("the awakening") }
    if !t.markers.contains(where: { $0.kind == .bed }) { missing.append("what the bed did") }
    if !missing.isEmpty {
        throw Empty(description: "night \(r.date ?? "?"): nothing in " + missing.joined(separator: ", "))
    }
    return "\(t.count) min"
}
_ = await check("Data · Today") { try await api.todayReport() }
for d in [7, 30, 90, 365] {
    _ = await check("Data · Trends \(d) days") { try await api.trendsReport(days: d) }
}
_ = await check("Data · What moves you") { try await api.driversReport() }
_ = await check("Data · Records") { try await api.recordsReport() }
_ = await check("Data · Summary") { try await api.dataSummary() }
// the saved copy: every reply the Data tab keeps on disk decodes from the bytes it was kept as,
// and none is the box's "still computing" placeholder (the box is seeded)
for key in DataCacheKey.allCases where key != .trends {
    _ = await check("Data · saved copy of \(key.rawValue)") { () -> Bool in
        switch key {
        case .summary: _ = try await api.savedRead(DataSummary.self, path: key.path)
        case .lastNight: _ = try await api.savedRead(LastNightReport.self, path: key.path)
        case .biomarkers: _ = try await api.savedRead(BiomarkersReport.self, path: key.path)
        case .drivers: _ = try await api.savedRead(DriversReport.self, path: key.path)
        case .scorecard:
            do { _ = try await api.savedRead(Scorecard.self, path: key.path) }
            catch let e as APIError where e.endpointMissing {}
        case .trends: break
        }
        return true
    }
}
_ = await check("Data · saved copy of trends (90 days, not a placeholder)") { () -> Bool in
    let got = try await api.savedRead(TrendsReport.self, path: DataCacheKey.trends.path + "?days=90")
    guard !DataCache.isPlaceholder(got.raw) else { throw APIError.decoding("placeholder") }
    return true
}
for d in [14, 30, 90] {
    _ = await check("Data · Rhythms \(d) days") { try await api.profiles(days: d) }
}
for d in [14, 30, 60] {
    _ = await check("Data · Deviations \(d) days") { try await api.deviations(days: d) }
}
for d in [7, 14, 30] {
    _ = await check("Data · Nights stacked \(d) days") { try await api.stackedNights(days: d) }
}
_ = await check("Data · This week") { try await api.weeks() }
_ = await check("Data · System") { try await api.systemReport() }

// Today tab and the reports
_ = await check("Today · Nap coach") { try await api.napCoach() }
_ = await check("Today · Shower plan") { try await api.showerPlan() }
_ = await check("Today · Air") { try await api.dayAir() }
_ = await check("Today · Caffeine") { try await api.dayCaffeine() }
_ = await check("Today · Daylight") { try await api.dayLight() }
_ = await check("Today · Meals") { try await api.dayMeals() }
_ = await check("Today · Movement") { try await api.dayMovement() }
_ = await check("Today · Busy day") { try await api.moveDayBusy() }
_ = await check("Today · Energy forecast") { try await api.energyForecast() }
_ = await check("Today · Fitness trend") { try await api.fitnessTrend() }
_ = await check("Reports · Monthly") { try await api.monthlyReport() }
_ = await check("Reports · Weekly review") { try await api.weeklyReview() }
_ = await check("Reports · Disruptors") { try await api.disruptors() }
_ = await check("Reports · Alcohol") { try await api.alcoholInsight() }
_ = await check("Reports · Mood") { try await api.moodInsight() }
_ = await check("Sleep window") { try await api.sleepWindow() }
_ = await check("Body clock") { try await api.bodyClock() }
_ = await check("Shift plan (active)") { try await api.activeShiftPlan() }
_ = await check("Check-in status") { try await api.checkinStatus() }
_ = await check("Evening check-in status") { try await api.eveningCheckinStatus() }
_ = await check("Alerts") { try await api.activeAlerts() }
_ = await check("Nudges") { try await api.nudges() }
_ = await check("Hub · Brief") { try await api.brief() }
_ = await check("Hub · Tracked actions") { try await api.trackedActions() }
_ = await check("Hub · Routines") { try await api.routines() }
_ = await check("Notification prefs") { try await api.notificationPrefs() }
let tpls = await check("Experiments · templates") { try await api.experimentTemplates() }
// start one from the first template (a throwaway box), so the list and its analysis have one
if let key = tpls?.first?.key {
    _ = await check("Experiments · start (\(key))") { try await api.startExperiment(key: key) }
}
let exps = await check("Experiments · list") { try await api.experiments() }
if let id = exps?.first?.id {
    _ = await check("Experiments · analysis (\(id))") { try await api.analyzeExperiment(id: id) }
}
// a box without the report answers 404 (the app hides the row): only a bad reply fails
_ = await check("Bed · last night's report") { () -> BedReport? in
    do { return try await api.bedReport() }
    catch let e as APIError where e.endpointMissing { return nil }
}
// an older box has no scorecard, evening check or usage counts (404: the app hides the cards)
_ = await check("Data · Scorecard") { () -> Scorecard? in
    do { return try await api.scorecard() }
    catch let e as APIError where e.endpointMissing { return nil }
}
_ = await check("System · Evening check") { () -> EveningCheck? in
    do { return try await api.eveningCheck() }
    catch let e as APIError where e.endpointMissing { return nil }
}
_ = await check("POST /usage") { () -> String in
    let batch = UsageBatch(day: UsageCounter.day(Date()), counts: ["tab.data": 3, "night.detail": 1])
    do { try await api.sendUsage(batch) }
    catch let e as APIError where e.endpointMissing { return "no endpoint" }
    return "sent"
}
_ = await check("Bed · insight now") { try await api.insightNow().raw }
_ = await check("Bed · insight feed") { try await api.insightFeed(limit: 20).feed }
_ = await check("Watch · today") { try await api.watchToday() }
// split sides: read, then a partial change (a throwaway box) that the box stores and answers with
_ = await check("Bed · sides") { try await api.sides() }
_ = await check("Bed · sides (change stored)") { () -> String in
    let r = try await api.putSides(SidesPatch(split: false, tempF: 71.5))
    guard r.tempF == 71.5, r.split == false else {
        throw Empty(description: "asked temp 71.5 / split off, the box says \(String(describing: r.tempF)) / \(String(describing: r.split))")
    }
    let again = try await api.sides()
    guard again.tempF == 71.5 else { throw Empty(description: "a second read says \(String(describing: again.tempF))") }
    return "stored"
}

print("")
print("\(passes) passed, \(failures.count) failed")
for f in failures { print("  - " + f) }
exit(failures.isEmpty ? 0 : 1)
