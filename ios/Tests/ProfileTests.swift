import XCTest

/// GET /datacenter/profiles decodes (full, sparse, garbage) and ProfileLayout's geometry.
final class ProfileTests: XCTestCase {
    private func decode(_ json: String) throws -> ProfilesReport {
        try JSON.decoder.decode(ProfilesReport.self, from: Data(json.utf8))
    }

    private func bin(_ hour: Int, median: Double? = 60, low: Double? = 55, high: Double? = 65,
                     latest: Double? = nil, flag: String? = nil) -> ProfileBin {
        ProfileBin(hour: hour, median: median, low: low, high: high, n: 20, latest: latest, flag: flag)
    }

    private func night(_ bins: [ProfileBin], summary: String? = nil, nights: Int? = 27) -> SignalProfile {
        SignalProfile(key: "heart_rate", title: "Heart rate", unit: "bpm", span: "night",
                      goodDirection: "lower", nights: nights, bins: bins, summary: summary,
                      tone: summary == nil ? "usual" : "attention")
    }

    // MARK: decoding

    func testFullReport() throws {
        let r = try decode("""
        {"days": 30, "generated": "2026-12-17T07:42", "night": "2026-12-16", "day": "2026-12-17",
         "profiles": [
          {"key": "heart_rate", "title": "Heart rate", "unit": "bpm", "span": "night",
           "good_direction": "lower", "source": "apple", "nights": 27,
           "bins": [
             {"hour": 23, "median": 58.1, "low": 55.0, "high": 61.2, "n": 27, "latest": 63.4,
              "z": 2.4, "flag": "high"},
             {"hour": 0, "median": 57.0, "low": 54.0, "high": 60.0, "n": 27, "latest": null,
              "z": null, "flag": null}],
           "summary": "Higher than your usual from 23:00 to 02:00.", "tone": "attention"},
          {"key": "steps", "title": "Steps", "unit": "steps", "span": "day",
           "good_direction": "higher", "source": "health", "nights": 20, "bins": [],
           "summary": null, "tone": "usual"}]}
        """)
        XCTAssertEqual(r.days, 30)
        XCTAssertEqual(r.night, "2026-12-16")
        XCTAssertEqual(r.day, "2026-12-17")
        let ps = try XCTUnwrap(r.profiles)
        XCTAssertEqual(ps.count, 2)
        XCTAssertEqual(ps[0].id, "heart_rate")
        XCTAssertEqual(ps[0].goodDirection, "lower")
        XCTAssertEqual(ps[0].nights, 27)
        XCTAssertEqual(ps[0].toneKind, .attention)
        XCTAssertEqual(ps[0].bins?.count, 2)
        XCTAssertEqual(ps[0].bins?[0].latest, 63.4)
        XCTAssertEqual(ps[0].bins?[0].isHigh, true)
        XCTAssertEqual(ps[0].bins?[0].isFlagged, true)
        XCTAssertNil(ps[0].bins?[1].latest)
        XCTAssertEqual(ps[0].bins?[1].isFlagged, false)
        XCTAssertNil(ps[1].summary)
        XCTAssertEqual(ps[1].bins, [])
        XCTAssertEqual(ps[0].latestLabel, "Last night")
        XCTAssertEqual(ps[1].latestLabel, "Today")
        XCTAssertEqual(ps[0].usualLabel(days: 30), "Your usual, 30 days")
    }

    func testSparseAndGarbage() throws {
        XCTAssertNil(try decode("{}").profiles)
        let empty = try decode("{\"profiles\": []}")
        XCTAssertEqual(empty.profiles, [])
        let r = try decode("""
        {"days": "30", "profiles": [5, null,
          {"key": "a", "bins": [7, {"hour": "3", "median": "x", "low": 1, "high": null}],
           "tone": "sparkly", "nights": "n/a"},
          {"title": "No key"}]}
        """)
        XCTAssertEqual(r.days, 30)
        let ps = try XCTUnwrap(r.profiles)
        XCTAssertEqual(ps.count, 2)
        XCTAssertEqual(ps[0].toneKind, .unknown)
        XCTAssertNil(ps[0].nights)
        XCTAssertEqual(ps[0].bins?.count, 1)
        XCTAssertEqual(ps[0].bins?[0].hour, 3)
        XCTAssertNil(ps[0].bins?[0].median)
        XCTAssertEqual(ps[1].id, "No key")
        XCTAssertEqual(ps[1].displayTitle, "No key")
    }

