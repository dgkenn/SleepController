import Foundation

// The Bed tab's "one thing now" and its insight feed, from the box:
//   GET  /insights/now                -> {phase, headline, detail, primary_action?}
//   GET  /insights/feed?limit=3       -> {generated, items: [...], more}
//   POST /insights/feed/{id}/dismiss  {snooze_days?}
// Read through JSONValue (DataCenterModels.swift): every field on its own, whatever its spelling,
// so a field of an unexpected type is dropped instead of failing the reply, and an entry that
// makes no sense is skipped. A box without these endpoints answers 404: the app hides the feed
// and falls back to the day's own card (APIError.endpointMissing). Foundation only.

/// A short text field: trimmed, nil when empty or not text.
private func insightText(_ v: JSONValue?) -> String? {
    guard let s = v?.string else { return nil }
    let t = s.trimmingCharacters(in: .whitespacesAndNewlines)
    return t.isEmpty ? nil : t
}

/// What an insight's button does: `type` is open | start_experiment | log (none = no button).
public struct InsightAction: Equatable, Sendable {
    public var type: String
    public var label: String
    public var target: String?

    public init(type: String, label: String, target: String? = nil) {
        self.type = type
        self.label = label
        self.target = target
    }

    /// nil when there is nothing to press: no action, type "none", or no label.
    public init?(json: JSONValue?) {
        guard let j = json, j.object != nil else { return nil }
        let t: String = (insightText(j["type"]) ?? "").lowercased()
        guard let l = insightText(j["label"]) else { return nil }
        if t.isEmpty || t == "none" { return nil }
        type = t
        label = l
        target = insightText(j["target"])
    }
}

/// GET /insights/now: the one thing that matters right now.
public struct InsightNow: Equatable, Sendable {
    public var phase: String?
    public var headline: String
    public var detail: String?
    public var primaryAction: InsightAction?

    public init(phase: String? = nil, headline: String, detail: String? = nil,
                primaryAction: InsightAction? = nil) {
        self.phase = phase
        self.headline = headline
        self.detail = detail
        self.primaryAction = primaryAction
    }

    /// nil without a headline (nothing to show).
    public init?(json: JSONValue?) {
        guard let j = json, j.object != nil else { return nil }
        guard let h = insightText(j["headline"]) else { return nil }
        headline = h
        phase = insightText(j["phase"])
        detail = insightText(j["detail"])
        primaryAction = InsightAction(json: j["primary_action"])
    }

    public static func decode(_ data: Data) -> InsightNow? {
        guard let v = try? JSON.decoder.decode(JSONValue.self, from: data) else { return nil }
        return InsightNow(json: v)
    }
}

/// What a finding rests on: how many nights, and one sentence.
public struct InsightEvidence: Equatable, Sendable {
    public var n: Int?
    public var sentence: String?

    public init(n: Int? = nil, sentence: String? = nil) {
        self.n = n
        self.sentence = sentence
    }

    public init?(json: JSONValue?) {
        guard let j = json, j.object != nil else { return nil }
        if let d = j["n"]?.number, d.isFinite, abs(d) < 1e9 { n = Int(d.rounded()) } else { n = nil }
        sentence = insightText(j["sentence"])
        if n == nil && sentence == nil { return nil }
    }
}

/// One entry of GET /insights/feed. `kind` is action | finding | alert | info.
public struct InsightItem: Equatable, Sendable, Identifiable {
    public var id: String
    public var kind: String
    public var title: String
    public var body: String?
    public var why: String?
    public var priority: Double?
    /// As the box says it: a word ("high") or a share ("80%").
    public var confidence: String?
    public var source: String?
    public var metricKey: String?
    public var action: InsightAction?
    public var evidence: InsightEvidence?

    public init(id: String, kind: String = "info", title: String, body: String? = nil,
                why: String? = nil, priority: Double? = nil, confidence: String? = nil,
                source: String? = nil, metricKey: String? = nil, action: InsightAction? = nil,
                evidence: InsightEvidence? = nil) {
        self.id = id
        self.kind = kind
        self.title = title
        self.body = body
        self.why = why
        self.priority = priority
        self.confidence = confidence
        self.source = source
        self.metricKey = metricKey
        self.action = action
        self.evidence = evidence
    }

    /// nil without an id (it could not be dismissed) or without anything to say.
    public init?(json: JSONValue?) {
        guard let j = json, j.object != nil else { return nil }
        guard let ident = InsightItem.idText(j["id"]) else { return nil }
        let t: String? = insightText(j["title"])
        let b: String? = insightText(j["body"])
        guard let head = t ?? b else { return nil }
        id = ident
        title = head
        body = t == nil ? nil : b
        kind = (insightText(j["kind"]) ?? "info").lowercased()
        why = insightText(j["why"])
        priority = j["priority"]?.number
        confidence = InsightItem.confidenceText(j["confidence"])
        source = insightText(j["source"])
        metricKey = insightText(j["metric_key"])
        action = InsightAction(json: j["action"])
        evidence = InsightEvidence(json: j["evidence"])
    }

