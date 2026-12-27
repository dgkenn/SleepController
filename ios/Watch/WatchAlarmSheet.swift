import SwiftUI
import WatchKit

/// Tonight's alarm as one row (the dial and the night screen), shown also when there is none:
/// a tap opens WatchAlarmSheet.
struct WatchAlarmRow: View {
    @Environment(WatchModel.self) private var model
    /// The night screen: dim red only.
    let night: Bool
    let id: String
    /// What to say instead for the moment (the night screen's taps on the way).
    var note: String? = nil
    @State private var open = false

    var body: some View {
        let fill: Color = night ? WatchNightScreen.fill.opacity(0.6) : Color.gray.opacity(0.2)
        let ink: Color = night ? WatchNightScreen.dimInk : Color.secondary
        Button {
            model.alarmSheetOpened()
            open = true
        } label: {
            Text(note ?? label)
                .font(.caption2)
                .foregroundStyle(ink)
                .lineLimit(3)
                .multilineTextAlignment(.center)
                .frame(maxWidth: .infinity, minHeight: 38)
                .background(fill, in: RoundedRectangle(cornerRadius: 10))
                .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .accessibilityIdentifier(id)
        .sheet(isPresented: $open) {
            WatchAlarmSheet(night: night)
                .environment(model)
        }
    }

    private var label: String {
        if model.alarmFailed { return AlarmLine.failed }
        guard let s = model.status else { return "Alarm" }
        return AlarmLine.text(s, clock: WatchAlarmSheet.clock)
    }
}

/// Turn tonight's alarm off, turn it back on, or stop the bed buzzing: each says whether the
/// bed really got it.
struct WatchAlarmSheet: View {
    @Environment(WatchModel.self) private var model
    let night: Bool

    static func clock(_ hhmm: String) -> String {
        let p = hhmm.split(separator: ":").compactMap { Int($0) }
        var c = DateComponents()
        guard p.count >= 2 else { return hhmm }
        c.hour = p[0]
        c.minute = p[1]
        guard let d = Calendar.current.date(from: c) else { return hhmm }
        return d.formatted(date: .omitted, time: .shortened)
    }

    var body: some View {
        let s = model.status
        let state: String = AlarmLine.text(s, clock: WatchAlarmSheet.clock)
        let ink: Color = night ? WatchNightScreen.ink : Color.primary
        let dim: Color = night ? WatchNightScreen.dimInk : Color.secondary
        ScrollView {
            VStack(spacing: 8) {
                Text(state)
                    .font(.footnote.weight(.semibold))
                    .foregroundStyle(ink)
                    .multilineTextAlignment(.center)
                    .accessibilityIdentifier("watch.alarm.state")
                if let from = AlarmLine.sourceLine(s) {
                    Text(from).font(.caption2).foregroundStyle(dim).multilineTextAlignment(.center)
                }
                if let line = model.alarmResult, line != state {
                    Text(line)
                        .font(.caption2)
                        .foregroundStyle(model.alarmFailed ? (night ? ink : Color.orange) : dim)
                        .multilineTextAlignment(.center)
                        .accessibilityIdentifier("watch.alarm.result")
                }
                if AlarmLine.canTurnOff(s) {
                    Button {
                        WKInterfaceDevice.current().play(.click)
                        Task { await model.turnOffAlarm() }
                    } label: {
                        Label("Turn off tonight's alarm", systemImage: "bell.slash.fill")
                            .font(.headline)
                            .multilineTextAlignment(.center)
                            .frame(maxWidth: .infinity, minHeight: 56)
                    }
                    .tint(night ? WatchNightScreen.fill : Color.red)
                    .accessibilityIdentifier("watch.alarm.turnoff")
                } else if model.canTurnBackOn {
                    Button {
                        WKInterfaceDevice.current().play(.click)
                        Task { await model.turnAlarmBackOn() }
                    } label: {
                        Label("Turn back on", systemImage: "alarm")
                            .frame(maxWidth: .infinity, minHeight: 44)
                    }
                    .tint(night ? WatchNightScreen.fill : Color.indigo)
                    .accessibilityIdentifier("watch.alarm.turnon")
                }
                Button {
                    WKInterfaceDevice.current().play(.stop)
                    Task { await model.stopAlarm() }
                } label: {
                    Text("Stop the bed buzzing")
                        .font(.caption2)
                        .frame(maxWidth: .infinity, minHeight: 36)
                }
                .tint(night ? WatchNightScreen.fill : Color.gray)
                .accessibilityIdentifier("watch.alarm.stopnow")
            }
            .foregroundStyle(ink)
        }
    }
}
