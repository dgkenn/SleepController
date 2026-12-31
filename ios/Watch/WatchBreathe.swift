import HealthKit
import SwiftUI
import WatchKit

/// Wind-down breathing at 6 breaths a minute (4 s in, 6 s out: slow paced breathing raises
/// heart-rate variability, Lehrer & Gevirtz 2014), with taps on the wrist for each turn. It can
/// start the bed's fall-asleep warmth at the same time, and it is logged (POST /breathing, and
/// a Mindful Minutes entry in Health) so the disruptor analysis can tell whether it helps.
struct WatchBreatheView: View {
    @Environment(WatchModel.self) private var model
    @Environment(HeartStreamer.self) private var heart
    /// The daytime form (the stress prompt, Watch/WatchStressCoach.swift): 2 minutes, never the
    /// bed's warmth, logged as "daytime".
    let daytime: Bool
    let trigger: String?
    /// False away from home: no bed warmth to offer.
    let bed: Bool
    @State private var minutes: Int
    @State private var warmBed: Bool
    @State private var running = false
    @State private var inhale = true
    @State private var started: Date?
    @State private var hrStart: Double?
    @State private var loop: Task<Void, Never>?
    @State private var session: WKExtendedRuntimeSession?
    @State private var done: String?

    private let inS = 4.0, outS = 6.0

    init(daytime: Bool = false, trigger: String? = nil, bed: Bool = true) {
        self.daytime = daytime
        self.trigger = trigger
        self.bed = bed
        _minutes = State(initialValue: daytime ? 2 : 5)
        _warmBed = State(initialValue: !daytime && bed)
    }

    var body: some View {
        VStack(spacing: 8) {
            if running {
                Circle()
                    .fill(Color.indigo.opacity(0.7))
                    .frame(width: 90, height: 90)
                    .scaleEffect(inhale ? 1.0 : 0.45)
                    .animation(.easeInOut(duration: inhale ? inS : outS), value: inhale)
                Text(inhale ? "Breathe in" : "Breathe out").font(.headline)
                if let s = started {
                    Text(timerInterval: s...s.addingTimeInterval(Double(minutes) * 60), countsDown: true)
                        .font(.caption2).foregroundStyle(.secondary).monospacedDigit()
                }
                Button("Stop") { finish() }.tint(.gray)
            } else {
                if let d = done { Text(d).font(.footnote) }
                Stepper("\(minutes) min", value: $minutes, in: 2...15)
                if !daytime && bed {
                    Toggle("Warm the bed", isOn: $warmBed).font(.footnote)
                }
                Button("Breathe") { start() }.tint(.indigo)
                Text("6 breaths a minute: 4 s in, 6 s out.")
                    .font(.system(size: 10)).foregroundStyle(.secondary)
            }
        }
        .navigationTitle("Breathe")
        .onDisappear { if running { finish() } }
    }

    private func start() {
        done = nil
        hrStart = heart.lastBPM
        started = Date()
        running = true
        let s = WKExtendedRuntimeSession()      // keeps going with the wrist down
        s.start()
        session = s
        if warmBed && !daytime && !(model.status?.isSessionRunning ?? false) {
            Task { await model.induce() }       // the bed's fall-asleep warmth starts now
        }
        let end = Date().addingTimeInterval(Double(minutes) * 60)
        loop = Task { @MainActor in
            while !Task.isCancelled && Date() < end {
                inhale = true
                WKInterfaceDevice.current().play(.directionUp)
                try? await Task.sleep(nanoseconds: UInt64(inS * 1e9))
                if Task.isCancelled { break }
                inhale = false
                WKInterfaceDevice.current().play(.directionDown)
                try? await Task.sleep(nanoseconds: UInt64(outS * 1e9))
            }
            if !Task.isCancelled { finish() }
        }
    }

    private func finish() {
        loop?.cancel()
        loop = nil
        session?.invalidate()
        session = nil
        running = false
        guard let s = started else { return }
        let mins = Date().timeIntervalSince(s) / 60
        started = nil
        WKInterfaceDevice.current().play(.success)
        guard mins >= 0.5 else { return }
        let hr0 = hrStart, hr1 = heart.lastBPM
        done = String(format: "%.0f min done", mins)
        Task {
            try? await APIClient.shared.breathing(minutes: (mins * 10).rounded() / 10, rate: 6,
                                                  hrStart: hr0, hrEnd: hr1,
                                                  context: daytime ? "daytime" : "wind_down",
                                                  trigger: trigger ?? "manual")
            await WatchBreathe.saveMindful(start: s, end: Date())
        }
    }
}

enum WatchBreathe {
    static func saveMindful(start: Date, end: Date) async {
        guard let t = HKObjectType.categoryType(forIdentifier: .mindfulSession) else { return }
        let store = HKHealthStore()
        do {
            try await store.ask(toShare: [t], read: [])
            try await store.save(HKCategorySample(type: t, value: HKCategoryValue.notApplicable.rawValue,
                                                  start: start, end: end))
        } catch {}
    }
}
