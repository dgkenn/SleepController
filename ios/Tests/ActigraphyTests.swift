import XCTest

/// The Watch's movement counts must equal the box's (scripts/polar_pmd.py actigraphy_counts):
/// the controller's wake threshold (PIM >= 5 within a minute) is in those units.
final class ActigraphyTests: XCTestCase {
    func testMatchesTheBoxOnAKnownWindow() {
        // python: polar_pmd.actigraphy_counts([1.0 + 0.05*((i % 7) - 3)/3 for i in range(100)])
        //   -> pim 2.89333, zcm 28, mad 0.028933, std 0.033531, pmax 0.05083, n 100
        // typed step by step: Xcode 26.6 gave up type-checking the one-line form
        let mags: [Double] = (0..<100).map { (i: Int) -> Double in
            let step = Double((i % 7) - 3)
            return 1.0 + 0.05 * step / 3.0
        }
        let c = Actigraphy.counts(magnitudes: mags)
        let j = c.json(fs: 50)
        XCTAssertEqual(j["pim"] as? Double ?? -1, 2.89333, accuracy: 1e-5)
        XCTAssertEqual(c.zcm, 28)
        XCTAssertEqual(j["mad"] as? Double ?? -1, 0.028933, accuracy: 1e-6)
        XCTAssertEqual(j["std"] as? Double ?? -1, 0.033531, accuracy: 1e-6)
        XCTAssertEqual(j["pmax"] as? Double ?? -1, 0.05083, accuracy: 1e-5)
        XCTAssertEqual(c.n, 100)
    }

    func testStillWristIsZeroAndEmptyIsSafe() {
        let still = Actigraphy.counts(magnitudes: Array(repeating: 1.0, count: 50))
        XCTAssertEqual(still.pim, 0)
        XCTAssertEqual(still.zcm, 0)
        XCTAssertEqual(Actigraphy.counts(magnitudes: []).n, 0)
    }

    func testTriaxialUsesTheMagnitude() {
        let c = Actigraphy.counts(x: [0, 0], y: [0, 0], z: [1, 1])
        XCTAssertEqual(c.pim, 0)
        XCTAssertEqual(c.n, 2)
    }
}
