import XCTest

final class BiomarkerBucketsTests: XCTestCase {
    private func marker(_ key: String, name: String? = nil, status: String?, value: Double? = nil,
                        low: Double? = nil, high: Double? = nil, good: String? = nil,
                        explain: String? = nil) throws -> Biomarker {
        var parts: [String] = ["\"key\": \"\(key)\""]
        if let name { parts.append("\"name\": \"\(name)\"") }
        if let status { parts.append("\"status\": \"\(status)\"") }
        if let value { parts.append("\"latest\": {\"value\": \(value)}") }
        if let low, let high { parts.append("\"baseline\": {\"low\": \(low), \"high\": \(high)}") }
        if let good { parts.append("\"good_direction\": \"\(good)\"") }
        if let explain { parts.append("\"explain\": \"\(explain)\"") }
        let json = "{" + parts.joined(separator: ",") + "}"
        return try JSON.decoder.decode(Biomarker.self, from: Data(json.utf8))
    }

    func testEmpty() {
        let r = BiomarkerBuckets.split([])
        XCTAssertTrue(r.outside.isEmpty)
        XCTAssertTrue(r.inRange.isEmpty)
        XCTAssertTrue(r.waiting.isEmpty)
    }

    func testBucketsByStatus() throws {
        let r = BiomarkerBuckets.split([
            try marker("a", status: "high", value: 70, low: 50, high: 60),
            try marker("b", status: "normal", value: 55, low: 50, high: 60),
            try marker("c", status: "insufficient"),
            try marker("d", status: nil),
            try marker("e", status: "weird"),
            try marker("f", status: "LOW", value: 40, low: 50, high: 60),
        ])
        XCTAssertEqual(r.outside.compactMap { $0.key }.sorted(), ["a", "f"])
        XCTAssertEqual(r.inRange.compactMap { $0.key }, ["b"])
        XCTAssertEqual(r.waiting.count, 3)
    }

    func testFurthestOutFirstThenLessFavourableSideFirst() throws {
        // all "higher is good": low = unfavourable, high = favourable
        let near = try marker("near", status: "low", value: 48, low: 50, high: 60, good: "higher")
        let far = try marker("far", status: "low", value: 30, low: 50, high: 60, good: "higher")
        let fav = try marker("fav", status: "high", value: 90, low: 50, high: 60, good: "higher")
        let r = BiomarkerBuckets.split([fav, near, far])
        XCTAssertEqual(r.outside.compactMap { $0.key }, ["far", "near", "fav"])
        XCTAssertTrue(BiomarkerBuckets.isFavourable(fav))
        XCTAssertFalse(BiomarkerBuckets.isFavourable(far))
    }

    func testHowFarOutIsInBandWidths() throws {
        let above = try marker("a", status: "high", value: 70, low: 50, high: 60)
        XCTAssertEqual(BiomarkerBuckets.howFarOut(above), 1.0, accuracy: 1e-9)
        let below = try marker("b", status: "low", value: 45, low: 50, high: 60)
        XCTAssertEqual(BiomarkerBuckets.howFarOut(below), 0.5, accuracy: 1e-9)
        let inside = try marker("c", status: "normal", value: 55, low: 50, high: 60)
        XCTAssertEqual(BiomarkerBuckets.howFarOut(inside), 0)
    }

    func testZeroWidthBaselineDoesNotDivideByZero() throws {
        let m = try marker("z", status: "high", value: 12, low: 10, high: 10)
        let d = BiomarkerBuckets.howFarOut(m)
        XCTAssertTrue(d.isFinite)
        XCTAssertGreaterThan(d, 0)
        let zero = try marker("zz", status: "high", value: 1, low: 0, high: 0)
        XCTAssertTrue(BiomarkerBuckets.howFarOut(zero).isFinite)
    }

    func testMissingValueOrBaselineSortsLast() throws {
        let none = try marker("none", status: "high", good: "lower")
        let some = try marker("some", status: "high", value: 70, low: 50, high: 60, good: "lower")
        let r = BiomarkerBuckets.split([none, some])
        XCTAssertEqual(r.outside.compactMap { $0.key }, ["some", "none"])
    }

    func testWaitingSortedByNameIgnoringCase() throws {
        let r = BiomarkerBuckets.split([
            try marker("z", name: "zeta", status: "insufficient"),
            try marker("a", name: "Alpha", status: "insufficient"),
            try marker("m", name: "mid", status: "insufficient"),
        ])
        XCTAssertEqual(r.waiting.compactMap { $0.key }, ["a", "m", "z"])
    }

    func testWaitingReason() throws {
        let plain = try marker("p", status: "insufficient")
        XCTAssertEqual(BiomarkerBuckets.waitingReason(plain), "No value yet.")
        let withText = try marker("q", status: "insufficient", explain: "Needs 7 nights.")
        XCTAssertEqual(BiomarkerBuckets.waitingReason(withText), "Needs 7 nights.")
        let summary = DataSummary(waiting: [SummaryWaiting(keys: ["p"], why: "Watch needed.")])
        XCTAssertEqual(BiomarkerBuckets.waitingReason(plain, summary: summary), "Watch needed.")
        XCTAssertEqual(BiomarkerBuckets.waitingReason(withText, summary: summary), "Needs 7 nights.")
    }

    func testTitles() {
        XCTAssertEqual(BiomarkerBuckets.outsideTitle(3), "Outside your range (3)")
        XCTAssertEqual(BiomarkerBuckets.inRangeTitle(20), "In your range (20)")
        XCTAssertEqual(BiomarkerBuckets.waitingTitle(12), "Still waiting for data (12)")
    }
}
