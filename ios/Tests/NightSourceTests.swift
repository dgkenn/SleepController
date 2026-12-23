import XCTest

final class NightSourceTests: XCTestCase {
    func testTheObjectIsReadOutOfStatus() {
        let body = #"{"state":"IDLE","night_source":{"source":"The bed's own sensors","since":"2026-12-20T00:10","works":["Falling asleep"],"missing":["Heart rate"],"line":"No Watch tonight."}}"#
        let n = NightSourceStatus.parse(statusBody: Data(body.utf8))
        XCTAssertEqual(n?.source, "The bed's own sensors")
        XCTAssertEqual(n?.works, ["Falling asleep"])
        XCTAssertEqual(n?.line, "No Watch tonight.")
    }

    func testAnOlderBoxHasNoLine() {
        XCTAssertNil(NightSourceStatus.parse(statusBody: Data(#"{"state":"IDLE"}"#.utf8)))
        XCTAssertNil(NightSourceStatus.parse(statusBody: Data("not json".utf8)))
    }

    func testANullSourceStillShowsItsLine() {
        let body = #"{"night_source":{"source":null,"since":null,"works":[],"missing":[],"line":"Nothing is reading you right now."}}"#
        let n = NightSourceStatus.parse(statusBody: Data(body.utf8))
        XCTAssertNil(n?.source)
        XCTAssertTrue(n?.hasLine ?? false)
    }

    func testTheArmbandReplyAndItsFooter() {
        let off = ArmbandBackup.parse(Data(#"{"mode":"off","state":"off"}"#.utf8))
        XCTAssertEqual(off?.isOn, false)
        XCTAssertTrue(off?.footer.hasPrefix("Off") ?? false)
        let on = ArmbandBackup.parse(Data(#"{"mode":"auto","state":"backup"}"#.utf8))
        XCTAssertEqual(on?.isOn, true)
        XCTAssertTrue(on?.footer.contains("reading your heart rate") ?? false)
        let waiting = ArmbandBackup.parse(Data(#"{"mode":"auto","state":{"state":"standby"}}"#.utf8))
        XCTAssertTrue(waiting?.footer.hasPrefix("Waiting") ?? false)
        XCTAssertNil(ArmbandBackup.parse(Data("[]".utf8)))
    }
}
