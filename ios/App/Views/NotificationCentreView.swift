import SwiftUI
import UIKit
import UserNotifications

/// Asking iOS for a permission: only from a button, at the moment it is needed, and never
/// under the UI tests (the sheet would cover the app and swallow every tap).
enum PermissionAsk {
    static var canAsk: Bool { Store.testBox == nil }

    static func notifications() async -> Bool {
        guard canAsk else { return false }
        return await AlarmNotifications.shared.requestPermission()
    }

    /// allowed | notAsked | blocked
    static func notificationState() async -> SourceState {
        let s = await UNUserNotificationCenter.current().notificationSettings()
        switch s.authorizationStatus {
        case .authorized, .provisional, .ephemeral: return .on
        case .denied: return .blocked
        default: return .off
        }
    }
}

/// Settings > Notifications: everything the system can send you, in four groups, each with a
/// switch and why you get it; quiet hours; a daily cap on coaching; and the digest. The box
/// keeps the settings (`GET/PUT /notifications/prefs`) and applies them to its pushes; the
/// phone applies the same ones to the notifications it schedules itself (App/LocalNudges.swift).
struct NotificationCentreView: View {
    @Environment(\.openURL) private var openURL
    @State private var prefs: NotificationPrefs? = NotificationPrefsCache.load()
    @State private var error: String?
    @State private var permission: SourceState?
    /// Bumped when a switch kept on the phone changes, so its row redraws.
    @State private var localChanges = 0

    var body: some View {
        let _ = PerfProbe.render("NotificationCentreView")
        Form {
            permissionSection
            if let e = error { Section { ErrorBanner(text: e) } }
            rulesSection
            ForEach(LocalNotify.groups) { group in
                groupSection(group)
            }
        }
        .nightBackground()
        .navigationTitle("Notifications")
        .countsOpen("settings.notifications")
        .task { await load() }
    }

    // MARK: permission

    @ViewBuilder
    private var permissionSection: some View {
        Section {
            switch permission {
            case .some(.on):
                Label("Notifications are allowed on this phone.", systemImage: "checkmark.circle.fill")
                    .font(.subheadline)
            case .some(.blocked):
                Text("Notifications are switched off for this app in iOS Settings, so nothing below can reach you.")
                    .font(.subheadline)
                Button("Open iOS Settings") {
                    if let url = URL(string: UIApplication.openSettingsURLString) { openURL(url) }
                }
                .accessibilityIdentifier("notify.openSettings")
            default:
                Text("Nothing below reaches you until you allow notifications.")
                    .font(.subheadline)
                Button("Allow notifications") {
                    Task {
                        _ = await PermissionAsk.notifications()
                        permission = await PermissionAsk.notificationState()
                        await CheckinNotifications.shared.plan(force: true)
                    }
                }
            }
        }
    }

    // MARK: quiet hours, cap, digest

    private var quiet: QuietHours { prefs?.quietHours ?? QuietHours() }
    private var digest: DigestPrefs { prefs?.digest ?? DigestPrefs() }
    private var cap: Int { prefs?.cap ?? 0 }

    @ViewBuilder
    private var rulesSection: some View {
        Section {
            Toggle("Quiet hours", isOn: quietOn)
                .accessibilityIdentifier("notify.quiet")
            if quiet.enabled {
                DatePicker("From", selection: quietTime(start: true), displayedComponents: .hourAndMinute)
                DatePicker("Until", selection: quietTime(start: false), displayedComponents: .hourAndMinute)
            }
        } header: { Text("Quiet hours") } footer: {
            Text("In quiet hours coaching is skipped and reports wait until they end. Your alarm and trouble during the night always come through.")
        }
        Section {
            Stepper(value: capValue, in: 0...12) {
                Text(cap == 0 ? "No daily limit" : "At most \(cap) a day")
            }
            .accessibilityIdentifier("notify.cap")
            Toggle("Two summaries a day instead", isOn: digestOn)
                .accessibilityIdentifier("notify.digest")
            if digest.enabled {
                DatePicker("Morning summary", selection: digestTime(morning: true),
                           displayedComponents: .hourAndMinute)
                DatePicker("Evening summary", selection: digestTime(morning: false),
                           displayedComponents: .hourAndMinute)
            }
            if let t = prefs?.today {
                Text(Self.todayLine(t)).font(.footnote).foregroundStyle(.secondary)
            }
        } header: { Text("How much coaching") } footer: {
            Text("With summaries on, coaching from your bed's computer arrives as one message in the morning and one in the evening. A nudge whose moment has passed is left out. Prompts this phone times itself (move now, walk after a meal) can't wait for a summary; they follow quiet hours and the daily limit.")
        }
    }

    static func todayLine(_ t: NotifyToday) -> String {
        let sent = t.coachingSent ?? 0
        let waiting = t.waiting ?? 0
        var line = sent == 1 ? "Today: 1 coaching nudge sent" : "Today: \(sent) coaching nudges sent"
        if waiting > 0 { line += " · \(waiting) waiting" }
        return line + "."
    }

    private var quietOn: Binding<Bool> {
        Binding<Bool>(get: { quiet.enabled }, set: { on in
            var q = quiet
            q.enabled = on
            save(quiet: q)
        })
    }

