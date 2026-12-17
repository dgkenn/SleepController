import Foundation

// GET /datacenter/summary (docs/DATA_TAB_V2.md section A): the Data tab's Summary section, the
// freshness line under each section and every empty state's reason. Same rules as
// DataCenterModels.swift: every field optional and decoded on its own, so a field of an
// unexpected type is dropped instead of failing the reply. Tones and states are kept as the
// box's text; the computed enums below have an `.unknown` case for words this app does not know.
// Foundation only.

/// A tone word from the box, whatever endpoint it came from.
public enum DataTone: String, Equatable, Sendable {
    /// the favourable side of your usual (verdict "good", notable "good")
    case good
    /// inside your usual range
    case usual
    /// the less favourable side (verdict "poor")
    case poor
    /// outside your usual, worth a look
    case attention
    /// neutral note
    case info
    case unknown

    public init(word: String?) {
        let w: String = (word ?? "").trimmingCharacters(in: .whitespaces).lowercased()
        self = DataTone(rawValue: w) ?? .unknown
    }
}

/// "ready" / "pending" / "failed" for a section, or a word this app does not know.
public enum DataState: String, Equatable, Sendable {
    case ready, pending, failed, running, unknown

    public init(word: String?) {
        let w: String = (word ?? "").trimmingCharacters(in: .whitespaces).lowercased()
        self = DataState(rawValue: w) ?? .unknown
    }
}

public struct SummaryVerdict: Decodable, Equatable, Sendable {
    public var text: String?
    /// good | usual | poor | unknown
    public var tone: String?

    public var toneKind: DataTone { DataTone(word: tone) }

    public init(text: String? = nil, tone: String? = nil) {
        self.text = text
        self.tone = tone
    }

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: DCAnyKey.self)
        text = c.dcText("text")
        tone = c.dcText("tone")
    }
}

public struct SummaryNotable: Decodable, Equatable, Sendable, Identifiable {
    /// biomarker | trend | night | driver
    public var kind: String?
    public var key: String?
    public var title: String?
    public var text: String?
    /// attention | good | info
    public var tone: String?
    /// biomarker | trend | night | drivers: which detail the app opens
    public var open: String?

    public var toneKind: DataTone { DataTone(word: tone) }
    public var id: String { (kind ?? "") + ":" + (key ?? title ?? text ?? "note") }

    public init(kind: String? = nil, key: String? = nil, title: String? = nil, text: String? = nil,
                tone: String? = nil, open: String? = nil) {
        self.kind = kind; self.key = key; self.title = title
        self.text = text; self.tone = tone; self.open = open
    }

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: DCAnyKey.self)
        kind = c.dcText("kind")
        key = c.dcText("key")
        title = c.dcText("title")
        text = c.dcText("text")
        tone = c.dcText("tone")
        open = c.dcText("open")
    }
}

public struct SummaryInRange: Decodable, Equatable, Sendable {
    public var count: Int?
    public var of: Int?

    public init(count: Int? = nil, of: Int? = nil) {
        self.count = count
        self.of = of
    }

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: DCAnyKey.self)
        count = c.dcInt("count")
        of = c.dcInt("of")
    }
}

public struct SummaryWaiting: Decodable, Equatable, Sendable, Identifiable {
    /// "12 biomarkers"
    public var what: String?
    /// biomarker keys or section names; may be empty
    public var keys: [String]?
    public var why: String?
    /// "In about 4 nights."; nil when unknown
    public var when: String?

    public var id: String { (what ?? "") + ":" + (keys ?? []).joined(separator: ",") + ":" + (why ?? "") }

    public init(what: String? = nil, keys: [String]? = nil, why: String? = nil, when: String? = nil) {
        self.what = what; self.keys = keys; self.why = why; self.when = when
    }

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: DCAnyKey.self)
        what = c.dcText("what")
        keys = c.dcLines("keys")
        why = c.dcText("why")
        when = c.dcText("when")
    }
}

/// One source's freshness: `last_received` (health), `last_sample` (bed) or `last_seen` (watch)
/// all land in `last`.
public struct SummarySource: Decodable, Equatable, Sendable {
    /// local naive "2026-12-17T07:40"
    public var last: String?
    public var ok: Bool?
    public var points24h: Int?
    /// biomarkers: ready | running | pending | failed; drivers: ready | pending
    public var state: String?
    /// an error type only
    public var error: String?
    public var withData: Int?
    public var of: Int?
    public var nights: Int?
    public var needed: Int?

    public var stateKind: DataState { DataState(word: state) }

    public init(last: String? = nil, ok: Bool? = nil, points24h: Int? = nil, state: String? = nil,
                error: String? = nil, withData: Int? = nil, of: Int? = nil,
                nights: Int? = nil, needed: Int? = nil) {
        self.last = last; self.ok = ok; self.points24h = points24h; self.state = state
        self.error = error; self.withData = withData; self.of = of
        self.nights = nights; self.needed = needed
    }

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: DCAnyKey.self)
        last = c.dcText("last_received") ?? c.dcText("last_sample") ?? c.dcText("last_seen")
            ?? c.dcText("last_run")
        ok = c.dcBool("ok")
        points24h = c.dcInt("points_24h")
        state = c.dcText("state")
        error = c.dcText("error")
        withData = c.dcInt("with_data")
        of = c.dcInt("of")
        nights = c.dcInt("nights")
        needed = c.dcInt("needed")
    }
}

