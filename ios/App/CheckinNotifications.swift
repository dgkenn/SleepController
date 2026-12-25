import Foundation
import UserNotifications

/// Ten-second check-ins without opening the app: local notifications whose buttons are the
/// answers (Shared/CheckinPlan.swift decides when and what).
///
///   morning   "How was the bed?" Too cold / Just right / Too warm -> POST /checkin/comfort
///             then "How did you sleep?" Poor / OK / Great  -> POST /checkin (rested)
///             (the bed is not asked again once answered for that night, on any device)
///   evening   "Any drinks today?" None / One / Two or more
///             then "Finished eating for today?" then "How stressful was today?"
///             -> POST /checkin/evening, one answer at a time (drinks also go to Health)
///   coffee    "Had a coffee just now?" at your last-coffee-by time (off unless switched on)
///
/// Planned whenever the app gets a look at the bed: opening, a background refresh, new steps,
/// a changed alarm. The morning one is planned ahead while the night runs (30 min after the
/// alarm, silent, because the phone can't know you'll be up) and re-planned with sound once the
/// app sees the night has ended. The evening one is about 2 h before your planned bedtime.
/// Quiet hours move them; none is planned while a night runs. Permission is never asked for
/// here: without it nothing shows (Settings > Your data asks). Nothing under the UI tests.
final class CheckinNotifications: @unchecked Sendable {
    static let shared = CheckinNotifications()

    static let morningID = "sleepctl.checkin.morning"
    static let eveningID = "sleepctl.checkin.evening"
    static let coffeeID = "sleepctl.checkin.coffee"
    static let followID = "sleepctl.checkin.follow"
    static let thread = "checkin"

    private let defaults = Store.shared.defaults
    private var center: UNUserNotificationCenter { .current() }
    private let lock = NSLock()
    private var planning = false

    private enum Key {
        static let planAt = "checkin.plan.at"
        static let wasRunning = "checkin.plan.running"
        static let morningAt = "checkin.morning.at"
        static let morningSilent = "checkin.morning.silent"
        static let morningQuestion = "checkin.morning.question"
        static let morningAsked = "checkin.morning.asked"
        static let eveningAt = "checkin.evening.at"
        static let eveningAsked = "checkin.evening.asked"
    }

    /// One category per question: its buttons are the answers. Registered with the alarm's
    /// (AlarmNotifications.configure).
    static func categories() -> Set<UNNotificationCategory> {
        var out = Set<UNNotificationCategory>()
        for q in CheckinQuestion.allCases {
            var actions: [UNNotificationAction] = []
            for choice in q.answers {
                actions.append(UNNotificationAction(identifier: choice.action.identifier,
                                                    title: choice.title, options: []))
            }
            out.insert(UNNotificationCategory(identifier: q.category, actions: actions,
                                              intentIdentifiers: [], options: []))
        }
        return out
    }

    // MARK: planning

    /// A new status arrived with a changed alarm (AlarmNotifications.sync): re-plan.
    func statusChanged(_ status: BedStatus) {
        Task { await self.plan(status: status, force: true) }
    }

    /// Plan (or cancel) the morning, evening and coffee notifications. At most every 10
    /// minutes, at once when a night starts or ends.
    func plan(status given: BedStatus? = nil, force: Bool = false) async {
        guard Store.testBox == nil, begin() else { return }
        defer { end() }
        let now = Date()
        var status: BedStatus? = given
        if status == nil { status = try? await APIClient.shared.status() }
        if status == nil { status = Store.shared.lastStatus }
        let running = status?.isSessionRunning ?? false
        let last = defaults.object(forKey: Key.planAt) as? Date
        let wasRunning = defaults.bool(forKey: Key.wasRunning)
        if !force, running == wasRunning, let last, now.timeIntervalSince(last) < 600 { return }
        defaults.set(now, forKey: Key.planAt)
        defaults.set(running, forKey: Key.wasRunning)

        let prefs = await LocalNudges.refresh()
        let quiet = prefs?.quietHours ?? QuietHours()
        let today = await todayInfo()
        noteDelivered(now: now)
        await planMorning(now: now, status: status, running: running, today: today, quiet: quiet)
        await planEvening(now: now, running: running, today: today, quiet: quiet)
        planCoffee(now: now, running: running, today: today)
    }

    /// One plan at a time (the app opening and a background refresh can overlap).
    private func begin() -> Bool {
        lock.lock()
        defer { lock.unlock() }
        if planning { return false }
        planning = true
        return true
    }