    // MARK: layout

    func testEmptyProfile() {
        let l = ProfileLayout.make(SignalProfile(key: "x", title: "Steps", span: "day"))
        XCTAssertTrue(l.isEmpty)
        XCTAssertFalse(l.hasLatest)
        XCTAssertEqual(l.count, 0)
        XCTAssertTrue(l.band.isEmpty)
        XCTAssertTrue(l.median.isEmpty)
        XCTAssertTrue(l.latest.isEmpty)
        XCTAssertTrue(l.xLabels.isEmpty)
        XCTAssertLessThan(l.yMin, l.yMax)
        XCTAssertEqual(l.spoken, "Steps by hour. Nothing recorded yet.")
    }

    func testBinsWithNothingAreEmpty() {
        let l = ProfileLayout.make(night([bin(20, median: nil, low: nil, high: nil),
                                          bin(21, median: nil, low: nil, high: nil)]))
        XCTAssertTrue(l.isEmpty)
        XCTAssertEqual(l.count, 2)
    }

    func testRunsSplitAtGaps() {
        let bins: [ProfileBin] = [
            bin(20, latest: 61), bin(21, latest: 62),
            bin(22, median: nil, low: nil, high: nil, latest: nil),
            bin(23, latest: 70), bin(0, latest: nil), bin(1, latest: 66),
        ]
        let l = ProfileLayout.make(night(bins))
        XCTAssertEqual(l.band.count, 2)
        XCTAssertEqual(l.band[0].map { $0.x }, [0, 1])
        XCTAssertEqual(l.band[1].map { $0.x }, [3, 4, 5])
        XCTAssertEqual(l.median.count, 2)
        XCTAssertEqual(l.median[1].map { $0.run }, [1, 1, 1])
        // latest: 0,1 | 3 | 5 : two single points stand alone
        XCTAssertEqual(l.latest.count, 3)
        XCTAssertEqual(l.latest[0].map { $0.x }, [0, 1])
        XCTAssertEqual(l.latestDots.map { $0.x }, [3, 5])
        XCTAssertEqual(l.latestDots.map { $0.y }, [70, 66])
        XCTAssertTrue(l.hasLatest)
    }

    func testBandWithoutUsualButLatestStillDrawn() {
        let l = ProfileLayout.make(night([bin(20, median: nil, low: nil, high: nil, latest: 80)]))
        XCTAssertFalse(l.isEmpty)
        XCTAssertTrue(l.band.isEmpty)
        XCTAssertEqual(l.latestDots.count, 1)
    }

    func testBandEdgesAreOrdered() {
        let l = ProfileLayout.make(night([bin(20, low: 70, high: 50)]))
        XCTAssertEqual(l.band[0][0].low, 50)
        XCTAssertEqual(l.band[0][0].high, 70)
    }

    func testPaddingIsEightPercent() {
        // data 50...100: range 50, pad 4
        let l = ProfileLayout.make(night([bin(20, median: 75, low: 50, high: 70, latest: 100)]))
        XCTAssertEqual(l.yMin, 46, accuracy: 1e-9)
        XCTAssertEqual(l.yMax, 104, accuracy: 1e-9)
    }

    func testFlatDataNeverZeroHeight() {
        let l = ProfileLayout.make(night([bin(20, median: 60, low: 60, high: 60, latest: 60),
                                          bin(21, median: 60, low: 60, high: 60, latest: 60)]))
        XCTAssertLessThan(l.yMin, 60)
        XCTAssertGreaterThan(l.yMax, 60)
        let zero = ProfileLayout.make(night([bin(20, median: 0, low: 0, high: 0, latest: 0)]))
        XCTAssertLessThan(zero.yMin, zero.yMax)
    }

    func testNonNegativeDataDoesNotDipBelowZero() {
        let p = SignalProfile(key: "steps", title: "Steps", span: "day",
                              bins: [bin(0, median: 0, low: 0, high: 10, latest: 500)])
        let l = ProfileLayout.make(p)
        XCTAssertEqual(l.yMin, 0)
        XCTAssertGreaterThan(l.yMax, 500)
    }

    func testNegativeDataKeepsNegativeRange() {
        let l = ProfileLayout.make(night([bin(20, median: -5, low: -10, high: -1, latest: -3)]))
        XCTAssertLessThan(l.yMin, -10)
    }