public struct SummarySources: Decodable, Equatable, Sendable {
    public var health: SummarySource?
    public var bed: SummarySource?
    public var watch: SummarySource?
    public var biomarkers: SummarySource?
    public var drivers: SummarySource?

    public init(health: SummarySource? = nil, bed: SummarySource? = nil, watch: SummarySource? = nil,
                biomarkers: SummarySource? = nil, drivers: SummarySource? = nil) {
        self.health = health; self.bed = bed; self.watch = watch
        self.biomarkers = biomarkers; self.drivers = drivers
    }

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: DCAnyKey.self)
        health = c.dc(SummarySource.self, "health")
        bed = c.dc(SummarySource.self, "bed")
        watch = c.dc(SummarySource.self, "watch")
        biomarkers = c.dc(SummarySource.self, "biomarkers")
        drivers = c.dc(SummarySource.self, "drivers")
    }
}

/// One app section's state: why it is empty and when it will fill, and its freshness line parts.
public struct SectionStatus: Decodable, Equatable, Sendable {
    /// ready | pending | failed
    public var state: String?
    public var why: String?
    public var when: String?
    /// local naive "2026-12-17T07:40"
    public var updated: String?
    /// "Watch + bed"
    public var from: String?

    public var stateKind: DataState { DataState(word: state) }
    public var isPending: Bool { stateKind == .pending }
    public var isFailed: Bool { stateKind == .failed }
    public var isReady: Bool { stateKind == .ready }

    public init(state: String? = nil, why: String? = nil, when: String? = nil,
                updated: String? = nil, from: String? = nil) {
        self.state = state; self.why = why; self.when = when
        self.updated = updated; self.from = from
    }

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: DCAnyKey.self)
        state = c.dcText("state")
        why = c.dcText("why")
        when = c.dcText("when")
        updated = c.dcText("updated")
        from = c.dcText("from")
    }

    /// "Updated 07:42 · Watch + bed", for the line under the section; nil without a time.
    public func freshnessLine(now: Date = Date(), calendar: Calendar = .current) -> String? {
        DataFreshness.line(updated: updated, from: from, now: now, calendar: calendar)
    }
}

public struct DataSummary: Decodable, Equatable, Sendable {
    /// local naive "2026-12-17T07:42"
    public var generated: String?
    /// "2026-12-16"
    public var night: String?
    public var verdict: SummaryVerdict?
    public var notable: [SummaryNotable]?
    public var inRange: SummaryInRange?
    public var waiting: [SummaryWaiting]?
    public var sources: SummarySources?
    /// by section name: lastNight, rhythms, trends, biomarkers, drivers
    public var sections: [String: SectionStatus]?

    public init(generated: String? = nil, night: String? = nil, verdict: SummaryVerdict? = nil,
                notable: [SummaryNotable]? = nil, inRange: SummaryInRange? = nil,
                waiting: [SummaryWaiting]? = nil, sources: SummarySources? = nil,
                sections: [String: SectionStatus]? = nil) {
        self.generated = generated; self.night = night; self.verdict = verdict
        self.notable = notable; self.inRange = inRange; self.waiting = waiting
        self.sources = sources; self.sections = sections
    }

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: DCAnyKey.self)
        generated = c.dcText("generated")
        night = c.dcText("night")
        verdict = c.dc(SummaryVerdict.self, "verdict")
        notable = c.dcList(SummaryNotable.self, "notable")
        inRange = c.dc(SummaryInRange.self, "in_range")
        waiting = c.dcList(SummaryWaiting.self, "waiting")
        sources = c.dc(SummarySources.self, "sources")
        var secs: [String: SectionStatus]?
        if let k = c.dcKey("sections"),
           let lossy = try? c.decodeIfPresent([String: DCLossy<SectionStatus>].self, forKey: k) {
            var out: [String: SectionStatus] = [:]
            for (name, item) in lossy {
                if let v = item.value { out[name] = v }
            }
            secs = out
        }
        sections = secs
    }

    /// A section's status by name; any spelling ("lastNight", "last_night").
    public func status(for section: String) -> SectionStatus? {
        guard let all = sections else { return nil }
        if let s = all[section] { return s }
        let want: String = DCKey.norm(section)
        for (k, v) in all where DCKey.norm(k) == want { return v }
        return nil
    }

    /// "Everything else is in your usual range (20 of 23)."; nil when no biomarker has a range.
    public var inRangeLine: String? {
        guard let n = inRange?.count, let of = inRange?.of, of > 0, n >= 0 else { return nil }
        return "Everything else is in your usual range (\(n) of \(of))."
    }

    /// The reason a biomarker has no value yet, from the waiting groups that name its key.
    public func waitingGroup(forKey key: String) -> SummaryWaiting? {
        (waiting ?? []).first { (w: SummaryWaiting) -> Bool in
            (w.keys ?? []).contains(key)
        }
    }
}

public extension APIClient {
    func dataSummary() async throws -> DataSummary {
        try decode(DataSummary.self, try await request("GET", "/datacenter/summary"))
    }
}