    private func end() {
        lock.lock()
        planning = false
        lock.unlock()
    }

    private func todayInfo() async -> WatchToday? {
        if let t = try? await APIClient.shared.watchToday() { return t }
        guard let d = defaults.data(forKey: "phone.today") else { return nil }
        return try? JSON.decoder.decode(WatchToday.self, from: d)
    }

    /// A planned time that has passed was shown: remember it as "asked".
    private func noteDelivered(now: Date) {
        if let at = defaults.object(forKey: Key.morningAt) as? Date, at <= now {
            defaults.set(at, forKey: Key.morningAsked)
            defaults.removeObject(forKey: Key.morningAt)
        }
        if let at = defaults.object(forKey: Key.eveningAt) as? Date, at <= now {
            defaults.set(at, forKey: Key.eveningAsked)
            defaults.removeObject(forKey: Key.eveningAt)
        }
    }

    private func planMorning(now: Date, status: BedStatus?, running: Bool, today: WatchToday?,
                             quiet: QuietHours) async {
        guard LocalNudges.isOn(LocalNotify.morningCheckin) else {
            cancel(Self.morningID, key: Key.morningAt)
            return
        }
        var wake: Date? = status?.wakeDate(now: now)
        if wake == nil { wake = DayContext.morning(today?.tonight?.wake, now: now) }
        var due = false
        if !running {
            if let c = try? await APIClient.shared.checkinStatus() {
                due = c.due ?? false
            } else {
                due = today?.checkinDue ?? false
            }
        }
        var pending: PlannedPrompt?
        if let at = defaults.object(forKey: Key.morningAt) as? Date {
            pending = PlannedPrompt(at: at, silent: defaults.bool(forKey: Key.morningSilent))
        }
        let asked = defaults.object(forKey: Key.morningAsked) as? Date
        let planned = CheckinPlan.morning(now: now, wake: wake, sessionRunning: running,
                                          checkinDue: due, lastAsked: asked, pending: pending,
                                          quiet: quiet)
        guard let p = planned else {
            cancel(Self.morningID, key: Key.morningAt)
            return
        }
        // while the night runs, the bed's answer on record is the night before's
        var bedAnswered = false
        if !running { bedAnswered = (try? await APIClient.shared.comfortAnswered()) ?? false }
        let question = CheckinQuestion.morningFirst(bedAnswered: bedAnswered)
        if p == pending, defaults.string(forKey: Key.morningQuestion) == question.rawValue { return }
        defaults.set(p.at, forKey: Key.morningAt)
        defaults.set(p.silent, forKey: Key.morningSilent)
        defaults.set(question.rawValue, forKey: Key.morningQuestion)
        schedule(id: Self.morningID, question: question, at: p.at, silent: p.silent)
    }

    private func planEvening(now: Date, running: Bool, today: WatchToday?, quiet: QuietHours) async {
        guard LocalNudges.isOn(LocalNotify.eveningCheckin) else {
            cancel(Self.eveningID, key: Key.eveningAt)
            return
        }
        var asked = defaults.object(forKey: Key.eveningAsked) as? Date
        // answered on the Watch or in another way this evening: the box knows
        var stale = true
        if let a = asked, now.timeIntervalSince(a) <= 16 * 3600 { stale = false }
        if !running, stale {
            let st = try? await APIClient.shared.eveningCheckinStatus()
            if st?.done == true {
                asked = now
                defaults.set(now, forKey: Key.eveningAsked)
            }
        }
        let pending = defaults.object(forKey: Key.eveningAt) as? Date
        let at = CheckinPlan.evening(now: now, inBedBy: today?.tonight?.inBedBy,
                                     sessionRunning: running, lastAsked: asked, pending: pending,
                                     quiet: quiet)
        guard let when = at else {
            cancel(Self.eveningID, key: Key.eveningAt)
            return
        }
        if when == pending { return }
        defaults.set(when, forKey: Key.eveningAt)
        schedule(id: Self.eveningID, question: .drinks, at: when, silent: false)
    }