    /// The id as text: "sleep-debt", 12 -> "12".
    static func idText(_ v: JSONValue?) -> String? {
        guard let v else { return nil }
        switch v {
        case .string(let s):
            let t = s.trimmingCharacters(in: .whitespacesAndNewlines)
            return t.isEmpty ? nil : t
        case .number(let d):
            guard d.isFinite, abs(d) < 1e15 else { return nil }
            if d == d.rounded() { return String(Int(d)) }
            return String(d)
        default:
            return nil
        }
    }

    /// 0.8 -> "80%", 80 -> "80%", "high" -> "high".
    static func confidenceText(_ v: JSONValue?) -> String? {
        guard let v else { return nil }
        switch v {
        case .string:
            return insightText(v)
        case .number(let d):
            guard d.isFinite, d >= 0 else { return nil }
            let pct: Double = d <= 1 ? d * 100 : d
            return "\(Int(pct.rounded()))%"
        default:
            return nil
        }
    }

    /// Everything behind the row's "Why?": the reason, the evidence, how sure, where from.
    public var whyLines: [String] {
        var out: [String] = []
        if let w = why { out.append(w) }
        if let s = evidence?.sentence { out.append(s) }
        var facts: [String] = []
        if let n = evidence?.n, n > 0 { facts.append(n == 1 ? "1 night" : "\(n) nights") }
        if let c = confidence { facts.append("confidence \(c)") }
        if let s = source { facts.append("from \(s.replacingOccurrences(of: "_", with: " "))") }
        if !facts.isEmpty { out.append(facts.joined(separator: " · ")) }
        return out
    }
}

/// GET /insights/feed.
public struct InsightFeed: Equatable, Sendable {
    public var generated: String?
    public var items: [InsightItem]
    /// The box has more than it sent.
    public var more: Bool

    public init(generated: String? = nil, items: [InsightItem] = [], more: Bool = false) {
        self.generated = generated
        self.items = items
        self.more = more
    }

    /// nil when the reply is neither the envelope nor a plain list.
    public init?(json: JSONValue?) {
        guard let j = json else { return nil }
        let list: [JSONValue]
        if let a = j.array {
            list = a
            generated = nil
            more = false
        } else if j.object != nil {
            list = j["items"]?.array ?? []
            generated = insightText(j["generated"])
            switch j["more"] {
            case .some(.bool(let b)): more = b
            case .some(.number(let d)): more = d > 0
            default: more = false
            }
        } else {
            return nil
        }
        var out: [InsightItem] = []
        var seen = Set<String>()
        for v in list {
            guard let item = InsightItem(json: v), !seen.contains(item.id) else { continue }
            seen.insert(item.id)
            out.append(item)
        }
        items = out
    }

    public static func decode(_ data: Data) -> InsightFeed? {
        guard let v = try? JSON.decoder.decode(JSONValue.self, from: data) else { return nil }
        return InsightFeed(json: v)
    }

    /// An id as one path segment.
    static func pathID(_ id: String) -> String {
        var ok = CharacterSet.alphanumerics
        ok.insert(charactersIn: "-._~")
        return id.addingPercentEncoding(withAllowedCharacters: ok) ?? id
    }
}

public extension APIError {
    /// The box has no such endpoint (not updated yet): hide the feature, it is not an error.
    var endpointMissing: Bool {
        if case .http(let code, _) = self { return code == 404 || code == 405 || code == 501 }
        return false
    }
}

public extension APIClient {
    /// GET /insights/now, with the reply's bytes (kept for the next launch). `now` is nil when
    /// the box answered but has nothing to say.
    func insightNow() async throws -> (now: InsightNow?, raw: Data) {
        let data = try await request("GET", "/insights/now")
        return (InsightNow.decode(data), data)
    }

    /// GET /insights/feed, with the reply's bytes (kept for the next launch).
    func insightFeed(limit: Int = 3) async throws -> (feed: InsightFeed, raw: Data) {
        let data = try await request("GET", "/insights/feed?limit=\(max(1, min(20, limit)))")
        guard let f = InsightFeed.decode(data) else { throw APIError.decoding("insight feed") }
        return (f, data)
    }

    /// POST /insights/feed/{id}/dismiss: gone for good, or back after `snoozeDays`.
    func dismissInsight(id: String, snoozeDays: Int?) async throws {
        var body: [String: Any] = [:]
        if let d = snoozeDays { body["snooze_days"] = max(1, min(365, d)) }
        try await request("POST", "/insights/feed/\(InsightFeed.pathID(id))/dismiss", json: body)
    }
}
