import Foundation

/// What is reading tonight, as the box says it (`night_source` in GET /status, dashboard/api
/// app/night_source.py). The box owns the words: `line` is shown as it comes. This file only
/// decodes (its own read of /status, so the shared status model is untouched) and talks to the
/// armband-backup switch (GET/PUT /armband/backup).
public struct NightSourceStatus: Decodable, Equatable {
    public let source: String?
    public let since: String?
    public let works: [String]
    public let missing: [String]
    public let line: String

    public init(source: String?, since: String?, works: [String], missing: [String], line: String) {
        self.source = source; self.since = since; self.works = works
        self.missing = missing; self.line = line
    }

    private enum Keys: String, CodingKey { case source, since, works, missing, line }

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: Keys.self)
        source = try? c.decodeIfPresent(String.self, forKey: .source)
        since = try? c.decodeIfPresent(String.self, forKey: .since)
        works = (try? c.decodeIfPresent([String].self, forKey: .works)) ?? []
        missing = (try? c.decodeIfPresent([String].self, forKey: .missing)) ?? []
        line = (try? c.decodeIfPresent(String.self, forKey: .line)) ?? ""
    }

    /// True when the box has a line to show (an older box has no `night_source`).
    public var hasLine: Bool { !line.isEmpty }

    /// The `night_source` object out of a /status body; nil when the box does not send one.
    public static func parse(statusBody data: Data) -> NightSourceStatus? {
        struct Envelope: Decodable {
            let night_source: NightSourceStatus?
            private enum K: String, CodingKey { case night_source }
            init(from d: Decoder) throws {
                night_source = try? d.container(keyedBy: K.self)
                    .decodeIfPresent(NightSourceStatus.self, forKey: .night_source)
            }
        }
        guard let env = try? JSONDecoder().decode(Envelope.self, from: data),
              let n = env.night_source, n.hasLine else { return nil }
        return n
    }
}

/// The armband-backup setting: "off" (default) or "auto" (the armband stands in when the Watch
/// has been silent for a couple of minutes).
public struct ArmbandBackup: Decodable, Equatable {
    public let mode: String
    public let state: String

    public var isOn: Bool { mode == "auto" }

    private enum Keys: String, CodingKey { case mode, state }

    public init(mode: String, state: String) { self.mode = mode; self.state = state }

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: Keys.self)
        mode = (try? c.decodeIfPresent(String.self, forKey: .mode)) ?? "off"
        state = (try? c.decodeIfPresent(String.self, forKey: .state)) ?? "off"
    }

    /// A reply from GET/PUT /armband/backup. The box answers `{mode, state, ...}` (possibly with
    /// the state nested under "state"); anything unreadable is nil.
    public static func parse(_ data: Data) -> ArmbandBackup? {
        guard let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              let mode = obj["mode"] as? String else { return nil }
        var state = "off"
        if let s = obj["state"] as? String { state = s }
        else if let s = (obj["state"] as? [String: Any])?["state"] as? String { state = s }
        return ArmbandBackup(mode: mode, state: state)
    }

    /// The small print under the switch.
    public var footer: String {
        switch (mode, state) {
        case ("auto", "backup"): return "The armband is reading your heart rate now, because the Watch isn't sending."
        case ("auto", _): return "Waiting. The armband takes over only when the Watch has been silent for a couple of minutes, and hands back when the Watch returns."
        default: return "Off. The armband is not used, even when it is on."
        }
    }
}

public enum NightSourceAPI {
    public static func fetch() async -> NightSourceStatus? {
        guard let data = try? await APIClient.shared.request("GET", "/status") else { return nil }
        return NightSourceStatus.parse(statusBody: data)
    }

    public static func armband() async -> ArmbandBackup? {
        guard let data = try? await APIClient.shared.request("GET", "/armband/backup") else { return nil }
        return ArmbandBackup.parse(data)
    }

    public static func setArmband(on: Bool) async -> ArmbandBackup? {
        guard let data = try? await APIClient.shared.request(
            "PUT", "/armband/backup", json: ["mode": on ? "auto" : "off"]) else { return nil }
        return ArmbandBackup.parse(data)
    }
}