    /// "Had a coffee just now?" at today's last-coffee-by time: a coaching notification, so the
    /// notification centre's quiet hours and daily cap apply.
    private func planCoffee(now: Date, running: Bool, today: WatchToday?) {
        center.removePendingNotificationRequests(withIdentifiers: [Self.coffeeID])
        var ledger = LocalNudges.ledger(now: now)
        ledger.dropPending(prefix: Self.coffeeID, now: now)
        defer { LocalNudges.save(ledger) }
        guard LocalNudges.isOn(LocalNotify.coffeeCheck), !running,
              let cutoff = today?.caffeineCutoff, let minutes = MovementPlanner.minutes(cutoff),
              let at = Calendar.current.date(bySettingHour: minutes / 60, minute: minutes % 60,
                                             second: 0, of: Calendar.current.startOfDay(for: now)),
              at > now else { return }
        guard !LocalNudges.allowed([at], ledger: ledger, now: now).isEmpty else { return }
        ledger.record(id: Self.coffeeID, at: at, now: now)
        schedule(id: Self.coffeeID, question: .coffee, at: at, silent: false)
    }

    private func cancel(_ id: String, key: String) {
        center.removePendingNotificationRequests(withIdentifiers: [id])
        defaults.removeObject(forKey: key)
    }

    private func schedule(id: String, question: CheckinQuestion, at: Date?, silent: Bool) {
        let c = UNMutableNotificationContent()
        c.title = question.title
        c.body = question.body
        c.categoryIdentifier = question.category
        c.threadIdentifier = Self.thread
        if silent {
            c.interruptionLevel = .passive
        } else {
            c.sound = .default
            c.interruptionLevel = .active
        }
        var trigger: UNNotificationTrigger?
        if let at {
            let comps = Calendar.current.dateComponents([.year, .month, .day, .hour, .minute, .second],
                                                        from: at)
            trigger = UNCalendarNotificationTrigger(dateMatching: comps, repeats: false)
        }
        center.add(UNNotificationRequest(identifier: id, content: c, trigger: trigger))
    }

    // MARK: answers

    /// A notification button was pressed. False when it isn't one of the check-ins'.
    func handle(actionIdentifier: String) async -> Bool {
        guard let action = CheckinAction.parse(actionIdentifier) else { return false }
        await apply(action)
        return true
    }

    /// Send one answer to the box, then show the next question (or say it couldn't be saved).
    func apply(_ action: CheckinAction) async {
        var saved = true
        do {
            switch action {
            case .rested(let word):
                if let score = CheckinAction.restedScore(word) {
                    try await APIClient.shared.checkin(rested: score)
                }
                defaults.set(Date(), forKey: Key.morningAsked)
                cancel(Self.morningID, key: Key.morningAt)
            case .temperature(let word):
                if let t = CheckinAction.boxTemperature(word) {
                    try await APIClient.shared.comfort(temperature: t)
                }
                // the morning's notification has been answered, whatever follows
                defaults.set(Date(), forKey: Key.morningAsked)
                cancel(Self.morningID, key: Key.morningAt)
            case .drinks(let n):
                try await APIClient.shared.eveningCheckin(drinks: n)
                defaults.set(Date(), forKey: Key.eveningAsked)
                cancel(Self.eveningID, key: Key.eveningAt)
                let boxToday = (try? await APIClient.shared.watchToday())?.drinks
                await QuickLogger.shared.addDrinks(answer: n, boxToday: boxToday)
            case .mealDone(let done):
                try await APIClient.shared.eveningCheckin(lastMealDone: done)
            case .stress(let word):
                try await APIClient.shared.eveningCheckin(stress: word)
            case .coffee(let yes):
                if yes {
                    saved = await QuickLogger.shared.perform(QuickLog.coffee, ask: false,
                                                             offerUndo: false)
                }
            }
        } catch {
            saved = false
        }
        if !saved {
            tell(title: "Not saved", body: "Couldn't reach your bed's computer. Open the app to answer.")
            return
        }
        var next: CheckinQuestion? = action.question.next
        // "How did you sleep?" already answered (the app, the Watch): not asked again
        if next == .rested, let c = try? await APIClient.shared.checkinStatus(), c.due == false {
            next = nil
        }
        if let next {
            // straight away, without a sound: you are already looking at the phone
            schedule(id: Self.followID + "." + next.rawValue, question: next, at: nil, silent: true)
        }
    }

    private func tell(title: String, body: String) {
        let c = UNMutableNotificationContent()
        c.title = title
        c.body = body
        c.threadIdentifier = Self.thread
        c.interruptionLevel = .passive
        center.add(UNNotificationRequest(identifier: Self.followID + ".note", content: c, trigger: nil))
    }
}
