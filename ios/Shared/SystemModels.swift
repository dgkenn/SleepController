import Foundation

// The System screen (App/Views/SystemView.swift): GET /datacenter/system, the native
// replacement for the read-mostly parts of the web dashboard's Diagnostics, Admin and Learning
// pages (docs/DATA_CENTER.md section 8). Health is typed; the rest is read loosely, field by
// field, so a part the box could not build (null) or shaped differently just shows less.
// SystemMath turns each part into rows of words. Pure, covered by Tests/SystemModelsTests.swift.

/// One health check.
public struct SystemCheck: Decodable, Equatable, Sendable, Identifiable {
    public var key: String?
    public var title: String?
    /// fail | warn | ok | info
    public var status: String?
    public var detail: String?
    public var remedy: String?

    public var id: String { key ?? title ?? "check" }
    public var name: String { title ?? key.map { DCKey.human($0) } ?? "Check" }

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: DCAnyKey.self)
        key = c.dcText("id")
        title = c.dcText("title")
        status = c.dcText("status")?.lowercased()
        detail = c.dcText("detail")
        remedy = c.dcText("remedy")
    }

    public var needsAttention: Bool { status == "fail" || status == "warn" }
}

public struct SystemHealth: Decodable, Equatable, Sendable {
    /// HEALTHY | DEGRADED | DOWN
    public var verdict: String?
    public var headline: String?
    public var primaryRemedy: String?
    public var checks: [SystemCheck]
    public var versionSha: String?
    public var versionBranch: String?
    public var generatedAt: String?

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: DCAnyKey.self)
        verdict = c.dcText("verdict")?.uppercased()
        headline = c.dcText("headline")
        primaryRemedy = c.dcText("primary_remedy")
        checks = c.dcList(SystemCheck.self, "checks") ?? []
        let v: JSONValue? = c.dcValue("version")
        versionSha = v?["sha"]?.string
        versionBranch = v?["branch"]?.string
        generatedAt = c.dcText("generated_at")
    }
}

/// GET /datacenter/system
public struct SystemReport: Decodable, Equatable, Sendable {
    public var generated: String?
    public var health: SystemHealth?
    public var daemon: JSONValue?
    public var device: JSONValue?
    public var wearable: JSONValue?
    public var learning: JSONValue?
    public var alerts: [JSONValue]
    public var nights: JSONValue?

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: DCAnyKey.self)
        generated = c.dcText("generated")
        health = c.dc(SystemHealth.self, "health")
        daemon = c.dcValue("daemon")
        device = c.dcValue("device")
        wearable = c.dcValue("wearable")
        learning = c.dcValue("learning")
        alerts = c.dcValue("alerts")?.array ?? []
        nights = c.dcValue("nights")
    }
}

/// One line of the System screen: what, how it stands, and a sentence under it.
public struct SystemRow: Equatable, Sendable, Identifiable {
    public var label: String
    public var value: String
    /// .attention is the only tone that earns a colour here; .unknown is "not known yet".
    public var tone: DCTone
    public var detail: String?
    public var id: String { label }

    public init(label: String, value: String, tone: DCTone = .usual, detail: String? = nil) {
        self.label = label
        self.value = value
        self.tone = tone
        self.detail = detail
    }

    /// The row for VoiceOver.
    public var spoken: String {
        var s: String = value
        if tone == .attention { s += ", needs attention" }
        if let d = detail, !d.isEmpty { s += ". " + d }
        return s
    }
}

/// The System screen, in words: worked out once when the reply arrives, off the main actor.
public struct SystemScreen: Equatable, Sendable {
    public var verdict: String?
    public var headline: String?
    public var remedy: String?
    public var countsLine: String
    public var attention: [SystemCheck]
    public var checks: [SystemCheck]
    public var device: [SystemRow]
    public var control: [SystemRow]
    public var learning: [SystemRow]
    public var alerts: [SystemRow]
    /// "98f01aa on main"
    public var version: String?
    public var nightsLine: String?
}

