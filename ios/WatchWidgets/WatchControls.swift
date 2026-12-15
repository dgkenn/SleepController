import AppIntents
import SwiftUI
import WidgetKit

// watchOS 26 controls: one tap from Control Center, the Smart Stack or the Action button, with
// no app to open -- the bed warmer or cooler at 3 a.m., snooze, lights off. The intents are in
// ios/WatchShared/WatchQuickIntents.swift (compiled into the app and this extension).

@available(watchOS 26.0, *)
struct WatchWarmerControl: ControlWidget {
    var body: some ControlWidgetConfiguration {
        StaticControlConfiguration(kind: "com.dgkenn.homebase.watch.control.warmer") {
            ControlWidgetButton(action: WatchWarmerIntent()) {
                Label("Hotter", systemImage: "arrow.up")
            }
            .tint(.red)
        }
        .displayName("Bed hotter")
        .description("One step warmer, held for an hour.")
    }
}

@available(watchOS 26.0, *)
struct WatchCoolerControl: ControlWidget {
    var body: some ControlWidgetConfiguration {
        StaticControlConfiguration(kind: "com.dgkenn.homebase.watch.control.cooler") {
            ControlWidgetButton(action: WatchCoolerIntent()) {
                Label("Colder", systemImage: "arrow.down")
            }
            .tint(.blue)
        }
        .displayName("Bed colder")
        .description("One step cooler, held for an hour.")
    }
}

@available(watchOS 26.0, *)
struct WatchSnoozeControl: ControlWidget {
    var body: some ControlWidgetConfiguration {
        StaticControlConfiguration(kind: "com.dgkenn.homebase.watch.control.snooze") {
            ControlWidgetButton(action: WatchSnoozeIntent()) {
                Label("Snooze", systemImage: "zzz")
            }
        }
        .displayName("Snooze the bed")
        .description("Bed, lights and phone go quiet, then wake you again.")
    }
}

@available(watchOS 26.0, *)
struct WatchLightsOffControl: ControlWidget {
    var body: some ControlWidgetConfiguration {
        StaticControlConfiguration(kind: "com.dgkenn.homebase.watch.control.lightsoff") {
            ControlWidgetButton(action: WatchLightsOffIntent()) {
                Label("Lights off", systemImage: "lightbulb.slash")
            }
        }
        .displayName("Lights off")
        .description("Wake lights and the light-therapy lamp off.")
    }
}
