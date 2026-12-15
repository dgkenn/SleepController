import Foundation
import MetricKit

/// Crashes on the iPhone, reported on the next launch (MetricKit), so a crash on the phone comes
/// with its cause instead of "it keeps crashing". Each crash is kept on the phone (Settings >
/// About > Recent crashes, with a Share button) and sent to the box (`POST /app/crash`), whose
/// health report carries a non-personal summary (build, exception, signal, the crashing frames).
/// docs/ios/CRASHES.md.
final class CrashReporter: NSObject, MXMetricManagerSubscriber, @unchecked Sendable {
    static let shared = CrashReporter()

    struct Crash: Codable, Identifiable {
        var id: String { "\(time.timeIntervalSince1970)-\(build)" }
        var time: Date
        var build: String
        var os: String
        var exception: String       // e.g. "EXC_BREAKPOINT (SIGTRAP)" or an ObjC exception
        var reason: String?         // ObjC exception message / termination reason
        var frames: [String]        // crashing thread, "binary +offset"
        var sent: Bool = false
        var summary: String {
            ([("Crash \(ISO8601DateFormatter().string(from: time)) build \(build) iOS \(os)"),
              exception] + (reason.map { [$0] } ?? []) + frames.prefix(20).map { "  " + $0 })
                .joined(separator: "\n")
        }
    }

    private let lock = NSLock()
    private var file: URL? {
        FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask).first?
            .appendingPathComponent("crashes.json")
    }

    func start() {
        MXMetricManager.shared.add(self)
        // reports delivered while the app was not running; read off the main thread
        Task.detached(priority: .utility) {
            self.ingest(MXMetricManager.shared.pastDiagnosticPayloads)
            await self.upload()
        }
    }

    func didReceive(_ payloads: [MXDiagnosticPayload]) {
        ingest(payloads)
        Task { await self.upload() }
    }

    func recent() -> [Crash] {
        lock.lock(); defer { lock.unlock() }
        return load()
    }

    // MARK: parsing

    private func ingest(_ payloads: [MXDiagnosticPayload]) {
        var new: [Crash] = []
        for p in payloads {
            for c in p.crashDiagnostics ?? [] {
                new.append(parse(c, at: p.timeStampEnd))
            }
        }
        guard !new.isEmpty else { return }
        lock.lock(); defer { lock.unlock() }
        var all = load()
        for c in new where !all.contains(where: { $0.id == c.id }) { all.append(c) }
        all.sort { $0.time > $1.time }
        save(Array(all.prefix(10)))
    }

    private func parse(_ c: MXCrashDiagnostic, at time: Date) -> Crash {
        let meta = c.metaData
        var exc = [c.exceptionType.map { "exception \($0)" }, c.exceptionCode.map { "code \($0)" },
                   c.signal.map { "signal \($0)" }].compactMap { $0 }.joined(separator: ", ")
        var reason = c.terminationReason
        if #available(iOS 17.0, *), let r = c.exceptionReason {
            exc = "\(r.exceptionName) (\(r.className))" + (exc.isEmpty ? "" : ", " + exc)
            reason = r.composedMessage
        }
        return Crash(time: time, build: meta.applicationBuildVersion, os: meta.osVersion,
                     exception: exc.isEmpty ? "unknown" : exc,
                     reason: reason.map { String($0.prefix(400)) },
                     frames: Self.frames(c.callStackTree.jsonRepresentation()))
    }

    /// The crashing thread's frames from MetricKit's call-stack tree (nested subFrames).
    static func frames(_ json: Data) -> [String] {
        guard let root = try? JSONSerialization.jsonObject(with: json) as? [String: Any],
              let stacks = root["callStacks"] as? [[String: Any]] else { return [] }
        let stack = stacks.first(where: { ($0["threadAttributed"] as? Bool) == true }) ?? stacks.first
        var out: [String] = []
        var level = (stack?["callStackRootFrames"] as? [[String: Any]])?.first
        while let f = level, out.count < 40 {
            let name = f["binaryName"] as? String ?? "?"
            let off = (f["offsetIntoBinaryTextSegment"] as? NSNumber)?.intValue ?? 0
            out.append("\(name) +\(off)")
            level = (f["subFrames"] as? [[String: Any]])?.first
        }
        return out
    }

    // MARK: storage + upload

    private func load() -> [Crash] {
        guard let f = file, let d = try? Data(contentsOf: f) else { return [] }
        return (try? JSONDecoder().decode([Crash].self, from: d)) ?? []
    }

    private func save(_ list: [Crash]) {
        guard let f = file else { return }
        try? FileManager.default.createDirectory(at: f.deletingLastPathComponent(),
                                                 withIntermediateDirectories: true)
        if let d = try? JSONEncoder().encode(list) { try? d.write(to: f, options: .atomic) }
    }

    func upload() async {
        let pending = recent().filter { !$0.sent }
        for c in pending {
            let body: [String: Any] = [
                "platform": "iphone", "build": c.build, "os": c.os,
                "time": c.time.timeIntervalSince1970, "exception": c.exception,
                "reason": c.reason ?? "", "frames": c.frames,
            ]
            guard (try? await APIClient.shared.request("POST", "/app/crash", json: body)) != nil
            else { return }
            lock.lock()
            var all = load()
            if let i = all.firstIndex(where: { $0.id == c.id }) { all[i].sent = true }
            save(all)
            lock.unlock()
        }
    }
}