    private func quietTime(start: Bool) -> Binding<Date> {
        Binding<Date>(get: {
            NotifyRules.date(start ? quiet.start : quiet.end) ?? Date()
        }, set: { d in
            var q = quiet
            if start { q.start = NotifyRules.hhmm(d) } else { q.end = NotifyRules.hhmm(d) }
            save(quiet: q)
        })
    }

    private var capValue: Binding<Int> {
        Binding<Int>(get: { cap }, set: { n in
            prefs?.coachingCap = n
            send { try await APIClient.shared.setNotificationPrefs(coachingCap: n) }
        })
    }

    private var digestOn: Binding<Bool> {
        Binding<Bool>(get: { digest.enabled }, set: { on in
            var d = digest
            d.enabled = on
            save(digest: d)
        })
    }

    private func digestTime(morning: Bool) -> Binding<Date> {
        Binding<Date>(get: {
            NotifyRules.date(morning ? digest.morning : digest.evening) ?? Date()
        }, set: { t in
            var d = digest
            if morning { d.morning = NotifyRules.hhmm(t) } else { d.evening = NotifyRules.hhmm(t) }
            save(digest: d)
        })
    }

    private func save(quiet q: QuietHours) {
        prefs?.quiet = q
        send { try await APIClient.shared.setNotificationPrefs(quiet: q) }
    }

    private func save(digest d: DigestPrefs) {
        prefs?.digest = d
        send { try await APIClient.shared.setNotificationPrefs(digest: d) }
    }

    // MARK: the groups

    @ViewBuilder
    private func groupSection(_ group: NotifyGroup) -> some View {
        let key = group.key ?? ""
        let fromBox: [NotifyKind] = prefs?.kinds(in: key) ?? []
        let onPhone: [LocalNotifyKind] = LocalNotify.kinds(in: key)
        if !fromBox.isEmpty || !onPhone.isEmpty {
            Section {
                ForEach(fromBox) { kind in
                    NotifyRow(title: kind.title ?? "", why: kind.why ?? "", urgent: kind.urgent ?? false,
                              id: "notify." + kind.id, isOn: boxSwitch(kind))
                }
                ForEach(onPhone) { kind in
                    NotifyRow(title: kind.title, why: kind.why, urgent: kind.urgent,
                              id: "notify.local." + kind.key, isOn: phoneSwitch(kind))
                }
            } header: { Text(group.title ?? "") }
        }
    }

    private func boxSwitch(_ kind: NotifyKind) -> Binding<Bool> {
        let key = kind.id
        return Binding<Bool>(get: {
            let now = prefs?.catalog?.first { $0.id == key }
            return now?.on ?? true
        }, set: { on in
            if let i = prefs?.catalog?.firstIndex(where: { $0.id == key }) {
                prefs?.catalog?[i].on = on
            }
            send { try await APIClient.shared.setNotificationPrefs(kinds: [key: on]) }
        })
    }

    private func phoneSwitch(_ kind: LocalNotifyKind) -> Binding<Bool> {
        Binding<Bool>(get: {
            _ = localChanges
            return LocalNudges.isOn(kind)
        }, set: { on in
            LocalNudges.set(kind, on)
            localChanges += 1
            Task { await Self.applied(kind, on) }
        })
    }

    /// What has to happen right after a phone-side switch changes.
    private static func applied(_ kind: LocalNotifyKind, _ on: Bool) async {
        if kind == LocalNotify.alarm {
            if let s = Store.shared.lastStatus { AlarmNotifications.shared.sync(with: s) }
        } else if kind == LocalNotify.moveBreaks || kind == LocalNotify.mealWalk {
            // steps from Health and notifications: asked now, because you just switched it on
            if on, PermissionAsk.canAsk {
                await MovementCoach.shared.requestAccess()
            } else {
                await MovementCoach.shared.refresh(force: false)
            }
        } else {
            await CheckinNotifications.shared.plan(force: true)
        }
    }

    // MARK: the box

    private func load() async {
        permission = await PermissionAsk.notificationState()
        do {
            let p = try await APIClient.shared.notificationPrefs()
            prefs = p
            LocalNudges.remember(p)
            error = nil
        } catch {
            if prefs == nil { self.error = error.localizedDescription }
        }
    }

    private func send(_ change: @escaping () async throws -> NotificationPrefs) {
        Task {
            do {
                let p = try await change()
                prefs = p
                LocalNudges.remember(p)
                error = nil
                // quiet hours or the cap changed: the phone's own notifications follow
                await CheckinNotifications.shared.plan(force: true)
            } catch {
                self.error = error.localizedDescription
            }
        }
    }
}

/// One notification: its switch, and why you get it.
struct NotifyRow: View {
    let title: String
    let why: String
    let urgent: Bool
    let id: String
    @Binding var isOn: Bool

    var body: some View {
        let _ = PerfProbe.render("NotifyRow")
        Toggle(isOn: $isOn) {
            VStack(alignment: .leading, spacing: 3) {
                Text(title).font(.body)
                Text(why).font(.footnote).foregroundStyle(.secondary)
                    .fixedSize(horizontal: false, vertical: true)
                if urgent {
                    Text("Comes through quiet hours").font(.caption2.weight(.semibold))
                        .foregroundStyle(Theme.moon)
                }
            }
        }
        .accessibilityIdentifier(id)
    }
}
