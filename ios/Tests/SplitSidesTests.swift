import XCTest

/// Split sides (Shared/SplitSides.swift): GET / PUT /bed/sides decoded whatever shape it comes
/// in, your unconfirmed changes shown on top (latest wins), the words for every state, the
/// other side's temperature on the main dial's scale.
final class SplitSidesTests: XCTestCase {
    private func reply(_ json: String) throws -> SidesReply {
        try JSON.decoder.decode(SidesReply.self, from: Data(json.utf8))
    }

    func testDecodesTheBoxsReply() throws {
        let r = try reply("""
        {"split": true, "my_side": "left", "other_side": "right", "chosen_side": "left",
         "assigned_side": "left", "separate": false, "temp_f": 74.5, "on": true, "on_at": "22:30",
         "off_at": "", "state": "needs_person", "bed_temp_f": null, "detail": null}
        """)
        XCTAssertEqual(r.split, true)
        XCTAssertEqual(r.mySide, "left")
        XCTAssertEqual(r.otherSide, "right")
        XCTAssertEqual(r.chosenSide, "left")
        XCTAssertEqual(r.separate, false)
        XCTAssertEqual(r.tempF, 74.5)
        XCTAssertEqual(r.onAt, "22:30")
        XCTAssertEqual(r.offAt, "")
        XCTAssertEqual(r.state, "needs_person")
        XCTAssertNil(r.bedTempF)
    }

