import XCTest

/// Whole-night coverage (Shared/NightCoverage.swift): the Watch's on-wrist verdict and when the
/// nightstand phone stands in for it.
final class NightCoverageTests: XCTestCase {
    private let t0 = Date(timeIntervalSince1970: 1_800_000_000)

    private func at(_ s: Double) -> Date { t0.addingTimeInterval(s) }

    func testAWatchOnATableIsOffTheWristAfterTenQuietMinutes() {
        var w = WristCheck(now: t0)
        XCTAssertTrue(w.window(pim: 0.2, at: at(300)))
        XCTAssertTrue(w.window(pim: 0.2, at: at(599)))
        XCTAssertFalse(w.window(pim: 0.2, at: at(600)))
        // picked up: it moves, but nobody is wearing it
        XCTAssertFalse(w.window(pim: 40, at: at(620)))
        // a heart rate: on the wrist again
        w.heartRate(at: at(630))
        XCTAssertTrue(w.worn)
        XCTAssertTrue(w.window(pim: 0.1, at: at(640)))
    }

    func testAStillSleeperWithAHeartRateStaysWorn() {
        var w = WristCheck(now: t0)
        for k in 1...60 {
            if k % 3 == 0 { w.heartRate(at: at(Double(k) * 30)) }
            XCTAssertTrue(w.window(pim: 0.0, at: at(Double(k) * 30)))
        }
    }

    func testMovingWithoutAHeartRateIsNotCalledOffTheWrist() {
        var w = WristCheck(now: t0)
        XCTAssertTrue(w.window(pim: 8, at: at(500)))      // a turn in bed, the sensor lost contact
        XCTAssertTrue(w.window(pim: 0.2, at: at(900)))
        XCTAssertFalse(w.window(pim: 0.2, at: at(1100)))  // 10 min after the last movement
        XCTAssertFalse(w.window(pim: nil, at: at(1102)))
    }

    private func stream(_ json: String) throws -> WatchStream {
        try JSON.decoder.decode(WatchStream.self, from: Data(json.utf8))
    }

    func testTheWatchCoversTheNightOnlyWhenWornAndRecent() throws {
        XCTAssertTrue(PhoneFallback.watchCovering(nil))                 // an older box
        XCTAssertTrue(PhoneFallback.watchCovering(try stream(#"{"live":true,"age_s":20,"worn":true}"#)))
        XCTAssertTrue(PhoneFallback.watchCovering(try stream(#"{"live":false,"age_s":240}"#)))
        XCTAssertFalse(PhoneFallback.watchCovering(try stream(#"{"live":false,"age_s":420}"#)))
        XCTAssertFalse(PhoneFallback.watchCovering(try stream(#"{"live":false,"age_s":null}"#)))
        XCTAssertFalse(PhoneFallback.watchCovering(
            try stream(#"{"live":false,"age_s":30,"worn":false}"#)))
    }

    func testThePhoneListensDuringANightWithoutTheWatch() throws {
        let gone = try stream(#"{"live":false,"age_s":null}"#)
        let live = try stream(#"{"live":true,"age_s":10,"worn":true}"#)
        let now = at(10_000)
        XCTAssertTrue(PhoneFallback.shouldListen(sessionRunning: true, watch: gone, listening: false,
                                                 lastAttempt: nil, stoppedAt: nil, now: now))
        XCTAssertFalse(PhoneFallback.shouldListen(sessionRunning: false, watch: gone, listening: false,
                                                  lastAttempt: nil, stoppedAt: nil, now: now))
        XCTAssertFalse(PhoneFallback.shouldListen(sessionRunning: true, watch: live, listening: false,
                                                  lastAttempt: nil, stoppedAt: nil, now: now))
        XCTAssertFalse(PhoneFallback.shouldListen(sessionRunning: true, watch: gone, listening: true,
                                                  lastAttempt: nil, stoppedAt: nil, now: now))
        // not again right after "I'm awake", and not every poll after a failed start
        XCTAssertFalse(PhoneFallback.shouldListen(sessionRunning: true, watch: gone, listening: false,
                                                  lastAttempt: nil, stoppedAt: at(9_000), now: now))
        XCTAssertFalse(PhoneFallback.shouldListen(sessionRunning: true, watch: gone, listening: false,
                                                  lastAttempt: at(9_900), stoppedAt: nil, now: now))
        XCTAssertTrue(PhoneFallback.shouldListen(sessionRunning: true, watch: gone, listening: false,
                                                 lastAttempt: at(9_000), stoppedAt: nil, now: now))
    }

    func testAWatchOffTheWristIsNotRelaunched() throws {
        var s = try JSON.decoder.decode(BedStatus.self, from: Data(#"{"state":"maintenance"}"#.utf8))
        s.watchStream = try stream(#"{"live":false,"age_s":null}"#)
        XCTAssertTrue(s.needsWatchStream)
        s.watchStream = try stream(#"{"live":false,"age_s":40,"worn":false}"#)
        XCTAssertFalse(s.needsWatchStream)
    }
}
