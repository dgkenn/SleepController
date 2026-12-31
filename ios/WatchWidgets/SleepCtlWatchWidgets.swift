import SwiftUI
import WidgetKit

/// The Watch's Smart Stack (and complications): the right card for the time of day, from the
/// day the Watch app cached (GET /watch/today) and the bed's status, refreshed here too.
/// Relevance rises in the morning (readiness) and at bedtime, so the Smart Stack brings it up
/// then without opening the app. Same phases as the app (ios/Shared/DayContext.swift).
struct DayEntry: TimelineEntry {
    let date: Date
    let phase: DayPhase
    let today: WatchToday?
    let status: BedStatus?
    /// Away from home: the bed's temperature is never shown.
    let away: Bool
    let relevance: TimelineEntryRelevance?
}

struct DayProvider: TimelineProvider {
    func placeholder(in context: Context) -> DayEntry {
        DayEntry(date: Date(), phase: .evening, today: nil, status: nil, away: false, relevance: nil)
    }

    func getSnapshot(in context: Context, completion: @escaping (DayEntry) -> Void) {
        let today: WatchToday? = cachedToday()
        let status: BedStatus? = Store.shared.lastStatus
        let place = Place(rawValue: Store.shared.defaults.string(forKey: "watch.place") ?? "") ?? .unknown
        completion(entry(at: Date(), today: today, status: status,
                         away: isAway(place: place, status: status, boxAway: status?.away ?? today?.away)))
    }

    func getTimeline(in context: Context, completion: @escaping (Timeline<DayEntry>) -> Void) {
        Task {
            var today = cachedToday()
            if let t = try? await APIClient.shared.watchToday() {
                today = t
                if let d = try? JSON.encoder.encode(t) { Store.shared.defaults.set(d, forKey: "watch.today") }
            }
            let fresh: BedStatus? = try? await APIClient.shared.status()
            let status: BedStatus? = fresh ?? Store.shared.lastStatus
            let place: Place = await APIClient.shared.probePlace()
            Store.shared.defaults.set(place.rawValue, forKey: "watch.place")
            let away: Bool = isAway(place: place, status: status, boxAway: fresh?.away ?? today?.away)
            let now = Date()
            // one entry now, then every 30 min for 12 h: the phase (and its card) moves on its own
            let entries = (0..<24).map { k in
                entry(at: now.addingTimeInterval(Double(k) * 1800), today: today,
                      status: k == 0 ? status : status.map { s -> BedStatus in
                          var c = s
                          c.wakeAlert = nil       // a ringing alarm is only "now"
                          return c
                      }, away: away)
            }
            completion(Timeline(entries: entries, policy: .after(now.addingTimeInterval(1800))))
        }
    }

    private func cachedToday() -> WatchToday? {
        guard let d = Store.shared.defaults.data(forKey: "watch.today") else { return nil }
        return try? JSON.decoder.decode(WatchToday.self, from: d)
    }

    private func isAway(place: Place, status: BedStatus?, boxAway: Bool?) -> Bool {
        let fence: Bool? = AutoOpen.watchGeofence(ownerHome: status?.ownerHome, place: place)
        return AutoOpen.presence(geofence: fence, place: place, boxAway: boxAway) == .away
    }

    private func entry(at date: Date, today: WatchToday?, status: BedStatus?, away: Bool) -> DayEntry {
        let phase = DayContext.phase(now: date, sessionRunning: status?.isSessionRunning ?? false,
                                     today: today, away: away)
        let ringing = status?.wakeAlert?.ringing == true
        let score: Float = ringing ? 1.0 : {
            switch phase {
            case .bedtime: return 0.9
            case .morning: return 0.8
            case .evening: return 0.5
            case .night: return 0.4
            case .day: return 0.2
            }
        }()
        return DayEntry(date: date, phase: phase, today: today, status: status, away: away,
                        relevance: TimelineEntryRelevance(score: score))
    }
}

