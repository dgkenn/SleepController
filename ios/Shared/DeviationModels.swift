import Foundation

// GET /datacenter/deviations?days=N (docs/DATA_TAB_V2.md D1): one row per measure, one cell per
// night, coloured by how far that night was from your usual. Plus the trends' event marks
// (D3). Foundation only; same lenient decoding as DataCenterModels.

public struct DeviationCell: Decodable, Equatable, Sendable {
    public var date: String?
    public var value: Double?
    public var z: Double?
    /// usual | attention | good | none
    public var tone: String?

    public init(date: String? = nil, value: Double? = nil, z: Double? = nil, tone: String? = nil) {
        self.date = date; self.value = value; self.z = z; self.tone = tone
    }

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: DCAnyKey.self)
        date = c.dcText("date")
        value = c.dcNumber("value")
        z = c.dcNumber("z")
        tone = c.dcText("tone")
    }
}

public struct DeviationRow: Decodable, Equatable, Sendable, Identifiable {
    public var key: String?
    public var title: String?
    /// biomarker | night
    public var kind: String?
    public var goodDirection: String?
    public var cells: [DeviationCell]?
    public var unusual: Int?

    public var id: String { key ?? title ?? "row" }
    public var displayTitle: String { title ?? key.map { DCKey.human($0) } ?? "Measure" }

    public init(key: String? = nil, title: String? = nil, kind: String? = nil,
                goodDirection: String? = nil, cells: [DeviationCell]? = nil, unusual: Int? = nil) {
        self.key = key; self.title = title; self.kind = kind
        self.goodDirection = goodDirection; self.cells = cells; self.unusual = unusual
    }

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: DCAnyKey.self)
        key = c.dcText("key")
        title = c.dcText("title")
        kind = c.dcText("kind")
        goodDirection = c.dcText("good_direction")
        cells = c.dcList(DeviationCell.self, "cells")
        unusual = c.dcInt("unusual")
    }
}

public struct DeviationReport: Decodable, Equatable, Sendable {
    public var days: Int?
    public var generated: String?
    /// oldest first
    public var dates: [String]?
    public var rows: [DeviationRow]?
    public var worstDates: [String]?

    public init(days: Int? = nil, generated: String? = nil, dates: [String]? = nil,
                rows: [DeviationRow]? = nil, worstDates: [String]? = nil) {
        self.days = days; self.generated = generated; self.dates = dates
        self.rows = rows; self.worstDates = worstDates
    }

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: DCAnyKey.self)
        days = c.dcInt("days")
        generated = c.dcText("generated")
        dates = c.dcLines("dates")
        rows = c.dcList(DeviationRow.self, "rows")
        worstDates = c.dcLines("worst_dates")
    }
}

/// One event mark on a trend chart (additive `events` on /datacenter/trends).
public struct TrendEvent: Decodable, Equatable, Sendable, Identifiable {
    public var date: String?
    /// alcohol | late_meal | caffeine_late | workout | illness | travel | note
    public var kind: String?
    public var label: String?

    public var id: String { (date ?? "") + ":" + (kind ?? "note") }

    public init(date: String? = nil, kind: String? = nil, label: String? = nil) {
        self.date = date; self.kind = kind; self.label = label
    }

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: DCAnyKey.self)
        date = c.dcText("date")
        kind = c.dcText("kind")
        label = c.dcText("label")
    }

    /// A plain word for the mark ("Alcohol"), the box's label when it sent one.
    public var text: String {
        if let l = label?.trimmingCharacters(in: .whitespaces), !l.isEmpty { return l }
        return TrendEvent.kindWord(kind)
    }

    public static func kindWord(_ kind: String?) -> String {
        switch (kind ?? "").lowercased() {
        case "alcohol": return "Alcohol"
        case "late_meal": return "Late meal"
        case "caffeine_late": return "Late caffeine"
        case "workout": return "Workout"
        case "illness": return "Illness"
        case "travel": return "Travel"
        default: return "Note"
        }
    }

    /// An SF Symbol for the kind.
    public var symbol: String {
        switch (kind ?? "").lowercased() {
        case "alcohol": return "wineglass"
        case "late_meal": return "fork.knife"
        case "caffeine_late": return "cup.and.saucer"
        case "workout": return "figure.run"
        case "illness": return "cross.case"
        case "travel": return "airplane"
        default: return "note.text"
        }
    }
}

public extension Array where Element == TrendEvent {
    /// Each event's x on a chart spanning `dates` (oldest first, "yyyy-MM-dd"): 0...1 across,
    /// by the date's position. Events outside the window are dropped.
    func marks(dates: [String]) -> [(event: TrendEvent, x: Double)] {
        guard !dates.isEmpty else { return [] }
        var out: [(event: TrendEvent, x: Double)] = []
        for e in self {
            guard let d = e.date, let i = dates.firstIndex(where: { (s: String) -> Bool in s.hasPrefix(d.prefix(10)) })
            else { continue }
            let x: Double = dates.count > 1 ? Double(i) / Double(dates.count - 1) : 0.5
            out.append((event: e, x: x))
        }
        return out
    }
}

// MARK: - layout

public enum DeviationTone: String, Equatable, Sendable {
    case usual, attention, good, none
}