public extension JSONValue {
    /// A yes/no, also from 0/1 or "true"/"false"; nil when missing or null.
    var flag: Bool? {
        switch self {
        case .bool(let b): return b
        case .number(let d): return d != 0
        case .string(let s):
            let t: String = s.lowercased()
            if ["true", "yes", "1"].contains(t) { return true }
            if ["false", "no", "0"].contains(t) { return false }
            return nil
        default: return nil
        }
    }

    /// Text that is really there (not null, not empty).
    var text: String? {
        guard case .string(let s) = self, !s.isEmpty else { return nil }
        return s
    }
}

public enum SystemMath {
    /// The whole reply as the screen's rows.
    public static func screen(_ r: SystemReport, now: Date = Date()) -> SystemScreen {
        let checks: [SystemCheck] = r.health?.checks ?? []
        var version: String?
        if let sha = r.health?.versionSha, !sha.isEmpty {
            version = sha
            if let b = r.health?.versionBranch, !b.isEmpty { version = sha + " on " + b }
        }
        var nights: String?
        if let n = r.nights?["last_30_days"]?.number {
            let k: Int = Int(n.rounded())
            nights = "\(k) night\(k == 1 ? "" : "s") in the last 30 days"
        }
        return SystemScreen(verdict: r.health?.verdict, headline: r.health?.headline,
                            remedy: r.health?.primaryRemedy, countsLine: countsLine(checks),
                            attention: needingAttention(checks), checks: checks,
                            device: deviceRows(r.device),
                            control: controlRows(daemon: r.daemon, wearable: r.wearable, now: now),
                            learning: learningRows(r.learning), alerts: alertRows(r.alerts),
                            version: version, nightsLine: nights)
    }

    // MARK: health

    public static func verdictTitle(_ verdict: String?) -> String {
        switch (verdict ?? "").uppercased() {
        case "HEALTHY": return "Healthy"
        case "DEGRADED": return "Needs attention"
        case "DOWN": return "Down"
        default: return "Not known"
        }
    }

    public static func verdictTone(_ verdict: String?) -> DCTone {
        switch (verdict ?? "").uppercased() {
        case "HEALTHY": return .better
        case "DEGRADED", "DOWN": return .attention
        default: return .unknown
        }
    }

    /// SF Symbol: a shape as well as a colour, so it reads without colour.
    public static func verdictSymbol(_ verdict: String?) -> String {
        switch (verdict ?? "").uppercased() {
        case "HEALTHY": return "checkmark.seal.fill"
        case "DEGRADED": return "exclamationmark.triangle.fill"
        case "DOWN": return "xmark.octagon.fill"
        default: return "questionmark.circle"
        }
    }

    public static func checkSymbol(_ status: String?) -> String {
        switch (status ?? "").lowercased() {
        case "fail": return "xmark.octagon.fill"
        case "warn": return "exclamationmark.triangle.fill"
        case "ok": return "checkmark.circle.fill"
        default: return "info.circle"
        }
    }

    public static func checkWord(_ status: String?) -> String {
        switch (status ?? "").lowercased() {
        case "fail": return "Failing"
        case "warn": return "Warning"
        case "ok": return "OK"
        default: return "Info"
        }
    }

    public static func checkTone(_ status: String?) -> DCTone {
        switch (status ?? "").lowercased() {
        case "fail", "warn": return .attention
        case "ok": return .better
        default: return .unknown
        }
    }

    /// The checks worth a look, failing ones first.
    public static func needingAttention(_ checks: [SystemCheck]) -> [SystemCheck] {
        let fails: [SystemCheck] = checks.filter { (c: SystemCheck) -> Bool in c.status == "fail" }
        let warns: [SystemCheck] = checks.filter { (c: SystemCheck) -> Bool in c.status == "warn" }
        return fails + warns
    }

