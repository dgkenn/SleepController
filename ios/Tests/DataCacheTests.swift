import XCTest

final class DataCacheTests: XCTestCase {
    private let t0 = Date(timeIntervalSince1970: 1_800_000_000)

    private func body(_ s: String) -> Data { Data(s.utf8) }

    func testARoundTripKeepsTheBytes() {
        var f = DataCacheFile()
        XCTAssertTrue(DataCache.put(&f, key: .summary, body: body("{\"night\":\"2026-12-22\"}"), at: t0))
        XCTAssertTrue(DataCache.put(&f, key: .trends, body: body("{\"days\":90}"), at: t0, days: 90))
        let data = DataCache.encodeFile(f)
        let back = DataCache.decodeFile(data)
        XCTAssertEqual(back, f)
        XCTAssertEqual(back?.replies["summary"]?.body, body("{\"night\":\"2026-12-22\"}"))
    }

    func testAFileThatDoesNotDecodeIsIgnored() {
        XCTAssertNil(DataCache.decodeFile(nil))
        XCTAssertNil(DataCache.decodeFile(Data()))
        XCTAssertNil(DataCache.decodeFile(body("not json at all")))
        XCTAssertNil(DataCache.decodeFile(body("{\"version\":1}")))
        XCTAssertNil(DataCache.decodeFile(body("{\"version\":1,\"replies\":{\"summary\":{\"savedAt\":\"x\"}}}")))
    }

    func testAnotherVersionIsIgnored() {
        let f = DataCacheFile(version: DataCache.version + 1, replies: [:])
        XCTAssertNil(DataCache.decodeFile(DataCache.encodeFile(f)))
    }

    func testPlaceholdersEmptyAndHugeRepliesAreNotKept() {
        var f = DataCacheFile()
        XCTAssertFalse(DataCache.put(&f, key: .summary, body: Data(), at: t0))
        XCTAssertFalse(DataCache.put(&f, key: .summary, body: body("{\"computing\":true,\"night\":null}"), at: t0))
        XCTAssertFalse(DataCache.put(&f, key: .summary,
                                     body: Data(count: DataCache.maxBodyBytes + 1), at: t0))
        XCTAssertTrue(f.replies.isEmpty)
        XCTAssertTrue(DataCache.isPlaceholder(body("{\"computing\": true}")))
        XCTAssertFalse(DataCache.isPlaceholder(body("{\"computing\": false}")))
        XCTAssertFalse(DataCache.isPlaceholder(body("[1,2]")))
    }

    func testAPlaceholderNeverReplacesAGoodReply() {
        var f = DataCacheFile()
        DataCache.put(&f, key: .lastNight, body: body("{\"date\":\"2026-12-22\"}"), at: t0)
        DataCache.put(&f, key: .lastNight, body: body("{\"computing\":true}"), at: t0.addingTimeInterval(60))
        XCTAssertEqual(f.replies["lastNight"]?.body, body("{\"date\":\"2026-12-22\"}"))
        XCTAssertEqual(f.replies["lastNight"]?.savedAt, t0)
    }

    func testOldAndFutureRepliesAreNotUsed() {
        var f = DataCacheFile()
        DataCache.put(&f, key: .drivers, body: body("{}"), at: t0)
        XCTAssertNotNil(DataCache.usable(f, key: .drivers, now: t0.addingTimeInterval(3600)))
        XCTAssertNil(DataCache.usable(f, key: .drivers, now: t0.addingTimeInterval(DataCache.maxAge + 1)))
        XCTAssertNil(DataCache.usable(f, key: .drivers, now: t0.addingTimeInterval(-3600)))
        XCTAssertNil(DataCache.usable(f, key: .biomarkers, now: t0))
        XCTAssertNil(DataCache.usable(nil, key: .drivers, now: t0))
    }

    func testTrendsAreUsedOnlyForTheirSpan() {
        var f = DataCacheFile()
        DataCache.put(&f, key: .trends, body: body("{}"), at: t0, days: 30)
        XCTAssertNotNil(DataCache.usable(f, key: .trends, now: t0, days: 30))
        XCTAssertNil(DataCache.usable(f, key: .trends, now: t0, days: 90))
    }

    func testTheFileIsWrittenAndReadBack() throws {
        let dir = FileManager.default.temporaryDirectory
            .appendingPathComponent("datacache-" + UUID().uuidString, isDirectory: true)
        defer { try? FileManager.default.removeItem(at: dir) }
        let url = DataCache.fileURL(base: dir)
        XCTAssertNil(DataCache.load(from: url))
        var f = DataCacheFile()
        DataCache.put(&f, key: .biomarkers, body: body("{\"markers\":[]}"), at: t0)
        XCTAssertTrue(DataCache.write(f, to: url))
        XCTAssertEqual(DataCache.load(from: url), f)
        // a damaged file on disk is ignored, not an error
        try Data("garbage".utf8).write(to: try XCTUnwrap(url))
        XCTAssertNil(DataCache.load(from: url))
    }

    func testAgeWords() {
        func words(_ s: TimeInterval) -> String {
            DataCache.ageWords(since: t0, now: t0.addingTimeInterval(s))
        }
        XCTAssertEqual(words(0), "just now")
        XCTAssertEqual(words(60), "just now")
        XCTAssertEqual(words(120), "2 min ago")
        XCTAssertEqual(words(12 * 60), "12 min ago")
        XCTAssertEqual(words(3 * 3600), "3 h ago")
        XCTAssertEqual(words(3 * 3600 + 1500), "3 h ago")
        XCTAssertEqual(words(30 * 3600), "yesterday")
        XCTAssertEqual(words(4 * 86_400 + 100), "4 days ago")
        XCTAssertEqual(DataCache.ageWords(since: t0, now: t0.addingTimeInterval(-50)), "just now")
    }

    func testTheLines() {
        let now = t0.addingTimeInterval(3 * 3600)
        XCTAssertEqual(DataCache.savedLine(since: t0, now: now), "Saved copy · Updated 3 h ago")
        XCTAssertEqual(DataCache.failureLine(reason: "The box did not answer.", since: t0, now: now),
                       "Showing the copy from 3 h ago. Couldn't refresh: The box did not answer.")
        XCTAssertEqual(DataCache.failureLine(reason: "The box did not answer.", since: nil, now: now),
                       "The box did not answer.")
    }
}