public struct DeviationLayoutCell: Equatable, Sendable {
    public var date: String
    public var tone: DeviationTone
    public var value: Double?
    public var z: Double?
    /// 0...1: how strong to colour it (|z| / 4); 0 for usual and empty cells
    public var intensity: Double
}

public struct DeviationLayoutRow: Equatable, Sendable, Identifiable {
    public var key: String
    public var title: String
    public var unusual: Int
    public var cells: [DeviationLayoutCell]
    public var spoken: String
    public var id: String { key }
}

public struct DeviationDateLabel: Equatable, Sendable {
    public var column: Int
    public var text: String
}

/// The grid ready to draw: `rows` x `columnCount` cells, all rows the same length and in the
/// order of `dates` (oldest on the left).
public struct DeviationLayout: Equatable, Sendable {
    public var dates: [String]
    public var rows: [DeviationLayoutRow]
    public var rowCount: Int
    public var columnCount: Int
    /// "9 Dec", every 7th column and the last
    public var dateLabels: [DeviationDateLabel]
    /// columns of the report's worst dates
    public var worstColumns: [Int]
    public var isEmpty: Bool
    public var spoken: String

    private static func tone(_ s: String?) -> DeviationTone {
        DeviationTone(rawValue: (s ?? "").lowercased()) ?? .none
    }

    /// `maxRows`: keep the first rows only (they come sorted by how unusual).
    public static func make(_ r: DeviationReport, maxRows: Int? = nil) -> DeviationLayout {
        var src: [DeviationRow] = r.rows ?? []
        if let m = maxRows, m >= 0, src.count > m { src = Array(src.prefix(m)) }
        var dates: [String] = (r.dates ?? []).filter { (s: String) -> Bool in !s.isEmpty }
        if dates.isEmpty, let first = (r.rows ?? []).first(where: { (x: DeviationRow) -> Bool in
            !(x.cells ?? []).isEmpty }) {
            dates = (first.cells ?? []).compactMap { (c: DeviationCell) -> String? in c.date }
        }
        let rows: [DeviationLayoutRow] = src.map { (row: DeviationRow) -> DeviationLayoutRow in
            var byDate: [String: DeviationCell] = [:]
            for c in row.cells ?? [] { if let d = c.date { byDate[d] = c } }
            let cells: [DeviationLayoutCell] = dates.enumerated().map {
                (i: Int, d: String) -> DeviationLayoutCell in
                let cell: DeviationCell? = byDate[d] ?? (byDate.isEmpty && i < (row.cells ?? []).count
                                                         ? (row.cells ?? [])[i] : nil)
                guard let cell else {
                    return DeviationLayoutCell(date: d, tone: .none, value: nil, z: nil, intensity: 0)
                }
                var t: DeviationTone = tone(cell.tone)
                if cell.value == nil && cell.z == nil { t = .none }
                var strength: Double = 0
                if t == .attention || t == .good, let z = cell.z, z.isFinite {
                    strength = min(1, abs(z) / 4)
                }
                return DeviationLayoutCell(date: d, tone: t, value: cell.value, z: cell.z,
                                           intensity: strength)
            }
            let unusual: Int = row.unusual ?? cells.filter { (c: DeviationLayoutCell) -> Bool in
                c.tone == .attention || c.tone == .good }.count
            let title: String = row.displayTitle
            let said: String = unusual == 0 ? "all nights usual"
                : (unusual == 1 ? "1 unusual night" : "\(unusual) unusual nights")
            return DeviationLayoutRow(key: row.id, title: title, unusual: unusual, cells: cells,
                                      spoken: title + ": " + said + ".")
        }
        var labels: [DeviationDateLabel] = []
        for (i, d) in dates.enumerated() where i % 7 == 0 || i == dates.count - 1 {
            if let t = DataFreshness.shortDate(d) { labels.append(DeviationDateLabel(column: i, text: t)) }
        }
        // the last label would sit on top of the previous one
        if labels.count >= 2, let last = labels.last, let prev = labels.dropLast().last,
           last.column - prev.column < 3 {
            labels.remove(at: labels.count - 2)
        }
        let worst: [Int] = (r.worstDates ?? []).compactMap { (d: String) -> Int? in
            dates.firstIndex(of: d)
        }
        let isEmpty: Bool = rows.isEmpty || dates.isEmpty
        var spoken: String = "Nights against your usual."
        if isEmpty {
            spoken += " Nothing to compare yet."
        } else {
            let total: Int = rows.reduce(0) { (a: Int, x: DeviationLayoutRow) -> Int in a + x.unusual }
            spoken += " \(rows.count) measures over \(dates.count) nights, \(total) unusual readings."
            if let top = rows.first, top.unusual > 0 { spoken += " Most unusual: " + top.title + "." }
        }
        return DeviationLayout(dates: dates, rows: rows, rowCount: rows.count, columnCount: dates.count,
                               dateLabels: labels, worstColumns: worst, isEmpty: isEmpty, spoken: spoken)
    }
}

public extension APIClient {
    /// `days`: 14, 30 or 60.
    func deviations(days: Int) async throws -> DeviationReport {
        try decode(DeviationReport.self, try await request("GET", "/datacenter/deviations?days=\(days)"))
    }
}
