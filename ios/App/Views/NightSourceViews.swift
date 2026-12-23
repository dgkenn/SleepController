import SwiftUI

/// One calm line for the Bed tab: what is reading tonight (the box words it:
/// app/night_source.py). Refreshes while visible; shows nothing against an older box.
struct NightSourceLine: View {
    @State private var status: NightSourceStatus?

    var body: some View {
        Group {
            if let s = status, s.hasLine {
                HStack(spacing: 8) {
                    Image(systemName: "sensor.tag.radiowaves.forward")
                        .foregroundStyle(.secondary)
                        .accessibilityHidden(true)
                    Text(s.line)
                        .font(.footnote)
                        .foregroundStyle(.secondary)
                        .frame(maxWidth: .infinity, alignment: .leading)
                }
                .accessibilityElement(children: .combine)
                .accessibilityIdentifier("bed.nightSource")
            }
        }
        .task {
            while !Task.isCancelled {
                status = await NightSourceAPI.fetch()
                try? await Task.sleep(nanoseconds: 60_000_000_000)
            }
        }
    }
}

/// Settings: the armband as an automatic backup for the Watch (default off).
struct ArmbandBackupSection: View {
    @State private var backup: ArmbandBackup?
    @State private var busy = false

    var body: some View {
        Section {
            Toggle("Armband as backup", isOn: Binding(
                get: { backup?.isOn ?? false },
                set: { on in set(on) }))
                .disabled(backup == nil || busy)
                .accessibilityIdentifier("settings.armbandBackup")
        } header: { Text("Sensors") } footer: {
            Text(backup?.footer ?? "Checking the bed's computer…")
        }
        .task { backup = await NightSourceAPI.armband() }
    }

    private func set(_ on: Bool) {
        busy = true
        Task {
            if let b = await NightSourceAPI.setArmband(on: on) { backup = b }
            busy = false
        }
    }
}