struct DayWidgetView: View {
    @Environment(\.widgetFamily) private var family
    let entry: DayEntry

    private var headline: (icon: String, text: String, detail: String?) {
        let t = entry.today
        switch entry.phase {
        case .morning:
            let call = t?.dayPlan?.label.map { "\($0) day" } ?? t?.readiness?.call ?? "Good morning"
            let sleep = t?.lastNight?.sleepH.map { String(format: "%.1f h asleep", $0) }
            let bed = t?.dayPlan?.bed.map { "bed \($0)" }
            let detail = [bed, sleep].compactMap { $0 }.joined(separator: " · ")
            return ("sun.max.fill", call, detail.isEmpty ? nil : detail)
        case .day:
            let face = DayFace.make(today: t, now: entry.date)
            return (face.icon, face.text, face.detail)
        case .evening:
            if let bed = t?.tonight?.inBedBy, let m = DayContext.minutesUntil(bed, now: entry.date), m > 0 {
                return ("moon.fill", "Bed \(bed)", "in \(DayContext.span(m))")
            }
            return ("moon.fill", "Evening", nil)
        case .bedtime:
            return ("bed.double.fill", entry.away ? "Bedtime" : "Going to sleep",
                    t?.tonight?.inBedBy.map { "bed \($0)" })
        case .night:
            if entry.status?.wakeAlert?.ringing == true { return ("alarm.fill", "Alarm", "tap to snooze") }
            let d = entry.status?.headingLevel.map { Dial.format(Dial.dial(level: $0)) } ?? "--"
            return ("thermometer.medium", "Bed \(d)", entry.status?.wake?.wakeTime.map { "alarm \($0)" })
        }
    }

    var body: some View {
        let h = headline
        switch family {
        case .accessoryCircular:
            VStack(spacing: 0) {
                Image(systemName: h.icon)
                Text(short).font(.caption2).minimumScaleFactor(0.6)
            }
        case .accessoryInline:
            Label(h.text + (h.detail.map { " · \($0)" } ?? ""), systemImage: h.icon)
        case .accessoryCorner:
            Image(systemName: h.icon).widgetLabel(h.text)
        default:
            VStack(alignment: .leading, spacing: 2) {
                Label(h.text, systemImage: h.icon).font(.headline).widgetAccentable()
                if let d = h.detail { Text(d).font(.caption) }
                if let e = entry.today?.experiment?.label, entry.phase != .night {
                    Text("Experiment: \(e)").font(.caption2).foregroundStyle(.secondary)
                }
            }
        }
    }

    /// A few characters for the round complication.
    private var short: String {
        let t = entry.today
        switch entry.phase {
        case .morning: return t?.readiness?.score.map { "\(Int($0))" } ?? "AM"
        case .day: return DayFace.make(today: t, now: entry.date).short
        case .evening, .bedtime: return t?.tonight?.inBedBy ?? "bed"
        case .night: return entry.status?.headingLevel.map { Dial.format(Dial.dial(level: $0)) } ?? "--"
        }
    }
}

@main
struct SleepCtlWatchWidgetsBundle: WidgetBundle {
    var body: some Widget {
        SleepCtlWatchWidgets()
        // watchOS 26: Control Center / Smart Stack / Action button controls (WatchControls.swift)
        if #available(watchOS 26.0, *) {
            WatchWarmerControl()
            WatchCoolerControl()
            WatchSnoozeControl()
            WatchLightsOffControl()
        }
    }
}

struct SleepCtlWatchWidgets: Widget {
    var body: some WidgetConfiguration {
        StaticConfiguration(kind: "SleepCtlDay", provider: DayProvider()) { entry in
            DayWidgetView(entry: entry)
                .containerBackground(.black, for: .widget)
        }
        .configurationDisplayName("Your day")
        .description("Readiness in the morning, your day by day, bedtime in the evening, the bed at night.")
        .supportedFamilies([.accessoryRectangular, .accessoryCircular, .accessoryInline,
                            .accessoryCorner])
    }
}
