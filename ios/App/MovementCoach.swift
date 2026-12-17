import Foundation
import HealthKit
import UserNotifications

/// Movement breaks and the walk after a meal, planned on the phone.
///
/// How it works within iOS's background limits (an app gets no timers while closed, and a
/// Watch app can't count steps in the background without a workout session, which would cost
/// battery all day):
///
/// 1. **Plan ahead.** Whenever new steps reach Health -- HealthKit background delivery for step
///    count wakes the app, at most about hourly while closed, sooner while open -- and on each
///    background refresh and app open, `refresh()` finds when you last walked (a step sample of
///    25+ in the last 3 h) and schedules local notifications AHEAD: 50 min after that, then
///    every 50 min while you stay still (at most four), never sooner than 10 min from now.
/// 2. **Skip.** A prompt that would land in a calendar meeting moves to just after it (the
///    box's `GET /day/busy`); none in the quiet hours (21:30-08:00 by default); all cancelled
///    while a night or nap is running or the box knows you're away.
/// 3. **Re-plan when you move.** The next delivery after a walk cancels and re-plans. Because
///    delivery can lag up to an hour, a prompt can still arrive shortly after you moved: that's
///    the price of not running all day.
/// 4. **The wrist.** iOS mirrors the phone's notifications to the Watch (a haptic tap) when the
///    phone is locked and the Watch is on your wrist.
///
/// Meal walk: logging "I just ate" schedules one notification 12 min later ("a 10-minute walk
/// now blunts the sugar spike"); 600+ steps since the meal (Health's deduplicated count)
/// cancel it and mark it done.
///
/// It also sends Health's deduplicated hourly steps and active energy to the box
/// (`POST /apple/shortcut`, kinds `steps_hourly` / `active_energy_hourly`) for the daily
/// movement target (`GET /day/movement`), so a walk the iPhone and the Watch both counted
/// counts once.
final class MovementCoach: @unchecked Sendable {
    static let shared = MovementCoach()

    static let breaksKey = "move.breaks"          // default off: the user turns breaks on
    static let mealWalksKey = "move.mealWalks"    // default on: only after a logged meal
    static let mealWalkedKey = "move.meal.walked"

    private let store = HKHealthStore()
    private let defaults = Store.shared.defaults
    private var center: UNUserNotificationCenter { .current() }
    private let breakPrefix = "sleepctl.move.break."
    private let mealID = "sleepctl.move.meal"
    private let lock = NSLock()
    private var observing = false

    var breaksOn: Bool { defaults.object(forKey: Self.breaksKey) as? Bool ?? false }
    var mealWalksOn: Bool { defaults.object(forKey: Self.mealWalksKey) as? Bool ?? true }

    private var stepType: HKQuantityType? { HKQuantityType.quantityType(forIdentifier: .stepCount) }
    private var energyType: HKQuantityType? { HKQuantityType.quantityType(forIdentifier: .activeEnergyBurned) }

    private static let iso: ISO8601DateFormatter = {
        let f = ISO8601DateFormatter()
        f.formatOptions = [.withInternetDateTime]
        return f
    }()

    // MARK: setup

    /// Steps and active energy from Health, and notifications. Asked from the Today card.
    func requestAccess() async {
        guard HKHealthStore.isHealthDataAvailable() else { return }
        var read = Set<HKObjectType>()
        if let s = stepType { read.insert(s) }
        if let e = energyType { read.insert(e) }
        try? await store.ask(toShare: [], read: read)
        _ = await AlarmNotifications.shared.requestPermission()
        start()
        await refresh(force: true)
    }

    /// At launch (HealthKit relaunches the app in the background for new steps): listen.
    func start() {
        guard HKHealthStore.isHealthDataAvailable(), let t = stepType else { return }
        lock.lock()
        if observing { lock.unlock(); return }
        observing = true
        lock.unlock()
        let q = HKObserverQuery(sampleType: t, predicate: nil) { [weak self] _, done, err in
            guard err == nil, let self else { done(); return }
            Task {
                await self.refresh()
                done()
            }
        }
        store.execute(q)
        store.enableBackgroundDelivery(for: t, frequency: .hourly) { _, _ in }
    }

    // MARK: the work

    /// Upload hourly totals, check the meal walk, re-plan the break prompts.
    func refresh(force: Bool = false) async {
        // the morning / evening check-ins are planned on the same occasions: the app opening,
        // a background refresh, new steps (App/CheckinNotifications.swift)
        await CheckinNotifications.shared.plan()
        guard HKHealthStore.isHealthDataAvailable() else { return }
        await uploadHourly(force: force)
        let now = Date()
        let busy = await busyInfo()
        await checkMealWalk(now: now)
        await planBreaks(now: now, busy: busy)
    }

