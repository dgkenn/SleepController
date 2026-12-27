import XCTest

final class AlarmLineTests: XCTestCase {
    private func status(_ json: String) throws -> BedStatus {
        try JSON.decoder.decode(BedStatus.self, from: Data(json.utf8))
    }

    private func bed(_ state: String, wake: String? = nil, ringing: Bool = false,
                     source: String = "eight_sleep_app") throws -> BedStatus {
        let w = wake.map { "\"wake\":{\"wake_time\":\"\($0)\"}," } ?? ""
        return try status("""
        {\(w)"wake_alert":{"ringing":\(ringing),
         "bed":{"state":"\(state)","time":"07:36","source":"\(source)","repeats":true}}}
        """)
    }

    func testEachStateInWords() throws {
        XCTAssertEqual(AlarmLine.text(try bed("armed")), "Alarm 7:36 AM")
        XCTAssertEqual(AlarmLine.sourceLine(try bed("armed")), "From the Eight Sleep app, repeats")
        XCTAssertEqual(AlarmLine.text(try bed("off_tonight")), "Alarm off tonight ✓")
        XCTAssertEqual(AlarmLine.text(try bed("still_on")),
                       "The bed still has an alarm at 7:36 AM. Trying again.")
        XCTAssertEqual(AlarmLine.text(try bed("none")), "No alarm tonight")
        XCTAssertEqual(AlarmLine.text(try bed("unknown")), "Can't tell if the bed has an alarm")
        XCTAssertEqual(AlarmLine.text(try bed("something new")), "Can't tell if the bed has an alarm")
    }

    func testStillOnAndUnknownCanBeTurnedOff() throws {
        for s in ["armed", "still_on", "unknown"] {
            XCTAssertTrue(AlarmLine.canTurnOff(try bed(s)), s)
        }
        for s in ["off_tonight", "none"] {
            XCTAssertFalse(AlarmLine.canTurnOff(try bed(s)), s)
        }
    }