    /// "2 need attention, 41 fine" / "All 43 checks fine".
    public static func countsLine(_ checks: [SystemCheck]) -> String {
        if checks.isEmpty { return "No checks reported" }
        let bad: Int = needingAttention(checks).count
        let rest: Int = checks.count - bad
        if bad == 0 { return "All \(checks.count) checks fine" }
        return "\(bad) need\(bad == 1 ? "s" : "") attention, \(rest) fine"
    }

    // MARK: the bed (Pod)

    public static func deviceRows(_ v: JSONValue?) -> [SystemRow] {
        guard let d = v, d.object != nil else { return [] }
        var rows: [SystemRow] = []
        if d["simulated"]?.flag == true {
            rows.append(SystemRow(label: "Pod", value: "Simulated", tone: .attention,
                                  detail: "No real bed is connected: the controller is running its built-in simulator."))
        } else if d["reported"]?.flag == false {
            rows.append(SystemRow(label: "Pod", value: "Not reporting yet", tone: .unknown,
                                  detail: "The controller has not read the Pod's status since it started."))
        }
        if let on = d["online"]?.flag {
            rows.append(SystemRow(label: "Connection", value: on ? "Online" : "Offline",
                                  tone: on ? .usual : .attention,
                                  detail: on ? nil : "The Pod is not reachable. Check its power and Wi-Fi."))
        }
        if let w = d["has_water"]?.flag {
            rows.append(SystemRow(label: "Water", value: w ? "OK" : "Low", tone: w ? .usual : .attention,
                                  detail: w ? nil : "Refill the Pod's water tank."))
        }
        let priming: Bool = d["priming"]?.flag == true
        let needs: Bool = d["needs_priming"]?.flag == true
        if priming {
            rows.append(SystemRow(label: "Priming", value: "Priming now", tone: .usual,
                                  detail: "The bed cannot heat or cool until it finishes."))
        } else if needs {
            rows.append(SystemRow(label: "Priming", value: "Needed", tone: .attention,
                                  detail: "Prime the Pod from the Eight Sleep app."))
        } else if d["priming"]?.flag != nil || d["needs_priming"]?.flag != nil {
            rows.append(SystemRow(label: "Priming", value: "Not needed"))
        }
        if let s = d["sensor_connected"]?.flag {
            rows.append(SystemRow(label: "Cover sensors", value: s ? "Connected" : "Disconnected",
                                  tone: s ? .usual : .attention,
                                  detail: s ? nil : "The cover's cable to the hub may be loose."))
        }
        if let f = d["firmware_version"]?.string, !f.isEmpty {
            rows.append(SystemRow(label: "Firmware", value: f))
        }
        if let p = d["power_on"]?.flag {
            rows.append(SystemRow(label: "Power", value: p ? "On" : "Off"))
        }
        if d["away"]?.flag == true {
            rows.append(SystemRow(label: "Away mode", value: "On", detail: "The bed rests until you are back."))
        }
        if let t = d["bed_now_f"]?.number {
            rows.append(SystemRow(label: "Bed now", value: degrees(t)))
        }
        if let t = d["heading_f"]?.number {
            rows.append(SystemRow(label: "Heading to", value: degrees(t)))
        }
        if let t = d["room_f"]?.number {
            rows.append(SystemRow(label: "Room", value: degrees(t)))
        }
        if let h = d["hold"], h.object != nil, let ref = h["reference_f"]?.number {
            var parts: [String] = []
            if let m = h["measured_f"]?.number { parts.append("Surface now " + degrees(m)) }
            if h["correcting"]?.flag == true { parts.append("correcting a drift") }
            rows.append(SystemRow(label: "Holding your level", value: degrees(ref),
                                  detail: parts.isEmpty ? nil : parts.joined(separator: ", ")))
        } else if let h = d["hold"], h.object != nil, let st = h["status"]?.text,
                  st != "no owner setting" {
            rows.append(SystemRow(label: "Steady hold", value: sentence(st) ?? st, tone: .unknown))
        }
        if let e = d["error"], !e.isNull, e.hasContent {
            rows.append(SystemRow(label: "Pod error", value: "Reported", tone: .attention, detail: e.summary))
        }
        return rows
    }

