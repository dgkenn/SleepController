import Foundation

/// The Data tab's last good replies, kept on disk so the tab shows something the moment it
/// opens (2026-12-23: the box could take 40 s over its analysis and every launch started blank).
///
/// What is kept is the box's reply AS IT CAME (the bytes), so it decodes with the same decoders
/// as a live reply and a model that gains a field never needs a second code path. A file that
/// does not decode, has another version, or holds something too old is ignored: the tab then
/// loads as before. Pure logic and file work only (Foundation), so it is unit tested on Linux.
public enum DataCacheKey: String, CaseIterable, Sendable {
    case summary, lastNight, trends, biomarkers, drivers, scorecard

    public var path: String {
        switch self {
        case .summary: return "/datacenter/summary"
        case .lastNight: return "/datacenter/last-night"
        case .trends: return "/datacenter/trends"
        case .biomarkers: return "/biomarkers"
        case .drivers: return "/datacenter/drivers"
        case .scorecard: return "/scorecard"
        }
    }
}

public struct SavedReply: Codable, Equatable, Sendable {
    public var savedAt: Date
    public var body: Data
    /// the span of a trends reply (the app's default is 90); nil for the others
    public var days: Int?

    public init(savedAt: Date, body: Data, days: Int? = nil) {
        self.savedAt = savedAt; self.body = body; self.days = days
    }
}

public struct DataCacheFile: Codable, Equatable, Sendable {
    public var version: Int
    public var replies: [String: SavedReply]

    public init(version: Int = DataCache.version, replies: [String: SavedReply] = [:]) {
        self.version = version; self.replies = replies
    }
}

public enum DataCache {
    /// Bump when the way replies are kept changes: an older file is then ignored.
    public static let version = 1
    /// A reply bigger than this is not kept (the file is read at every launch).
    public static let maxBodyBytes = 3_000_000
    /// Older than this is not shown as "the last time": the tab loads as it did before.
    public static let maxAge: TimeInterval = 21 * 86_400

    // MARK: the file

    /// nil for anything but a file of this version that decodes.
    public static func decodeFile(_ data: Data?) -> DataCacheFile? {
        guard let data, !data.isEmpty else { return nil }
        let dec = JSONDecoder()
        dec.dateDecodingStrategy = .secondsSince1970
        guard let file = try? dec.decode(DataCacheFile.self, from: data),
              file.version == version else { return nil }
        return file
    }

    public static func encodeFile(_ file: DataCacheFile) -> Data? {
        let enc = JSONEncoder()
        enc.dateEncodingStrategy = .secondsSince1970
        return try? enc.encode(file)
    }

    /// Keep `body` for `key`, unless it is empty, too big, or a placeholder the box sends while
    /// it still works on the real reply. Returns whether it was kept.
    @discardableResult
    public static func put(_ file: inout DataCacheFile, key: DataCacheKey, body: Data, at: Date,
                           days: Int? = nil) -> Bool {
        guard !body.isEmpty, body.count <= maxBodyBytes, !isPlaceholder(body) else { return false }
        file.replies[key.rawValue] = SavedReply(savedAt: at, body: body, days: days)
        return true
    }

    /// The saved reply for `key` when it is recent enough and not from the future (a clock that
    /// moved); for trends only when it is for `days`.
    public static func usable(_ file: DataCacheFile?, key: DataCacheKey, now: Date,
                              days: Int? = nil) -> SavedReply? {
        guard let r = file?.replies[key.rawValue] else { return nil }
        let age: TimeInterval = now.timeIntervalSince(r.savedAt)
        guard age >= -300, age <= maxAge else { return nil }
        if key == .trends, let want = days, r.days != want { return nil }
        return r
    }

    /// The box's "still working on it" reply (``"computing": true``): never kept, never allowed
    /// to replace something good.
    public static func isPlaceholder(_ body: Data) -> Bool {
        guard let obj = try? JSONSerialization.jsonObject(with: body) as? [String: Any] else {
            return false
        }
        return (obj["computing"] as? Bool) == true
    }

    // MARK: where it lives

    /// `Application Support/SleepCtl/data-cache.json` (or under `base`, for tests).
    public static func fileURL(base: URL? = nil) -> URL? {
        let dir: URL?
        if let base { dir = base } else {
            dir = FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask).first
        }
        return dir?.appendingPathComponent("SleepCtl", isDirectory: true)
            .appendingPathComponent("data-cache.json")
    }

    public static func load(from url: URL?) -> DataCacheFile? {
        guard let url, let data = try? Data(contentsOf: url) else { return nil }
        return decodeFile(data)
    }

    /// Written atomically; on a phone with data protection "until first unlock" (readable by the
    /// app's background refreshes after the first unlock, never in the clear before it) and out
    /// of backups. Returns whether it was written.
    @discardableResult
    public static func write(_ file: DataCacheFile, to url: URL?) -> Bool {
        guard let url, let data = encodeFile(file) else { return false }
        let dir = url.deletingLastPathComponent()
        do {
            try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
            #if canImport(Darwin)
            try data.write(to: url, options: [.atomic,
                                              .completeFileProtectionUntilFirstUserAuthentication])
            #else
            try data.write(to: url, options: [.atomic])
            #endif
            var u = url
            var v = URLResourceValues()
            v.isExcludedFromBackup = true
            try? u.setResourceValues(v)
            return true
        } catch {
            return false
        }
    }

    // MARK: words

    /// "just now", "12 min ago", "3 h ago", "yesterday", "4 days ago".
    public static func ageWords(since: Date, now: Date) -> String {
        let s: Int = max(0, Int(now.timeIntervalSince(since)))
        if s < 90 { return "just now" }
        if s < 3600 { return "\(max(2, (s + 30) / 60)) min ago" }
        if s < 86_400 { return "\((s + 1800) / 3600) h ago" }
        let days: Int = s / 86_400
        return days == 1 ? "yesterday" : "\(days) days ago"
    }

    /// "Saved copy · Updated 3 h ago": under a section that shows what the box sent last time.
    public static func savedLine(since: Date, now: Date) -> String {
        "Saved copy · Updated " + ageWords(since: since, now: now)
    }

    /// What a failed refresh says while the saved copy stays on screen.
    public static func failureLine(reason: String, since: Date?, now: Date) -> String {
        guard let since else { return reason }
        return "Showing the copy from \(ageWords(since: since, now: now)). Couldn't refresh: \(reason)"
    }
}

public extension APIClient {
    /// A read that also hands back the bytes it decoded, so they can be kept on disk.
    func savedRead<T: Decodable>(_ type: T.Type, path: String) async throws
        -> (value: T, raw: Data) {
        let data = try await request("GET", path)
        return (try decode(type, data), data)
    }
}