    func testAnOlderBoxGoesByWake() throws {
        let armed = try status(#"{"wake":{"wake_time":"19:05"},"wake_alert":{"ringing":false}}"#)
        XCTAssertNil(armed.wakeAlert?.bed)
        XCTAssertEqual(AlarmLine.text(armed), "Alarm 7:05 PM")
        XCTAssertEqual(AlarmLine.text(try status("{}")), "No alarm tonight")
        XCTAssertFalse(AlarmLine.isDone(.turnOff, armed))
        XCTAssertTrue(AlarmLine.isDone(.turnOff, try status("{}")))
    }

    func testAWrongShapeNeverFailsTheStatus() throws {
        let s = try status(#"{"state":"idle","wake_alert":{"ringing":true,"bed":"oops"}}"#)
        XCTAssertEqual(s.wakeAlert?.ringing, true)
        XCTAssertEqual(AlarmLine.state(s), .noAlarm)
    }

    func testTheAppsOwnAlarmIsNotHiddenByABedWithoutOne() throws {
        XCTAssertEqual(AlarmLine.text(try bed("none", wake: "06:00", source: "app")), "Alarm 6:00 AM")
    }

    func testWhatCountsAsDone() throws {
        XCTAssertTrue(AlarmLine.isDone(.turnOff, try bed("off_tonight")))
        XCTAssertTrue(AlarmLine.isDone(.turnOff, try bed("none")))
        XCTAssertFalse(AlarmLine.isDone(.turnOff, try bed("none", wake: "07:00")))
        for s in ["armed", "still_on", "unknown"] {
            XCTAssertFalse(AlarmLine.isDone(.turnOff, try bed(s)), s)
            XCTAssertFalse(AlarmLine.isDone(.stop, try bed(s)), s)
        }
        XCTAssertFalse(AlarmLine.isDone(.stop, try bed("off_tonight", ringing: true)))
        XCTAssertTrue(AlarmLine.isDone(.stop, try bed("off_tonight")))
        XCTAssertTrue(AlarmLine.isDone(.turnOn, try bed("armed")))
    }

    func testSiriStopsARingingAlarm() throws {
        XCTAssertEqual(AlarmLine.goal(for: try bed("armed", ringing: true)), .stop)
        XCTAssertEqual(AlarmLine.goal(for: try bed("armed")), .turnOff)
        XCTAssertEqual(AlarmLine.goal(for: nil), .stop)
    }

    // MARK: delivery

    func testRetrySchedule() {
        XCTAssertEqual(AlarmRetry.atS, [1, 3, 6, 12, 20, 30])
        XCTAssertEqual(AlarmRetry.waits(), [1, 2, 3, 6, 8, 10])
    }

    @MainActor
    func testGivesUpAfterTheLastTry() async {
        var tries = 0
        var slept = 0.0
        do {
            _ = try await AlarmRetry.send({ tries += 1; throw APIError.unreachable("x") },
                                          cancelled: { false }, sleep: { slept += $0 })
            XCTFail("should have thrown")
        } catch {}
        XCTAssertEqual(tries, 7)
        XCTAssertEqual(slept, 30, accuracy: 0.001)
    }

    @MainActor
    func testARefusalIsNotRetried() async {
        var tries = 0
        _ = try? await AlarmRetry.send({ tries += 1; throw APIError.http(422, "") },
                                       cancelled: { false }, sleep: { _ in })
        XCTAssertEqual(tries, 1)
    }

    @MainActor
    func testTurningItBackOnStopsTheRetries() async {
        var tries = 0
        var off = false
        let out = await AlarmRetry.carryOut(.turnOff, send: { tries += 1; throw APIError.unreachable("x") },
                                            status: { BedStatus() }, cancelled: { off },
                                            sleep: { _ in off = true })
        XCTAssertEqual(out, .cancelled)
        XCTAssertEqual(tries, 1)
    }

    /// "Off" on the Watch still being retried when a new alarm is set on the phone: it stays.
    @MainActor
    func testALateOffDoesNotWipeANewAlarm() async throws {
        let new = try bed("armed", wake: "06:30", source: "app")
        let same = try bed("armed", wake: "07:36")
        for (now, sends) in [(new, 1), (same, 2)] {
            var tries = 0
            let out = await AlarmRetry.carryOut(.turnOff, send: {
                tries += 1
                if tries == 1 { throw APIError.unreachable("x") }
            }, status: { now }, cancelled: { false },
               replaced: { AlarmLine.isNewAlarm($0, before: "07:36") }, sleep: { _ in })
            XCTAssertEqual(tries, sends)
            XCTAssertEqual(out, sends == 1 ? .cancelled : .notConfirmed)
        }
    }

    @MainActor
    func testDoneOnlyOnceTheStatusShowsIt() async throws {
        var seen = [try bed("still_on"), try bed("off_tonight")]
        let out = await AlarmRetry.carryOut(.turnOff, send: {}, status: { seen.removeFirst() },
                                            cancelled: { false }, sleep: { _ in })
        XCTAssertEqual(out, .done)
        let stuck = try bed("still_on")
        let no = await AlarmRetry.carryOut(.turnOff, send: {}, status: { stuck },
                                           cancelled: { false }, sleep: { _ in })
        XCTAssertEqual(no, .notConfirmed)
    }

    func testALateMessageFromTheWatchIsDropped() throws {
        let d = try XCTUnwrap(UserDefaults(suiteName: "alarm.relay.tests"))
        d.removePersistentDomain(forName: "alarm.relay.tests")
        let now = Date()
        let off = AlarmRelay(off: true, at: now.addingTimeInterval(-60))
        XCTAssertEqual(AlarmRelay(off.payload)?.off, true)
        XCTAssertTrue(off.applies(now: now, in: d))
        AlarmSwitch.markOn(now.addingTimeInterval(-30), in: d)
        XCTAssertFalse(off.applies(now: now, in: d))
        XCTAssertFalse(AlarmRelay(off: true, at: now.addingTimeInterval(-86400)).applies(now: now, in: d))
    }

    func testACancelWinsOverWorkInFlight() async {
        let chain = CancellableChain()
        let task = chain.enqueue { g in
            try? await Task.sleep(nanoseconds: 100_000_000)
            XCTAssertFalse(chain.isCurrent(g))
        }
        chain.cancel()
        await task.value
    }
}
