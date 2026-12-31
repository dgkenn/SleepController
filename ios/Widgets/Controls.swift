import AppIntents
import SwiftUI
import WidgetKit

// Control Center, Lock Screen and Action button controls (iOS 18+). The intents are in
// ios/LiveShared/ControlIntents.swift.

@available(iOS 18.0, *)
struct BedtimeControl: ControlWidget {
    var body: some ControlWidgetConfiguration {
        StaticControlConfiguration(kind: "com.dgkenn.sleepctl.control.bedtime") {
            ControlWidgetButton(action: BedtimeControlIntent()) {
                Label("Going to sleep", systemImage: "bed.double.fill")
            }
        }
        .displayName("Going to sleep")
        .description("Starts the night: bed, Watch and nightstand.")
    }
}

@available(iOS 18.0, *)
struct SnoozeControl: ControlWidget {
    var body: some ControlWidgetConfiguration {
        StaticControlConfiguration(kind: "com.dgkenn.sleepctl.control.snooze") {
            ControlWidgetButton(action: SnoozeControlIntent()) {
                Label("Snooze", systemImage: "zzz")
            }
        }
        .displayName("Snooze the bed")
        .description("Snoozes the alarm: vibration, lights and phone.")
    }
}

@available(iOS 18.0, *)
struct AlarmOffControl: ControlWidget {
    var body: some ControlWidgetConfiguration {
        StaticControlConfiguration(kind: "com.dgkenn.sleepctl.control.alarmoff") {
            ControlWidgetButton(action: AlarmOffControlIntent()) {
                Label("Turn off the alarm", systemImage: "bell.slash.fill")
            }
        }
        .displayName("Turn off the alarm")
        .description("Tonight's alarm off, and the bed stops if it is ringing.")
    }
}

@available(iOS 18.0, *)
struct WakeUpControl: ControlWidget {
    var body: some ControlWidgetConfiguration {
        StaticControlConfiguration(kind: "com.dgkenn.sleepctl.control.awake") {
            ControlWidgetButton(action: WakeUpControlIntent()) {
                Label("I'm awake", systemImage: "sun.max.fill")
            }
        }
        .displayName("I'm awake")
        .description("Ends the night.")
    }
}

@available(iOS 18.0, *)
struct WarmerControl: ControlWidget {
    var body: some ControlWidgetConfiguration {
        StaticControlConfiguration(kind: "com.dgkenn.sleepctl.control.warmer") {
            ControlWidgetButton(action: DialStepIntent(steps: 1)) {
                Label("Hotter", systemImage: "arrow.up")
            }
            .tint(.red)
        }
        .displayName("Bed hotter")
        .description("One dial step warmer.")
    }
}

@available(iOS 18.0, *)
struct CoolerControl: ControlWidget {
    var body: some ControlWidgetConfiguration {
        StaticControlConfiguration(kind: "com.dgkenn.sleepctl.control.cooler") {
            ControlWidgetButton(action: DialStepIntent(steps: -1)) {
                Label("Colder", systemImage: "arrow.down")
            }
            .tint(.blue)
        }
        .displayName("Bed colder")
        .description("One dial step cooler.")
    }
}
