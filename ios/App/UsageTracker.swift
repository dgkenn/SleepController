import SwiftUI
import UIKit

/// Keeps the screen counts (Shared/UsageCounts.swift) in UserDefaults and sends them to the box
/// now and then. Never sends under the UI tests (a simulated box).
@MainActor
final class UsageTracker {
    static let shared = UsageTracker()

    private let launched = Date()
    private var sending = false
    private static let key = "usage.counts"
    private static let sentKey = "usage.sentAt"

    private init() {}

    private var counter: UsageCounter {
        get {
            guard let d = Store.shared.defaults.data(forKey: Self.key),
                  let c = try? JSONDecoder().decode(UsageCounter.self, from: d) else { return UsageCounter() }
            return c
        }
        set {
            if let d = try? JSONEncoder().encode(newValue) {
                Store.shared.defaults.set(d, forKey: Self.key)
            }
        }
    }

    func opened(_ name: String) {
        var c: UsageCounter = counter
        c.add(name, day: UsageCounter.day(Date()))
        counter = c
    }

    /// Called when the app becomes active: waits out the first minute after launch, then sends
    /// if six hours have passed and the box is answering.
    func flushIfDue(model: AppModel) async {
        guard Store.testBox == nil, !sending else { return }
        sending = true
        defer { sending = false }
        let wait: TimeInterval = max(5, UsageSchedule.wait(now: Date(), launched: launched))
        try? await Task.sleep(nanoseconds: UInt64(wait * 1_000_000_000))
        guard UIApplication.shared.applicationState == .active,
              !model.boxUnreachable, model.lastUpdated.map({ Date().timeIntervalSince($0) < 60 }) ?? false
        else { return }
        let last = Store.shared.defaults.object(forKey: Self.sentKey) as? Date
        guard UsageSchedule.due(now: Date(), launched: launched, lastSent: last) else { return }
        var c: UsageCounter = counter
        var batches: [UsageBatch] = c.takeForSending()
        guard !batches.isEmpty else { return }
        counter = c
        Store.shared.defaults.set(Date(), forKey: Self.sentKey)
        while let batch = batches.first {
            do {
                try await APIClient.shared.sendUsage(batch)
                batches.removeFirst()
            } catch {
                // what did not go is kept for next time (counts added meanwhile stay)
                var back: UsageCounter = counter
                back.putBack(batches)
                counter = back
                return
            }
        }
    }
}

extension View {
    /// Counts one opening of this screen, once each time it appears.
    func countsOpen(_ name: String) -> some View {
        onAppear { UsageTracker.shared.opened(name) }
    }
}
