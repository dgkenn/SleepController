import Foundation
import HealthKit
import Observation
import UserNotifications
import WatchConnectivity
import WatchKit

/// Daytime stress breathing: when the Watch's own heart rate stays up while you sit still
/// (Shared/StressCheck.swift decides), a notification offers "2 minutes of slow breathing?";
/// tapping it opens the breathing session in its daytime form (no bed warmth).
///
/// How it wakes up without a workout running (both are budgeted by watchOS, docs/WELLNESS.md):
///   * an `HKObserverQuery` on heart rate with background delivery: new readings wake the app;
///   * a `WKApplicationRefreshBackgroundTask` every ~20 minutes as a backstop.
/// Off during workouts (the HR readings are tagged "active" and steps rise), the hour after
/// one, a night session, 21:00-08:00, after three prompts a day, and for two hours after
/// "Not now". A Work / Do Not Disturb Focus holds the notification back like any other.
@Observable
final class WatchStressCoach: NSObject, UNUserNotificationCenterDelegate, @unchecked Sendable {
    static let shared = WatchStressCoach()

    /// Set when the notification is tapped; the home view opens the breathing session.
    var showBreathe = false
    var lastDecision: String?

    static let category = "STRESS_BREATHE"
    static let actionBreathe = "BREATHE"
    static let actionLater = "LATER"
    private static let promptsKey = "stress.prompts"
    private static let snoozeKey = "stress.snoozedUntil"
    private static let enabledKey = "stress.enabled"
    private static let refreshEvery: TimeInterval = 20 * 60

    private let store = HKHealthStore()
    @ObservationIgnored private var observer: HKObserverQuery?
    @ObservationIgnored private var checking = false

    var enabled: Bool {
        get { UserDefaults.standard.object(forKey: Self.enabledKey) as? Bool ?? true }
        set { UserDefaults.standard.set(newValue, forKey: Self.enabledKey) }
    }

    /// From `WatchAppDelegate.applicationDidFinishLaunching`.
    @MainActor
    func activate() {
        let center = UNUserNotificationCenter.current()
        center.delegate = self
        let breathe = UNNotificationAction(identifier: Self.actionBreathe, title: "Breathe 2 min",
                                           options: [.foreground])
        let later = UNNotificationAction(identifier: Self.actionLater, title: "Not now", options: [])
        center.setNotificationCategories([
            UNNotificationCategory(identifier: Self.category, actions: [breathe, later],
                                   intentIdentifiers: [], options: []),
        ])
        // Under the UI tests (a simulated box) the permission sheets would cover the app and
        // swallow every tap (2026-12-15: every Watch screen test failed behind them).
        guard Store.testBox == nil, enabled else { return }
        Task {
            _ = try? await center.requestAuthorization(options: [.alert, .sound])
            await self.startObserving()
        }
        scheduleRefresh()
    }

    // MARK: waking up

    private func startObserving() async {
        guard HKHealthStore.isHealthDataAvailable(), observer == nil else { return }
        let hr = HKQuantityType(.heartRate)
        let read: Set<HKObjectType> = [hr, HKQuantityType(.restingHeartRate),
                                       HKQuantityType(.stepCount), HKObjectType.workoutType()]
        do {
            try await store.ask(toShare: [], read: read)
        } catch {
            return
        }
        let q = HKObserverQuery(sampleType: hr, predicate: nil) { [weak self] _, completion, error in
            guard error == nil, let self else {
                completion()
                return
            }
            Task {
                await self.check()
                completion()
            }
        }
        store.execute(q)
        observer = q
        // watchOS clamps the frequency to its background budget.
        try? await store.enableBackgroundDelivery(for: hr, frequency: .immediate)
    }

    @MainActor
    func scheduleRefresh() {
        WKApplication.shared().scheduleBackgroundRefresh(
            withPreferredDate: Date().addingTimeInterval(Self.refreshEvery), userInfo: nil) { _ in }
    }

    /// From `WatchAppDelegate.handle(_:)`.
    @MainActor
    func handle(_ tasks: Set<WKRefreshBackgroundTask>) {
        for task in tasks {
            if let refresh = task as? WKApplicationRefreshBackgroundTask {
                Task {
                    await WatchBatteryReport.shared.reportIfDue()   // the box warns about the charge
                    await self.check()
                    self.scheduleRefresh()
                    refresh.setTaskCompletedWithSnapshot(false)
                }
            } else if let wc = task as? WKWatchConnectivityRefreshBackgroundTask {
                // let the phone's settings arrive before the app is suspended again
                Task {
                    for _ in 0..<20 where WCSession.isSupported() && WCSession.default.hasContentPending {
                        try? await Task.sleep(nanoseconds: 500_000_000)
                    }
                    wc.setTaskCompletedWithSnapshot(false)
                }
            } else {
                task.setTaskCompletedWithSnapshot(false)
            }
        }
    }

    // MARK: the check

