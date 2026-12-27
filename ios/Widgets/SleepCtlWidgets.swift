import SwiftUI
import WidgetKit

/// Lock screen + home screen: the bed on the Eight Sleep dial, the room, and the alarm.
/// The widget asks the box itself (App Group token + addresses) and falls back to the last
/// status the app saved.
struct StatusEntry: TimelineEntry {
    let date: Date
    let status: BedStatus?
    let stale: Bool
}

struct StatusProvider: TimelineProvider {
    func placeholder(in context: Context) -> StatusEntry {
        var s = BedStatus()
        s.deviceTargetLevel = -44
        s.powerOn = true
        s.wake = WakeInfo(wakeTime: "07:00", windowMin: 30, vibrationPower: 50, source: nil)
        s.room = RoomInfo(f: 68, usualF: 70, biasF: 0.6, ageMin: 10, source: "pod", reason: nil)
        return StatusEntry(date: Date(), status: s, stale: false)
    }

    func getSnapshot(in context: Context, completion: @escaping (StatusEntry) -> Void) {
        completion(StatusEntry(date: Date(), status: Store.shared.lastStatus ?? placeholder(in: context).status,
                               stale: false))
    }

    func getTimeline(in context: Context, completion: @escaping (Timeline<StatusEntry>) -> Void) {
        Task {
            var entry: StatusEntry
            if let s = try? await APIClient.shared.status() {
                entry = StatusEntry(date: Date(), status: s, stale: false)
            } else {
                entry = StatusEntry(date: Date(), status: Store.shared.lastStatus, stale: true)
            }
            completion(Timeline(entries: [entry],
                                policy: .after(Date().addingTimeInterval(15 * 60))))
        }
    }
}

struct StatusWidgetView: View {
    @Environment(\.widgetFamily) private var family
    let entry: StatusEntry

    private var dial: String {
        guard let s = entry.status else { return "--" }
        if s.powerOn == false { return "Off" }
        guard let l = s.headingLevel else { return "--" }
        return Dial.format(Dial.dial(level: l))
    }

    private var room: String? {
        guard let f = entry.status?.room?.f else { return nil }
        return "\(Int(f.rounded()))°"
    }

    private var alarm: String? {
        guard let hhmm = entry.status?.wake?.wakeTime else { return nil }
        let p = hhmm.split(separator: ":").compactMap { Int($0) }
        guard p.count >= 2,
              let d = Calendar.current.date(bySettingHour: p[0], minute: p[1], second: 0, of: Date())
        else { return hhmm }
        return d.formatted(date: .omitted, time: .shortened)
    }

    var body: some View {
        switch family {
        case .accessoryInline:
            Text("Bed \(dial)" + (alarm.map { " · ⏰ \($0)" } ?? ""))
        case .accessoryCircular:
            VStack(spacing: 0) {
                Image(systemName: "bed.double.fill").font(.caption2)
                Text(dial).font(.system(.title3, design: .rounded).weight(.semibold))
                    .minimumScaleFactor(0.6)
            }
        case .accessoryRectangular:
            VStack(alignment: .leading, spacing: 1) {
                Text("Bed \(dial)").font(.headline)
                Text([room.map { "Room \($0)" }, alarm.map { "Alarm \($0)" }]
                    .compactMap { $0 }.joined(separator: " · "))
                    .font(.caption)
                if entry.stale { Text("not updated").font(.caption2).foregroundStyle(.secondary) }
            }
        default:
            VStack(alignment: .leading, spacing: 4) {
                Text("BED").font(.caption2.weight(.semibold)).foregroundStyle(.secondary)
                Text(dial).font(.system(size: 40, weight: .bold, design: .rounded))
                    .minimumScaleFactor(0.5)
                if let r = room { Text("Room \(r)").font(.caption) }
                if let a = alarm { Text("⏰ \(a)").font(.caption) }
                Spacer(minLength: 0)
                if entry.stale { Text("not updated").font(.caption2).foregroundStyle(.secondary) }
            }
            .frame(maxWidth: .infinity, alignment: .leading)
        }
    }
}

struct StatusWidget: Widget {
    var body: some WidgetConfiguration {
        StaticConfiguration(kind: "SleepCtlStatus", provider: StatusProvider()) { entry in
            StatusWidgetView(entry: entry)
                .containerBackground(.black, for: .widget)
        }
        .configurationDisplayName("Bed")
        .description("Your bed on the Eight Sleep dial, the room and your alarm.")
        .supportedFamilies([.systemSmall, .accessoryInline, .accessoryCircular,
                            .accessoryRectangular])
    }
}

@main
struct SleepCtlWidgets: WidgetBundle {
    var body: some Widget {
        StatusWidget()
        NightLiveActivity()
        if #available(iOS 18.0, *) {
            BedtimeControl()
            SnoozeControl()
            AlarmOffControl()
            WakeUpControl()
            WarmerControl()
            CoolerControl()
        }
    }
}