    func testMissingAndWrongFieldsDecode() throws {
        let empty = try reply("{}")
        XCTAssertNil(empty.split)
        XCTAssertNil(empty.state)
        let odd = try reply(#"{"split": "yes", "temp_f": "warm", "separate": null, "state": 4, "extra": 1}"#)
        XCTAssertNil(odd.split)
        XCTAssertNil(odd.tempF)
        XCTAssertNil(odd.separate)
        XCTAssertNil(odd.state)
        // not even an object
        let none = try reply("[1, 2]")
        XCTAssertNil(none.split)
        // chosen side unset: the question is asked, never guessed
        let unset = try reply(#"{"split": true, "my_side": "left", "chosen_side": null}"#)
        XCTAssertNil(unset.chosenSide)
        XCTAssertTrue(SplitSides.needsSideChoice(SplitSides.shown(reply: unset, pending: SidesPatch())))
    }

    func testPatchSendsOnlyWhatWasTouched() {
        XCTAssertTrue(SidesPatch().json().isEmpty)
        XCTAssertTrue(SidesPatch().isEmpty)
        let j = SidesPatch(split: true, tempF: 74.54, offAt: "").json()
        XCTAssertEqual(j["split"] as? Bool, true)
        XCTAssertEqual(j["temp_f"] as? Double, 74.5)
        XCTAssertEqual(j["off_at"] as? String, "")          // "" clears the time
        XCTAssertNil(j["on"])
        XCTAssertNil(j["on_at"])
        XCTAssertNil(j["my_side"])
        XCTAssertEqual(SidesPatch(mySide: "right").json()["my_side"] as? String, "right")
    }

    func testLatestTapWinsAndNothingIsLost() {
        var p = SidesPatch(tempF: 74)
        p = p.merged(with: SidesPatch(tempF: 76))
        p = p.merged(with: SidesPatch(on: false))
        XCTAssertEqual(p.tempF, 76)
        XCTAssertEqual(p.on, false)
        // 76 went out; a tap to 78 came in meanwhile: only 78 is still waiting
        let sent = SidesPatch(tempF: 76, on: false)
        let waiting = p.merged(with: SidesPatch(tempF: 78)).removing(sent)
        XCTAssertEqual(waiting, SidesPatch(tempF: 78))
        // everything confirmed
        XCTAssertTrue(p.removing(p).isEmpty)
    }

    func testShownPutsYourChangesOnTopOfTheBoxs() throws {
        let r = try reply(#"{"split": false, "temp_f": 74, "on": true, "chosen_side": "left", "state": "unused"}"#)
        var s = SplitSides.shown(reply: r, pending: SidesPatch())
        XCTAssertFalse(s.split)
        XCTAssertEqual(s.tempF, 74)
        XCTAssertEqual(s.otherSide, "right")
        s = SplitSides.shown(reply: r, pending: SidesPatch(split: true, tempF: 72))
        XCTAssertTrue(s.split)
        XCTAssertEqual(s.tempF, 72)
        XCTAssertEqual(s.state, "sending")               // a change on its way says so
        // nothing known at all (the first look): off, a mild default, nothing guessed
        let blank = SplitSides.shown(reply: nil, pending: SidesPatch())
        XCTAssertFalse(blank.split)
        XCTAssertEqual(blank.tempF, SplitSides.defaultTempF)
        XCTAssertNil(blank.chosenSide)
        // choosing right makes the other side the left, at once
        let right = SplitSides.shown(reply: r, pending: SidesPatch(mySide: "right"))
        XCTAssertEqual(right.chosenSide, "right")
        XCTAssertEqual(right.otherSide, "left")
    }

    func testTemperatureIsOnTheMainDialsScale() {
        XCTAssertEqual(SplitSides.dialText(tempF: Dial.fahrenheit(level: -40)), "\u{2212}4.0")
        XCTAssertEqual(SplitSides.dialText(tempF: Dial.fahrenheit(level: 20)), "+2.0")
        let up = SplitSides.stepped(tempF: Dial.fahrenheit(level: -40), steps: 1)
        XCTAssertEqual(Dial.level(fahrenheit: up), -30)
        let down = SplitSides.stepped(tempF: Dial.fahrenheit(level: -40), steps: -1)
        XCTAssertEqual(Dial.level(fahrenheit: down), -50)
        // the ends of the dial stay put
        XCTAssertEqual(SplitSides.stepped(tempF: Dial.maxF, steps: 1), Dial.maxF, accuracy: 0.11)
        XCTAssertEqual(SplitSides.stepped(tempF: Dial.minF, steps: -1), Dial.minF, accuracy: 0.11)
    }

    func testTimes() {
        XCTAssertEqual(SplitSides.clock("22:30")?.hour, 22)
        XCTAssertEqual(SplitSides.clock("22:30")?.minute, 30)
        XCTAssertNil(SplitSides.clock(""))
        XCTAssertNil(SplitSides.clock("25:00"))
        XCTAssertEqual(SplitSides.hhmm(hour: 7, minute: 5), "07:05")
    }

    private func shown(_ state: String, detail: String? = nil, on: Bool = true, split: Bool = true,
                       mine: String? = "left", other: String = "right", temp: Double = 74) -> SidesShown {
        SidesShown(split: split, tempF: temp, on: on, onAt: "", offAt: "", mySide: mine,
                   chosenSide: mine, otherSide: other, state: state, detail: detail)
    }

    func testTheRowSaysWhatIsGoingOn() {
        XCTAssertEqual(SplitSides.rowLine(shown("unused", split: false)), "Both sides the same")
        XCTAssertEqual(SplitSides.rowLine(shown("ok")), "Right side 74°F")
        XCTAssertEqual(SplitSides.rowLine(shown("off", on: false)), "Right side off")
        XCTAssertEqual(SplitSides.mineLine(shown("ok")), "Your side (left) · automatic")
        XCTAssertEqual(SplitSides.mineLine(shown("ok", mine: nil)), "Your side · automatic")
    }

    /// 2026-12-26: the card said "Right side 78°F" all night with nothing sent to that side.
    func testASideThatCannotBeSetSaysSoAndHowToFixIt() {
        var s = shown("needs_person")
        s.assignedSide = "both"
        XCTAssertTrue(s.needsSetup)
        XCTAssertEqual(SplitSides.rowLine(s), "Right side not set up yet")
        XCTAssertTrue(SplitSides.setupWhy(s).hasPrefix("Your Eight Sleep account has both sides"))
        XCTAssertEqual(SplitSides.setupSteps(s).count, 3)
        XCTAssertEqual(SplitSides.setupSteps(s)[0],
                       "In the Eight Sleep app, set your side to left, not both sides.")
        s.assignedSide = "left"                       // moved already: only the other person is missing
        XCTAssertEqual(SplitSides.setupSteps(s).count, 2)
        XCTAssertTrue(SplitSides.setupSteps(s)[0].contains("right side"))
        XCTAssertFalse(shown("ok").needsSetup)
        XCTAssertFalse(shown("needs_person", split: false).needsSetup)
    }

    func testAChangeWaitingToBeSentDoesNotHideThatNothingCanBe() {
        var r = SidesReply()
        r.split = true
        r.state = "needs_person"
        r.assignedSide = "both"
        let s = SplitSides.shown(reply: r, pending: SidesPatch(tempF: 72))
        XCTAssertTrue(s.needsSetup)
        XCTAssertEqual(s.assignedSide, "both")
        r.state = "ok"
        XCTAssertEqual(SplitSides.shown(reply: r, pending: SidesPatch(tempF: 72)).state, "sending")
    }

    func testEveryStateInPlainWords() {
        XCTAssertEqual(SplitSides.stateLine(shown("needs_person")),
                       "The right side needs its own Eight Sleep profile. In the Eight Sleep app, set yourself to the left side and add the other person on the right. This starts by itself after that.")
        XCTAssertEqual(SplitSides.stateLine(shown("needs_person", mine: "right", other: "left")),
                       "The left side needs its own Eight Sleep profile. In the Eight Sleep app, set yourself to the right side and add the other person on the left. This starts by itself after that.")
        XCTAssertEqual(SplitSides.stateLine(shown("by_hand")),
                       "Changed on that side. Change it here to take over.")
        XCTAssertEqual(SplitSides.stateLine(shown("sending")), "Setting the right side…")
        XCTAssertEqual(SplitSides.stateLine(shown("not_following")),
                       "The right side isn't taking it yet. Still trying.")
        XCTAssertEqual(SplitSides.stateLine(shown("ok")), "The right side is holding 74°F.")
        XCTAssertEqual(SplitSides.stateLine(shown("off", on: false)), "The right side is off.")
        XCTAssertEqual(SplitSides.stateLine(shown("waiting")),
                       "Waiting for the bed's computer to report the right side.")
        XCTAssertEqual(SplitSides.stateLine(shown("read_only")),
                       "Nothing is sent to the right side while the bed is view only.")
        let refused = SplitSides.stateLine(shown("refused", detail: "profile not found")) ?? ""
        XCTAssertTrue(refused.contains("profile not found"))
        XCTAssertTrue(refused.contains("In the Eight Sleep app"))
        let noDetail = SplitSides.stateLine(shown("refused")) ?? ""
        XCTAssertTrue(noDetail.hasPrefix("Eight Sleep wouldn't set the right side."))
        XCTAssertNil(SplitSides.stateLine(shown("a_new_state_from_a_newer_box")))
        XCTAssertNil(SplitSides.stateLine(shown("unused")))
    }

    func testWhichStatesAreProblems() {
        for s in ["needs_person", "refused", "not_following", "by_hand"] {
            XCTAssertTrue(SplitSides.isProblem(s), s)
        }
        for s in ["ok", "off", "sending", "waiting", "unused", "read_only"] {
            XCTAssertFalse(SplitSides.isProblem(s), s)
        }
    }
}