    func check(now: Date = Date()) async {
        guard enabled, !checking else { return }
        checking = true
        defer { checking = false }
        let lo = now.addingTimeInterval(-StressCheck.windowMin * 60)
        let samples = await heartRate(from: lo, to: now)
        let resting = await restingHR(now: now)
        let steps = await stepCount(from: lo, to: now)
        let workoutEnd = await lastWorkoutEnd(now: now)
        let inWorkout = await MainActor.run { HeartStreamer.shared.running }
        let d = StressCheck.evaluate(
            samples: samples, stepsInWindow: steps, restingBPM: resting, now: now,
            prompts: prompts(), lastWorkoutEnd: workoutEnd, inWorkout: inWorkout,
            sessionRunning: Store.shared.lastStatus?.isSessionRunning ?? false,
            snoozedUntil: snoozedUntil())
        await MainActor.run { self.lastDecision = d.reason }
        guard d.prompt else { return }
        await notify(now: now)
    }

    private func notify(now: Date) async {
        let c = UNMutableNotificationContent()
        c.title = "2 minutes of slow breathing?"
        c.body = "Your heart rate has been up while you sat still. Six slow breaths a minute "
            + "bring it down."
        c.categoryIdentifier = Self.category
        c.sound = .default
        let req = UNNotificationRequest(identifier: "stress.breathe", content: c, trigger: nil)
        do {
            try await UNUserNotificationCenter.current().add(req)
            var p = StressCheck.today(prompts(), now: now)
            p.append(now)
            UserDefaults.standard.set(p.map(\.timeIntervalSince1970), forKey: Self.promptsKey)
        } catch {}
    }

    private func prompts() -> [Date] {
        let raw = UserDefaults.standard.array(forKey: Self.promptsKey) as? [Double] ?? []
        return raw.map { Date(timeIntervalSince1970: $0) }
    }

    private func snoozedUntil() -> Date? {
        let t = UserDefaults.standard.double(forKey: Self.snoozeKey)
        return t > 0 ? Date(timeIntervalSince1970: t) : nil
    }

    // MARK: HealthKit reads (each returns empty / nil on any failure)

    private func heartRate(from lo: Date, to hi: Date) async -> [HRSample] {
        let pred = HKQuery.predicateForSamples(withStart: lo, end: hi)
        let desc = HKSampleQueryDescriptor(
            predicates: [.quantitySample(type: HKQuantityType(.heartRate), predicate: pred)],
            sortDescriptors: [SortDescriptor(\.startDate, order: .forward)], limit: 100)
        guard let rows = try? await desc.result(for: store) else { return [] }
        let bpm = HKUnit.count().unitDivided(by: .minute())
        return rows.map { s in
            let ctx = (s.metadata?[HKMetadataKeyHeartRateMotionContext] as? NSNumber)?.intValue
            return HRSample(at: s.startDate, bpm: s.quantity.doubleValue(for: bpm),
                            active: ctx == HKHeartRateMotionContext.active.rawValue)
        }
    }

    /// The latest resting heart rate Apple computed (the last week).
    private func restingHR(now: Date) async -> Double? {
        let pred = HKQuery.predicateForSamples(withStart: now.addingTimeInterval(-7 * 86_400), end: now)
        let desc = HKSampleQueryDescriptor(
            predicates: [.quantitySample(type: HKQuantityType(.restingHeartRate), predicate: pred)],
            sortDescriptors: [SortDescriptor(\.startDate, order: .reverse)], limit: 1)
        guard let s = try? await desc.result(for: store).first else { return nil }
        return s.quantity.doubleValue(for: HKUnit.count().unitDivided(by: .minute()))
    }

    private func stepCount(from lo: Date, to hi: Date) async -> Double {
        let pred = HKQuery.predicateForSamples(withStart: lo, end: hi)
        let desc = HKStatisticsQueryDescriptor(
            predicate: .quantitySample(type: HKQuantityType(.stepCount), predicate: pred),
            options: .cumulativeSum)
        let stats = try? await desc.result(for: store)
        return stats?.sumQuantity()?.doubleValue(for: .count()) ?? 0
    }

    private func lastWorkoutEnd(now: Date) async -> Date? {
        let pred = HKQuery.predicateForSamples(withStart: now.addingTimeInterval(-6 * 3600), end: now)
        let desc = HKSampleQueryDescriptor(predicates: [.workout(pred)],
                                           sortDescriptors: [SortDescriptor(\.endDate, order: .reverse)],
                                           limit: 1)
        return (try? await desc.result(for: store))?.first?.endDate
    }

    // MARK: UNUserNotificationCenterDelegate

    // The completion-handler forms, answered on the main thread (App/AlarmNotifications.swift).

    func userNotificationCenter(_ center: UNUserNotificationCenter,
                                didReceive response: UNNotificationResponse,
                                withCompletionHandler completionHandler: @escaping () -> Void) {
        let ours = response.notification.request.content.categoryIdentifier == Self.category
        let action = response.actionIdentifier
        Task { @MainActor in
            if ours && action == Self.actionLater {
                UserDefaults.standard.set(Date().addingTimeInterval(2 * 3600).timeIntervalSince1970,
                                          forKey: Self.snoozeKey)
            } else if ours && action != UNNotificationDismissActionIdentifier {
                self.showBreathe = true
            }
            completionHandler()
        }
    }

    func userNotificationCenter(_ center: UNUserNotificationCenter,
                                willPresent notification: UNNotification,
                                withCompletionHandler completionHandler:
                                    @escaping (UNNotificationPresentationOptions) -> Void) {
        completionHandler([.banner, .sound])
    }
}