    /// "I just ate" (Today tab): the walk prompt ~12 min later.
    func mealLogged(at: Date = Date()) {
        guard mealWalksOn else { return }
        defaults.set(at, forKey: "move.meal.at")
        Task {
            let busy = await self.busyInfo()
            if busy?.sleeping == true { return }
            guard let t = MovementPlanner.mealWalkPrompt(
                mealAt: at, afterMin: busy?.walkAfterMealMin ?? MovementPlanner.mealWalkMinutes,
                busy: MovementPlanner.blocks(busy?.busy),
                quietStart: busy?.quiet?.start ?? MovementPlanner.defaultQuietStart,
                quietEnd: busy?.quiet?.end ?? MovementPlanner.defaultQuietEnd) else { return }
            // the notification centre's quiet hours and daily cap (Settings > Notifications)
            var ledger = LocalNudges.ledger()
            guard !LocalNudges.allowed([t], ledger: ledger).isEmpty else { return }
            ledger.record(id: self.mealID, at: t, now: Date())
            LocalNudges.save(ledger)
            self.schedule(id: self.mealID, at: t, title: "Walk after your meal",
                     body: "A 10-minute walk now blunts the sugar spike.")
        }
    }

    /// Undo of "Meal" (the one-tap bar): no walk prompt for a meal that wasn't eaten.
    func mealUndone() {
        center.removePendingNotificationRequests(withIdentifiers: [mealID])
        defaults.removeObject(forKey: "move.meal.at")
        var ledger = LocalNudges.ledger()
        ledger.dropPending(prefix: mealID, now: Date())
        LocalNudges.save(ledger)
    }

    /// Steps today so far, Health's deduplicated count (the card shows it live).
    func stepsToday() async -> Double? {
        guard HKHealthStore.isHealthDataAvailable() else { return nil }
        let now = Date()
        let v = await stepsBetween(Calendar.current.startOfDay(for: now), now)
        return v > 0 ? v : nil
    }

    private func checkMealWalk(now: Date) async {
        guard let at = defaults.object(forKey: "move.meal.at") as? Date else { return }
        if now.timeIntervalSince(at) > 90 * 60 {
            defaults.removeObject(forKey: "move.meal.at")
            return
        }
        let steps = await stepsBetween(at, now)
        if steps >= MovementPlanner.walkDoneSteps {
            center.removePendingNotificationRequests(withIdentifiers: [mealID])
            defaults.set(at, forKey: Self.mealWalkedKey)
            defaults.removeObject(forKey: "move.meal.at")
        }
    }

    private func planBreaks(now: Date, busy: MoveDayBusy?) async {
        let old = await center.pendingNotificationRequests()
            .map { $0.identifier }
            .filter { $0.hasPrefix(breakPrefix) }
        center.removePendingNotificationRequests(withIdentifiers: old)
        var ledger = LocalNudges.ledger(now: now)
        ledger.dropPending(prefix: breakPrefix, now: now)
        LocalNudges.save(ledger)
        guard breaksOn else { return }
        if busy?.sleeping == true || busy?.away == true { return }
        if Store.shared.lastStatus?.isSessionRunning == true { return }
        let last = await lastMoved(now: now) ?? now
        let sit = busy?.sitMin ?? MovementPlanner.sitMinutes
        let times = MovementPlanner.breakPrompts(
            lastMove: last, now: now, sitMin: sit, repeatMin: sit,
            busy: MovementPlanner.blocks(busy?.busy),
            quietStart: busy?.quiet?.start ?? MovementPlanner.defaultQuietStart,
            quietEnd: busy?.quiet?.end ?? MovementPlanner.defaultQuietEnd)
        let walk = Int(busy?.breakMin ?? 2)
        // the notification centre's quiet hours and daily cap (Settings > Notifications)
        let allowed = LocalNudges.allowed(times, ledger: ledger, now: now)
        for (i, t) in allowed.enumerated() {
            let id = breakPrefix + String(i)
            schedule(id: id, at: t, title: "Time to move",
                     body: "You've been still for about \(Int(sit)) minutes. Stand up and walk for \(walk) minutes.")
            ledger.record(id: id, at: t, now: now)
        }
        LocalNudges.save(ledger)
    }

    /// Today's busy blocks / quiet hours / asleep / away from the box; the last answer from
    /// today when the box can't be reached.
    private func busyInfo() async -> MoveDayBusy? {
        if let b = try? await APIClient.shared.moveDayBusy() {
            if let d = try? JSONEncoder().encode(b) { defaults.set(d, forKey: "move.busy") }
            return b
        }
        guard let d = defaults.data(forKey: "move.busy"),
              let b = try? JSONDecoder().decode(MoveDayBusy.self, from: d),
              b.date == Self.dayString(Date()) else { return nil }
        return b
    }