    // MARK: the controller and the wearable

    public static func controlRows(daemon: JSONValue?, wearable: JSONValue?, now: Date = Date()) -> [SystemRow] {
        var rows: [SystemRow] = []
        if let d = daemon, d.object != nil {
            let alive: Bool = d["alive"]?.flag == true
            let stale: Bool = d["stale"]?.flag == true
            if !alive {
                rows.append(SystemRow(label: "Controller", value: "Stopped", tone: .attention,
                                      detail: "The bed's computer restarts it by itself within a few minutes."))
            } else if stale {
                rows.append(SystemRow(label: "Controller", value: "Not answering", tone: .attention,
                                      detail: "It is running but has not checked in recently."))
            } else {
                rows.append(SystemRow(label: "Controller", value: "Running"))
            }
            if let s = d["state"]?.text {
                rows.append(SystemRow(label: "Doing", value: stateWord(s)))
            }
            if let m = d["mode"]?.text {
                rows.append(SystemRow(label: "Mode", value: DCKey.human(m)))
            }
            if let a = ago(d["updated"]?.text, now: now) {
                rows.append(SystemRow(label: "Last check-in", value: a))
            }
            if d["live"]?.flag == false {
                rows.append(SystemRow(label: "Pod link", value: "Simulated", tone: .unknown,
                                      detail: "The controller is not connected to a real Pod."))
            }
        }
        if let w = wearable, w.object != nil {
            let verdict: String = (w["verdict"]?.text ?? "unknown").lowercased()
            let headline: String? = w["headline"]?.text
            rows.append(SystemRow(label: "Heart sensor", value: wearableWord(verdict),
                                  tone: wearableTone(verdict),
                                  detail: joined([headline, w["remedy"]?.text])))
            if let live = w["watch_live"]?.flag {
                rows.append(SystemRow(label: "Watch stream", value: live ? "Live" : "Not streaming",
                                      tone: live ? .usual : .unknown))
            }
            if let b = w["battery_pct"]?.number {
                rows.append(SystemRow(label: "Sensor battery", value: DCFormat.number(b.rounded(), unit: "%"),
                                      tone: b < 20 ? .attention : .usual))
            }
        }
        return rows
    }

    public static func stateWord(_ s: String) -> String {
        switch s.lowercased() {
        case "idle": return "Ready"
        case "induction": return "Falling asleep"
        case "maintenance": return "Asleep"
        case "wake_window": return "Wake window"
        case "wake_recovery": return "Back to sleep"
        case "calibration": return "Calibrating"
        default: return DCKey.human(s.lowercased())
        }
    }

    static func wearableWord(_ verdict: String) -> String {
        switch verdict {
        case "streaming_full": return "Streaming"
        case "streaming_partial": return "Streaming in part"
        case "streaming_unused": return "Streaming, not used"
        case "connected_silent": return "Connected, silent"
        case "refusing": return "Refusing to connect"
        case "absent", "not_connected": return "Not connected"
        case "watch_idle": return "Idle until tonight"
        default: return "Not known"
        }
    }

    static func wearableTone(_ verdict: String) -> DCTone {
        switch verdict {
        case "streaming_full", "streaming_partial", "watch_idle": return .usual
        case "streaming_unused", "connected_silent", "refusing": return .attention
        default: return .unknown
        }
    }

    // MARK: what it has learned