    func testSinglePoint() {
        let l = ProfileLayout.make(night([bin(23, latest: 63)]))
        XCTAssertEqual(l.count, 1)
        XCTAssertEqual(l.band.count, 1)
        XCTAssertEqual(l.median[0].count, 1)
        XCTAssertEqual(l.latestDots.count, 1)
        XCTAssertEqual(l.xLabels.map { $0.text }, ["23"])
    }

    func testFlaggedPoints() {
        let bins: [ProfileBin] = [
            bin(23, latest: 70, flag: "high"), bin(0, latest: 61),
            bin(1, latest: 40, flag: "low"),
            bin(2, latest: nil, flag: "high"),   // a flag without a value cannot be drawn
        ]
        let l = ProfileLayout.make(night(bins, summary: "Higher than your usual."))
        XCTAssertEqual(l.flagged.map { $0.x }, [0, 2])
        XCTAssertEqual(l.flagged.map { $0.isHigh }, [true, false])
        XCTAssertEqual(l.flagged.map { $0.y }, [70, 40])
    }

    func testXLabelsAcrossMidnight() {
        let hours: [Int] = [20, 21, 22, 23, 0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11]
        let l = ProfileLayout.make(night(hours.map { bin($0) }))
        XCTAssertEqual(l.hours, hours)
        XCTAssertEqual(l.xLabels.map { $0.text }, ["20", "23", "02", "05", "08", "11"])
        XCTAssertEqual(l.xLabels.map { $0.x }, [0, 3, 6, 9, 12, 15])
    }

    func testDaySpanLabels() {
        let p = SignalProfile(key: "steps", title: "Steps", span: "day",
                              bins: (0..<24).map { bin($0) })
        let l = ProfileLayout.make(p)
        XCTAssertEqual(l.xLabels.map { $0.text },
                       ["00", "03", "06", "09", "12", "15", "18", "21"])
    }

    func testMissingHourFallsBackToSpanOrder() {
        let p = SignalProfile(key: "k", span: "night",
                              bins: [ProfileBin(median: 1, low: 0, high: 2),
                                     ProfileBin(median: 1, low: 0, high: 2),
                                     ProfileBin(median: 1, low: 0, high: 2),
                                     ProfileBin(median: 1, low: 0, high: 2),
                                     ProfileBin(median: 1, low: 0, high: 2)])
        XCTAssertEqual(ProfileLayout.make(p).hours, [20, 21, 22, 23, 0])
    }

    func testNonFiniteValuesAreIgnored() {
        let l = ProfileLayout.make(night([bin(20, median: .nan, low: .infinity, high: 5, latest: .nan)]))
        XCTAssertTrue(l.band.isEmpty)
        XCTAssertTrue(l.median.isEmpty)
        XCTAssertTrue(l.latest.isEmpty)
        XCTAssertTrue(l.yMin.isFinite && l.yMax.isFinite)
    }

    func testHourText() {
        XCTAssertEqual(ProfileLayout.hourText(7), "07:00")
        XCTAssertEqual(ProfileLayout.hourText(23), "23:00")
        XCTAssertEqual(ProfileLayout.hourText(24), "00:00")
    }

    // MARK: spoken

    func testSpokenWithSummary() {
        let l = ProfileLayout.make(night([bin(23, latest: 70, flag: "high")],
                                         summary: "Higher than your usual from 23:00 to 02:00."))
        XCTAssertEqual(l.spoken, "Heart rate by hour. Last night: Higher than your usual from 23:00 to 02:00. Your usual rests on 27 nights.")
    }

    func testSpokenWithinUsual() {
        let l = ProfileLayout.make(night([bin(23, latest: 60)], nights: 1))
        XCTAssertEqual(l.spoken, "Heart rate by hour. Last night was within your usual range. Your usual rests on 1 night.")
    }

    func testSpokenWithoutLatestAndDaySpan() {
        let p = SignalProfile(key: "steps", title: "Steps", span: "day", nights: 14,
                              bins: [bin(0, latest: nil)])
        XCTAssertEqual(ProfileLayout.make(p).spoken,
                       "Steps by hour. Nothing recorded for today yet. Your usual rests on 14 days.")
    }

    func testNoEmDashesInSpoken() {
        let l = ProfileLayout.make(night([bin(23, latest: 60)]))
        XCTAssertFalse(l.spoken.contains("\u{2014}"))
    }
}
