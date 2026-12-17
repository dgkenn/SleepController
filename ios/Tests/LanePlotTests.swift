import XCTest

/// The night lanes' drawing math (Shared/LanePlot.swift): times and values land in 0...1, a
/// gap starts a new line, "set to" is drawn as steps, and stages fall in their rows.
final class LanePlotTests: XCTestCase {
    private let t0 = Date(timeIntervalSince1970: 1_797_289_200)

    private func at(_ minutes: Double) -> Date { t0.addingTimeInterval(minutes * 60) }

    func testXIsClampedToTheNight() {
        let end = at(100)
        XCTAssertEqual(LanePlot.x(at(0), start: t0, end: end), 0)
        XCTAssertEqual(LanePlot.x(at(50), start: t0, end: end), 0.5, accuracy: 1e-9)
        XCTAssertEqual(LanePlot.x(at(-10), start: t0, end: end), 0)
        XCTAssertEqual(LanePlot.x(at(200), start: t0, end: end), 1)
        XCTAssertEqual(LanePlot.x(at(5), start: t0, end: t0), 0, "an empty night does not divide by zero")
    }

    func testDomainCoversValuesAndBandWithPadding() {
        let d = LanePlot.domain([60, 70], bandLow: 55, bandHigh: 65)
        XCTAssertLessThan(d.lo, 55)
        XCTAssertGreaterThan(d.hi, 70)
        XCTAssertEqual(d.lo, 55 - 15 * 0.08, accuracy: 1e-9)
        XCTAssertEqual(d.hi, 70 + 15 * 0.08, accuracy: 1e-9)
    }

    func testDomainOfAFlatOrEmptySeriesIsNotEmpty() {
        let flat = LanePlot.domain([80, 80, 80])
        XCTAssertLessThan(flat.lo, 80)
        XCTAssertGreaterThan(flat.hi, 80)
        let none = LanePlot.domain([Double.nan])
        XCTAssertEqual(none.lo, 0)
        XCTAssertEqual(none.hi, 1)
    }

    func testAGapStartsANewLine() {
        let pts = [TimelinePoint(t: at(0), value: 1, run: 0), TimelinePoint(t: at(1), value: 2, run: 0),
                   TimelinePoint(t: at(5), value: 3, run: 1)]
        let runs = LanePlot.lines(pts, start: at(0), end: at(10), lo: 0, hi: 4)
        XCTAssertEqual(runs.count, 2)
        XCTAssertEqual(runs[0].count, 2)
        XCTAssertEqual(runs[1], [LanePlotPoint(x: 0.5, y: 0.75)])
        XCTAssertEqual(runs[0][1].y, 0.5, accuracy: 1e-9)
    }

    func testStepsHoldTheOldValueUntilTheNextPoint() {
        let pts = [TimelinePoint(t: at(0), value: 1), TimelinePoint(t: at(10), value: 3)]
        let runs = LanePlot.lines(pts, start: at(0), end: at(10), lo: 0, hi: 4, step: true)
        XCTAssertEqual(runs.count, 1)
        XCTAssertEqual(runs[0], [LanePlotPoint(x: 0, y: 0.25), LanePlotPoint(x: 1, y: 0.25),
                                 LanePlotPoint(x: 1, y: 0.75)])
    }

    func testNonFiniteValuesAreSkipped() {
        let pts = [TimelinePoint(t: at(0), value: .nan), TimelinePoint(t: at(1), value: 2)]
        let runs = LanePlot.lines(pts, start: at(0), end: at(2), lo: 0, hi: 4)
        XCTAssertEqual(runs.flatMap { $0 }.count, 1)
    }

    func testMovementBarsScaleToTheStrongestMinute() {
        let pts = [TimelinePoint(t: at(0), value: 2), TimelinePoint(t: at(5), value: 4),
                   TimelinePoint(t: at(6), value: 0)]
        let bars = LanePlot.bars(pts, start: at(0), end: at(10))
        XCTAssertEqual(bars, [LanePlotPoint(x: 0, y: 0.5), LanePlotPoint(x: 0.5, y: 1)])
        XCTAssertTrue(LanePlot.bars([TimelinePoint(t: at(0), value: 0)], start: at(0), end: at(1)).isEmpty)
    }

    func testStagesFallInTheirRowsAwakeOnTop() {
        let segs = [StageSegment(start: at(0), end: at(30), stage: .light),
                    StageSegment(start: at(30), end: at(60), stage: .deep),
                    StageSegment(start: at(60), end: at(70), stage: .rem),
                    StageSegment(start: at(70), end: at(80), stage: .awake),
                    StageSegment(start: at(80), end: at(80), stage: .awake)]
        let bars = LanePlot.stageBars(segs, start: at(0), end: at(80))
        XCTAssertEqual(bars.map(\.row), [2, 3, 1, 0], "an empty stretch is dropped")
        XCTAssertEqual(bars[1].x0, 0.375, accuracy: 1e-9)
        XCTAssertEqual(bars[1].x1, 0.75, accuracy: 1e-9)
    }

    func testHourTicksAreWholeHoursInsideTheNight() {
        var cal = Calendar(identifier: .gregorian)
        cal.timeZone = TimeZone(identifier: "UTC")!
        let start = Date(timeIntervalSince1970: 1_797_289_200 + 1_800)   // a half hour
        let end = start.addingTimeInterval(3 * 3600)
        let hours = LanePlot.hours(start: start, end: end, calendar: cal)
        XCTAssertEqual(hours.count, 3)
        XCTAssertEqual(hours.first, start.addingTimeInterval(1_800))
        let ticks = LanePlot.hourTicks(start: start, end: end, calendar: cal)
        XCTAssertEqual(ticks[0], 1.0 / 6.0, accuracy: 1e-9)
        XCTAssertTrue(LanePlot.hours(start: end, end: start, calendar: cal).isEmpty)
    }
}