    public static func learningRows(_ v: JSONValue?) -> [SystemRow] {
        guard let l = v, l.object != nil else { return [] }
        var rows: [SystemRow] = []
        if let a = l["autopilot"], a.object != nil {
            let on: Bool = a["enabled"]?.flag == true
            var parts: [String] = []
            if let n = a["nights"]?.number {
                let k: Int = Int(n.rounded())
                parts.append("\(k) night\(k == 1 ? "" : "s") learned from")
            }
            if let t = offsetsLine(a["tonight"]) { parts.append("Tonight: " + t) }
            if let w = a["why"]?.text { parts.append(w) }
            rows.append(SystemRow(label: "Autopilot", value: on ? "On" : "Off",
                                  detail: parts.isEmpty ? nil : parts.joined(separator: ". ")))
        }
        if let b = l["comfort_band"], b.object != nil,
           let lo = b["cool_edge_f"]?.number, let hi = b["warm_edge_f"]?.number {
            var parts: [String] = []
            if let n = b["neutral_f"]?.number { parts.append("Neutral " + degrees(n)) }
            if b["user_chosen"]?.flag == true {
                parts.append("set by your own changes")
            } else if let s = b["source"]?.text {
                parts.append("from " + DCKey.human(s).lowercased())
            }
            if b["recorded"]?.flag == false { parts.append("not in force until the next night starts") }
            rows.append(SystemRow(label: "Comfort band", value: DCFormat.number(lo) + "–" + degrees(hi),
                                  detail: parts.isEmpty ? nil : parts.joined(separator: ", ")))
        } else if l.object?["comfort_band"] != nil {
            rows.append(SystemRow(label: "Comfort band", value: "Not learned yet", tone: .unknown,
                                  detail: "It appears after a comfort calibration or a few nights of your own changes."))
        }
        if let t = l["staging_trust"], t.object != nil {
            let ok: Bool = t["trusted"]?.flag == true
            rows.append(SystemRow(label: "Sleep staging", value: ok ? "Trusted" : "Not trusted yet",
                                  tone: ok ? .usual : .unknown, detail: sentence(t["reason"]?.text)))
        }
        if let p = l["personal_stager"], p.object != nil {
            let on: Bool = p["enabled"]?.flag == true
            var parts: [String] = []
            if let n = p["logged_nights"]?.number, let need = p["min_nights"]?.number {
                parts.append("\(Int(n.rounded())) of \(Int(need.rounded())) nights logged")
            }
            if let r = p["reason"]?.text { parts.append(r) }
            rows.append(SystemRow(label: "Personal stager", value: on ? "Live" : "Learning",
                                  tone: on ? .usual : .unknown,
                                  detail: parts.isEmpty ? nil : sentence(parts.joined(separator: ". "))))
        }
        if let m = l["model"], m.object != nil {
            var value: String = "Learning"
            if let c = m["confidence"]?.number { value = DCFormat.percent(c) + " confident" }
            var detail: String?
            if let n = m["clean_nights"]?.number, let need = m["min_nights"]?.number {
                detail = "\(Int(n.rounded())) clean nights (it needs \(Int(need.rounded())))"
            }
            rows.append(SystemRow(label: "Night model", value: value, detail: detail))
        }
        if let t = l["thermal_strategy"], t.object != nil {
            var parts: [String] = []
            if let e = t["tonight"]?["extra_f"]?.number, abs(e) >= 0.05 {
                let sign: String = e > 0 ? "+" : ""
                let size: String = DCFormat.number((e * 10).rounded() / 10, unit: "°F")
                parts.append("Tonight " + sign + size + " on top of the usual plan")
            }
            if t["wrist_validated"]?.flag == true {
                parts.append("wrist temperature validated on your nights")
            } else {
                parts.append("wrist temperature not validated yet (warm side only, half strength)")
            }
            if let pct = t["steady_hold"]?["pct_within_05"]?.number {
                let share: String = DCFormat.number(pct.rounded(), unit: "%")
                parts.append("your chosen level held within 0.5°F " + share + " of the time")
            }
            if t["surface_loop"]?["actuates"]?.flag == false {
                parts.append("bed-surface loop watching only")
            }
            var value: String = "Learning"
            if let n = t["nights_recorded"]?.number, n >= 1 {
                let k: Int = Int(n.rounded())
                value = "\(k) night\(k == 1 ? "" : "s")"
            }
            rows.append(SystemRow(label: "Thermal strategy", value: value,
                                  detail: sentence(parts.joined(separator: ", "))))
        }
        if let b = l["biomarkers"], b.object != nil, let total = b["total"]?.number {
            let have: Int = Int((b["with_value"]?.number ?? 0).rounded())
            var parts: [String] = []
            if let r = b["with_range"]?.number {
                parts.append("\(Int(r.rounded())) have your own range")
            }
            if let o = b["outside_range"]?.number, o >= 1 {
                parts.append("\(Int(o.rounded())) outside it")
            }
            if b["backfill_complete"]?.flag == false { parts.append("history still being worked through") }
            rows.append(SystemRow(label: "Biomarkers", value: "\(have) of \(Int(total.rounded())) measured",
                                  tone: have == 0 ? .unknown : .usual,
                                  detail: parts.isEmpty ? nil : sentence(parts.joined(separator: ", "))))
        }
        return rows
    }