    private static func dayString(_ d: Date) -> String {
        let f = DateFormatter()
        f.locale = Locale(identifier: "en_US_POSIX")
        f.dateFormat = "yyyy-MM-dd"
        return f.string(from: d)
    }

    // MARK: Health

    /// End of the latest step sample of 25+ in the last 3 h (nil: none -- start counting now).
    private func lastMoved(now: Date) async -> Date? {
        guard let t = stepType else { return nil }
        let pred = HKQuery.predicateForSamples(withStart: now.addingTimeInterval(-3 * 3600), end: now)
        let sort = NSSortDescriptor(key: HKSampleSortIdentifierEndDate, ascending: false)
        let samples: [HKSample] = await withCheckedContinuation { cont in
            let q = HKSampleQuery(sampleType: t, predicate: pred, limit: 200,
                                  sortDescriptors: [sort]) { _, s, _ in
                cont.resume(returning: s ?? [])
            }
            store.execute(q)
        }
        let moved = samples.compactMap { $0 as? HKQuantitySample }.first {
            $0.quantity.doubleValue(for: .count()) >= MovementPlanner.movedSteps
        }
        return moved?.endDate
    }

    private func stepsBetween(_ a: Date, _ b: Date) async -> Double {
        guard let t = stepType, b > a else { return 0 }
        let pred = HKQuery.predicateForSamples(withStart: a, end: b, options: .strictStartDate)
        return await withCheckedContinuation { cont in
            let q = HKStatisticsQuery(quantityType: t, quantitySamplePredicate: pred,
                                      options: .cumulativeSum) { _, s, _ in
                cont.resume(returning: s?.sumQuantity()?.doubleValue(for: .count()) ?? 0)
            }
            store.execute(q)
        }
    }

    /// Hourly sums (Health's statistics: each step counted once across iPhone and Watch).
    private func hourly(_ type: HKQuantityType, unit: HKUnit, from start: Date) async -> [(Date, Double)] {
        let now = Date()
        var every = DateComponents()
        every.hour = 1
        let anchor = Calendar.current.startOfDay(for: start)
        let pred = HKQuery.predicateForSamples(withStart: start, end: now)
        return await withCheckedContinuation { cont in
            let q = HKStatisticsCollectionQuery(quantityType: type, quantitySamplePredicate: pred,
                                                options: .cumulativeSum, anchorDate: anchor,
                                                intervalComponents: every)
            q.initialResultsHandler = { _, results, _ in
                var out: [(Date, Double)] = []
                results?.enumerateStatistics(from: start, to: now) { s, _ in
                    if let v = s.sumQuantity()?.doubleValue(for: unit), v > 0 {
                        out.append((s.startDate, v))
                    }
                }
                cont.resume(returning: out)
            }
            store.execute(q)
        }
    }

    /// The last 2 days' hours (28 on the first run), at most every 20 min.
    private func uploadHourly(force: Bool) async {
        let last = defaults.object(forKey: "move.upload.last") as? Date
        if !force, let last, Date().timeIntervalSince(last) < 20 * 60 { return }
        let today = Calendar.current.startOfDay(for: Date())
        guard let start = Calendar.current.date(byAdding: .day, value: last == nil ? -28 : -2,
                                                to: today) else { return }
        let kinds: [(HKQuantityType?, String, HKUnit)] = [
            (stepType, "steps_hourly", HKUnit.count()),
            (energyType, "active_energy_hourly", HKUnit.kilocalorie()),
        ]
        var ok = true
        for (type, kind, unit) in kinds {
            guard let type else { continue }
            let buckets = await hourly(type, unit: unit, from: start)
            if buckets.isEmpty { continue }
            let starts = buckets.map { Self.iso.string(from: $0.0) }
            let values = buckets.map { String(format: "%.0f", $0.1) }
            var i = 0
            while i < starts.count {
                let j = min(i + 500, starts.count)
                do {
                    _ = try await APIClient.shared.ingestHealth(kind: kind, starts: Array(starts[i..<j]),
                                                                ends: nil, values: Array(values[i..<j]),
                                                                source: "Health (hourly)")
                } catch {
                    ok = false
                }
                i = j
            }
        }
        if ok { defaults.set(Date(), forKey: "move.upload.last") }
    }

    // MARK: notifications

    private func schedule(id: String, at date: Date, title: String, body: String) {
        let c = UNMutableNotificationContent()
        c.title = title
        c.body = body
        c.sound = .default
        c.threadIdentifier = "movement"
        c.interruptionLevel = .active
        let comps = Calendar.current.dateComponents([.year, .month, .day, .hour, .minute, .second],
                                                    from: date)
        let trigger = UNCalendarNotificationTrigger(dateMatching: comps, repeats: false)
        center.add(UNNotificationRequest(identifier: id, content: c, trigger: trigger))
    }
}
