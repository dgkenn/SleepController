import XCTest

/// The Health history backfill's windows, batches and backoff, and the Watch's continuous
/// heartbeat runs' duty cycle (Shared/SyncPlans.swift).
final class SyncPlansTests: XCTestCase {
    private let t0 = Date(timeIntervalSince1970: 1_800_000_000)

    private func at(_ s: Double) -> Date { t0.addingTimeInterval(s) }

    func testBackfillWalksBackAWeekAtATimeToTheFloor() {
        let floor = t0.addingTimeInterval(-10 * 86400)
        let w1 = HealthBackfillPlan.nextWindow(until: t0, floor: floor)
        XCTAssertEqual(w1?.end, t0)
        XCTAssertEqual(w1?.duration, 7 * 86400)
        let w2 = HealthBackfillPlan.nextWindow(until: w1!.start, floor: floor)
        XCTAssertEqual(w2?.start, floor)                 // the last window stops at the floor
        XCTAssertNil(HealthBackfillPlan.nextWindow(until: floor, floor: floor))
    }

    func testBackfillReachesThreeYearsBack() {
        var cal = Calendar(identifier: .gregorian)
        cal.timeZone = TimeZone(identifier: "UTC")!
        let floor = HealthBackfillPlan.floor(from: t0, calendar: cal)
        XCTAssertEqual(t0.timeIntervalSince(floor) / 86400, 3 * 365, accuracy: 2)
    }

    func testBackoffDoublesAndCaps() {
        XCTAssertEqual(HealthBackfillPlan.backoff(failures: 0), 0)
        XCTAssertEqual(HealthBackfillPlan.backoff(failures: 1), 60)
        XCTAssertEqual(HealthBackfillPlan.backoff(failures: 3), 240)
        XCTAssertEqual(HealthBackfillPlan.backoff(failures: 40), 6 * 3600)
    }

    func testBatchesCoverEverythingOnce() {
        let b = HealthBackfillPlan.batches(count: 2500, size: 1000)
        XCTAssertEqual(b, [0..<1000, 1000..<2000, 2000..<2500])
        XCTAssertEqual(HealthBackfillPlan.batches(count: 0), [])
    }

    func testRunsEveryHalfHourOnlyWhenStillAndWorn() {
        func due(_ now: Double, last: Double?, still: Bool = true, worn: Bool = true,
                 every: Double = 1800, box: Bool = true, enabled: Bool = true) -> Bool {
            BeatRunPlan.due(now: at(now), lastRun: last.map { at($0) }, streamStart: t0,
                            everySeconds: every, boxDecided: box, enabled: enabled, worn: worn,
                            still: still, ending: false)
        }
        XCTAssertTrue(due(60, last: nil))                       // the box says go: first run now
        XCTAssertFalse(due(60, last: nil, box: false))          // an older box: wait 30 min
        XCTAssertTrue(due(1800, last: nil, box: false))
        XCTAssertFalse(due(60, last: -40_000, box: false))      // last night's run: still wait
        XCTAssertFalse(due(1000, last: 0))
        XCTAssertTrue(due(1800, last: 0))
        XCTAssertFalse(due(1800, last: 0, still: false))         // moving: later
        XCTAssertFalse(due(1800, last: 0, worn: false))
        XCTAssertFalse(due(1800, last: 0, every: 0))             // falling asleep / a strap
        XCTAssertFalse(due(1800, last: 0, enabled: false))       // switched off in Settings
    }

    func testARunIsCutIntoMinuteParts() {
        let p = BeatRunPlan.parts(count: 30_050, rate: 100)
        XCTAssertEqual(p.count, 6)
        XCTAssertEqual(p.first, 0..<6000)
        XCTAssertEqual(p.last, 30_000..<30_050)
        XCTAssertEqual(p.map(\.count).reduce(0, +), 30_050)
    }
}