    /// {"early": -0.5, "middle": 0, "late": 1} -> "early -0.5°F, middle 0°F, late +1°F".
    static func offsetsLine(_ v: JSONValue?) -> String? {
        guard let o = v?.object, !o.isEmpty else { return nil }
        var parts: [String] = []
        for k in ["early", "middle", "late"] {
            guard let x = o[k]?.number else { continue }
            let sign: String = x > 0 ? "+" : ""
            parts.append(k + " " + sign + DCFormat.number(x, unit: "°F"))
        }
        return parts.isEmpty ? nil : parts.joined(separator: ", ")
    }

    // MARK: alerts

    public static func alertRows(_ alerts: [JSONValue]) -> [SystemRow] {
        var rows: [SystemRow] = []
        for (i, a) in alerts.enumerated() {
            guard let msg = a["message"]?.text else { continue }
            let sev: String = (a["severity"]?.text ?? "info").lowercased()
            var type: String = "Alert"
            if let t = a["type"]?.text { type = DCKey.human(t) }
            // labels are ids: keep them unique when a type repeats
            let taken: Bool = rows.contains { (r: SystemRow) -> Bool in r.label == type }
            let label: String = taken ? type + " \(i + 1)" : type
            rows.append(SystemRow(label: label, value: sev == "info" ? "Note" : DCKey.human(sev),
                                  tone: sev == "info" ? .usual : .attention, detail: msg))
        }
        return rows
    }

    // MARK: words

    static func degrees(_ f: Double) -> String {
        DCFormat.number((f * 10).rounded() / 10, unit: "°F")
    }

    static func joined(_ parts: [String?]) -> String? {
        let have: [String] = parts.compactMap { (s: String?) -> String? in
            guard let s, !s.isEmpty else { return nil }
            return s
        }
        return have.isEmpty ? nil : have.joined(separator: " ")
    }

    /// A box sentence starting with a capital.
    static func sentence(_ s: String?) -> String? {
        guard let s, let first = s.first else { return nil }
        return String(first).uppercased() + String(s.dropFirst())
    }

    /// "just now", "40 s ago", "12 min ago", "3 h ago", "2 days ago".
    public static func ago(_ iso: String?, now: Date = Date()) -> String? {
        guard let d = Hypnogram.date(iso) else { return nil }
        let s: Double = now.timeIntervalSince(d)
        if s < 0 || s < 10 { return "just now" }
        if s < 90 { return "\(Int(s)) s ago" }
        if s < 90 * 60 { return "\(Int((s / 60).rounded())) min ago" }
        if s < 36 * 3600 { return "\(Int((s / 3600).rounded())) h ago" }
        return "\(Int((s / 86400).rounded())) days ago"
    }
}

// MARK: - endpoint

public extension APIClient {
    func systemReport() async throws -> SystemReport {
        try decode(SystemReport.self, try await request("GET", "/datacenter/system"))
    }

    /// More nights than the Data tab's three weeks, for the history list.
    func nightHistory(limit: Int = 90) async throws -> [NightBrief] {
        try decode([NightBrief].self, try await request("GET", "/nights?limit=\(limit)"))
    }
}
