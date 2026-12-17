import SwiftUI

/// Data tab, Last night (GET /datacenter/last-night): the summary against your usual ranges,
/// the night on one time axis (NightTimelineView.swift), each awakening and what likely caused
/// it, heart / HRV / breathing / oxygen, the bed and the room, what the bed did, how much of
/// the night was covered, and notes. Below: the sleep window and the recent nights (the old
/// Sleep tab), each opening its own night.
struct DataLastNightSection: View {
    private var store: DataCenterStore { DataCenterStore.shared }

    var body: some View {
        let _ = PerfProbe.render("DataLastNightSection")
        let r: LastNightReport? = store.lastNight
        let load = store.state("lastNight")
        VStack(alignment: .leading, spacing: 16) {
            DCLoadNote(load: load, hasData: r != nil,
                       collecting: "Last night's full report isn't on the bed's computer yet. Your recent nights are below.")
            if let r, !r.isEmpty {
                NightReportContent(report: r, segments: store.lastNightSegments)
            } else if r != nil {
                DCCollectingCard(text: "No night recorded yet. Wear the Watch to bed or start the night from Home.")
            }
            SleepWindowCard()
            NightsListCard(nights: store.nights)
        }
        .task {
            await DataCenterStore.shared.loadLastNight()
            await DataCenterStore.shared.loadNights()
            await DataCenterStore.shared.loadRecords()
        }
    }
}

/// One night in full, the same for last night and for any past night (NightDetailView): the
/// summary, the aligned timeline, the awakenings, the body, the bed, coverage, notes.
struct NightReportContent: View {
    let report: LastNightReport
    /// the plain hypnogram, shown only when the night has no timeline
    let segments: [StageSegment]

    var body: some View {
        let _ = PerfProbe.render("NightReportContent")
        let r: LastNightReport = report
        let date: String = String((r.date ?? "").prefix(10))
        LastNightSummaryCard(report: r)
        NightTimelineSection(date: date, report: r, segments: segments)
        AwakeningsCard(awakenings: r.awakenings ?? [], base: DataCenterMath.moment(r.inBed?.start))
        NightBodyCard(report: r)
        NightBedCard(report: r)
        NightCoverageCard(coverage: r.coverage)
        if let c = r.comparisons, c.hasContent {
            Card {
                SectionLabel(text: "Against your usual")
                DCLooseRows(value: c)
            }
        }
        if let notes = r.notes, !notes.isEmpty {
            Card {
                SectionLabel(text: "Notes")
                ForEach(notes, id: \.self) { (n: String) in
                    Text(n).font(.footnote)
                }
            }
        }
    }
}

/// A night's number in the grammar: against your usual range for that measure, when the box
/// has one (Records, else Trends).
enum NightGrammar {
    @MainActor
    static func display(_ title: String, _ value: Double?, unit: String?, key: String?,
                        valueText: String? = nil) -> MetricDisplay {
        var usual: MetricUsual?
        if let k = key { usual = DataCenterStore.shared.usuals[DCKey.norm(k)] }
        return MetricGrammar.display(title: title, value: value, unit: unit, low: usual?.low,
                                     high: usual?.high, goodDirection: usual?.goodDirection,
                                     readings: usual?.n, valueText: valueText)
    }
}

/// Rows for a loosely typed object: plain fields as "label value", nested ones summarised.
struct DCLooseRows: View {
    let value: JSONValue

    private var rows: [LooseRow] {
        if let list = value.array {
            var out: [LooseRow] = []
            for i in list.indices where i < 12 {
                out.append(LooseRow(label: "\(i + 1)", value: list[i].summary))
            }
            return out
        }
        guard let o = value.object else { return [LooseRow(label: "", value: value.summary)] }
        var out: [LooseRow] = []
        for k in o.keys.sorted().prefix(12) {
            if let v = o[k] { out.append(LooseRow(label: DCKey.human(k), value: v.summary)) }
        }
        return out
    }

    var body: some View {
        let _ = PerfProbe.render("DCLooseRows")
        ForEach(rows) { (r: LooseRow) in
            HStack(alignment: .firstTextBaseline) {
                Text(r.label).font(.caption).foregroundStyle(.secondary)
                Spacer()
                Text(r.value).font(.caption).multilineTextAlignment(.trailing)
            }
        }
    }
}

struct LastNightSummaryCard: View {
    let report: LastNightReport

    var body: some View {
        let _ = PerfProbe.render("LastNightSummaryCard")
        let start: String? = DCFormat.clock(report.inBed?.start)
        let end: String? = DCFormat.clock(report.inBed?.end)
        let st: NightStageMinutes? = report.stages
        let eff: Double? = report.efficiency.map { (e: Double) -> Double in e <= 1 ? e * 100 : e }
        let asleep = NightGrammar.display("Asleep", report.asleepMin, unit: "min", key: "sleep_min")
        let efficiency = NightGrammar.display("Efficiency", eff, unit: "%", key: "efficiency",
                                              valueText: DCFormat.percent(report.efficiency))
        let deep = NightGrammar.display("Deep", st?.deep, unit: "min", key: "deep_min")
        let rem = NightGrammar.display("REM", st?.rem, unit: "min", key: "rem_min")
        Card {
            ViewThatFits(in: .horizontal) {
                HStack(alignment: .firstTextBaseline) {
                    Text(DCFormat.minutes(report.asleepMin) + " asleep").font(.title2.bold())
                    Spacer()
                    Text(DCFormat.day(report.date)).font(.footnote).foregroundStyle(.secondary)
                }
                VStack(alignment: .leading, spacing: 2) {
                    Text(DCFormat.minutes(report.asleepMin) + " asleep").font(.title2.bold())
                    Text(DCFormat.day(report.date)).font(.footnote).foregroundStyle(.secondary)
                }
            }
            if let s = start, let e = end {
                Text("In bed \(s) – \(e)").font(.footnote).foregroundStyle(.secondary)
            }
            MetricTileGrid {
                MetricTile(display: asleep)
                MetricTile(display: efficiency)
                MetricTile(display: deep)
                MetricTile(display: rem)
                MetricTile(title: "Light", value: st?.light, unit: "min", sub: "core sleep")
                MetricTile(title: "Awake", value: st?.awake, unit: "min", sub: "in bed, not asleep")
                MetricTile(title: "In bed", value: report.inBedMin, unit: "min", sub: "getting in to getting up")
                MetricTile(title: "Fell asleep", value: report.onsetLatencyMin, unit: "min", sub: "after lights out")
            }
        }
    }
}

/// The night's stages over time: one rectangle per stretch of one stage (drawn by LaneDraw).
struct HypnogramCard: View {
    let report: LastNightReport
    let segments: [StageSegment]

    var body: some View {
        let _ = PerfProbe.render("HypnogramCard")
        let st = report.stages
        Card {
            SectionLabel(text: "Stages")
            if segments.isEmpty {
                Text("No stage timeline for this night.").font(.footnote).foregroundStyle(.secondary)
            } else {
                HypnogramPlot(segments: segments)
                    .equatable()
                    .frame(height: 170)
                    .accessibilityElement(children: .ignore)
                    .accessibilityLabel("Sleep stages")
                    .accessibilityValue(NightTimelineMath.stageSummary(segments))
            }
            HStack(spacing: 10) {
                stageTotal(.deep, st?.deep)
                stageTotal(.rem, st?.rem)
                stageTotal(.light, st?.light)
                stageTotal(.awake, st?.awake)
            }
        }
    }

    private func stageTotal(_ s: Stage, _ minutes: Double?) -> some View {
        VStack(spacing: 2) {
            Circle().fill(HypnogramCard.color(s)).frame(width: 8, height: 8)
            Text(s.label).font(.caption2).foregroundStyle(.secondary)
            Text(DCFormat.minutes(minutes)).font(.caption.monospacedDigit())
        }
        .frame(maxWidth: .infinity)
    }

    static func color(_ s: Stage) -> Color {
        switch s {
        case .awake: return Theme.warm
        case .rem: return Theme.cool
        case .light: return Theme.mid.opacity(0.7)
        case .deep: return Color(red: 0.30, green: 0.30, blue: 0.85)
        }
    }
}

/// The hypnogram's drawing: four rows with hour lines, and the hours underneath.
struct HypnogramPlot: View, Equatable {
    let segments: [StageSegment]

    var body: some View {
        let from: Date = segments.map(\.start).min() ?? Date()
        let to: Date = segments.map(\.end).max() ?? from
        let bars: [LanePlotBar] = LanePlot.stageBars(segments, start: from, end: to)
        let ticks: [Double] = LanePlot.hourTicks(start: from, end: to)
        let rows: [Stage] = [.awake, .rem, .light, .deep]
        HStack(alignment: .top, spacing: 6) {
            VStack(alignment: .leading, spacing: 0) {
                ForEach(rows, id: \.self) { (s: Stage) in
                    Text(s.label).font(.caption2).foregroundStyle(.secondary)
                        .frame(maxHeight: .infinity)
                }
                Color.clear.frame(height: 16)
            }
            .fixedSize(horizontal: true, vertical: false)
            VStack(spacing: 2) {
                Canvas { (ctx: inout GraphicsContext, size: CGSize) in
                    LaneDraw.grid(ctx, ticks: ticks, size: size)
                    LaneDraw.stages(ctx, bars: bars, size: size)
                }
                LaneHourLabels(start: from, end: to)
            }
        }
    }
}

struct AwakeningsCard: View {
    let awakenings: [NightAwakening]
    let base: Date?

    var body: some View {
        let _ = PerfProbe.render("AwakeningsCard")
        if !awakenings.isEmpty {
            Card {
                SectionLabel(text: "Awake in the night (\(awakenings.count))")
                ForEach(awakenings.indices, id: \.self) { (i: Int) in
                    AwakeningRow(a: awakenings[i], base: base)
                    if i < awakenings.count - 1 { Divider().opacity(0.3) }
                }
            }
        }
    }
}

struct AwakeningRow: View {
    let a: NightAwakening
    let base: Date?

    var body: some View {
        let _ = PerfProbe.render("AwakeningRow")
        let when: String = DCFormat.clock(a.t, base: base) ?? "--"
        let cause: String = a.cause.map { (c: String) -> String in DCKey.human(c) } ?? ""
        VStack(alignment: .leading, spacing: 2) {
            ViewThatFits(in: .horizontal) {
                HStack(alignment: .firstTextBaseline) {
                    Text(when).font(.subheadline.monospacedDigit())
                    Text(DCFormat.minutes(a.min)).font(.caption).foregroundStyle(.secondary)
                    Spacer()
                    Text(cause).font(.caption.weight(.medium))
                }
                VStack(alignment: .leading, spacing: 1) {
                    Text(when + "  " + DCFormat.minutes(a.min)).font(.subheadline.monospacedDigit())
                    Text(cause).font(.caption.weight(.medium))
                }
            }
            if let e = a.evidence, !e.isEmpty {
                Text(e).font(.caption).foregroundStyle(.secondary)
                    .fixedSize(horizontal: false, vertical: true)
            }
        }
        .accessibilityElement(children: .combine)
    }
}

struct NightBodyCard: View {
    let report: LastNightReport

    var body: some View {
        let _ = PerfProbe.render("NightBodyCard")
        let hr = report.hr
        let hrv = report.hrv
        let resp = report.resp
        let o2 = report.spo2
        let nadir = NightGrammar.display("Lowest heart rate", hr?.nadir, unit: "bpm", key: "hr_nadir")
        let variability = NightGrammar.display("HRV", hrv?.rmssdNight, unit: "ms", key: "hrv")
        let breathing = NightGrammar.display("Breathing", resp?.rate, unit: "/min", key: "resp_rate")
        if hr != nil || hrv != nil || resp != nil || o2 != nil {
            Card {
                SectionLabel(text: "Heart, breathing, oxygen")
                MetricTileGrid {
                    MetricTile(display: nadir, sub: Self.nadirLine(hr))
                    MetricTile(title: "Heart rate dip", value: hr?.dipPct, unit: "%", sub: "night vs evening")
                    MetricTile(display: variability, sub: Self.deepLine(hrv))
                    MetricTile(display: breathing, sub: Self.respLine(resp))
                    if o2 != nil {
                        MetricTile(title: "Lowest SpO₂", value: o2?.min, unit: "%", sub: "Watch spot readings")
                        MetricTile(title: "Below 90%", value: o2?.below90Min, unit: "min", sub: "approximate")
                    }
                }
            }
        }
    }

    private static func nadirLine(_ hr: NightHeart?) -> String? {
        var parts: [String] = []
        if let t = DCFormat.clock(hr?.nadirTime) { parts.append("at " + t) }
        if let f = hr?.nadirFrac, f.isFinite {
            parts.append(String(format: "%.0f%% into the night", (f <= 1 ? f * 100 : f)))
        }
        return parts.isEmpty ? nil : parts.joined(separator: ", ")
    }

    private static func deepLine(_ h: NightHRV?) -> String? {
        guard let d = h?.rmssdDeep else { return nil }
        return "in deep: " + DCFormat.number(d, unit: "ms")
    }

    private static func respLine(_ r: NightBreathing?) -> String? {
        guard let v = r?.vsBaseline else { return nil }
        if let d = v.number {
            if abs(d) < 0.05 { return "same as usual" }
            return (d > 0 ? "+" : "") + DCFormat.number(d) + " vs usual"
        }
        return v.summary
    }
}

struct NightBedCard: View {
    let report: LastNightReport

    var body: some View {
        let _ = PerfProbe.render("NightBedCard")
        let t = report.temps
        let actions: [String] = report.bedActions ?? []
        let bed = NightGrammar.display("Bed", t?.bedMeanF, unit: "°F", key: "bed_temp_f")
        let room = NightGrammar.display("Room", t?.roomMeanF, unit: "°F", key: "room_temp_f")
        let band: Double? = t?.inBandFrac.map { (f: Double) -> Double in f <= 1 ? f * 100 : f }
        if t != nil || !actions.isEmpty {
            Card {
                SectionLabel(text: "Bed and room")
                MetricTileGrid {
                    MetricTile(display: bed, sub: bed.range == nil ? "average" : nil)
                    MetricTile(display: room, sub: room.range == nil ? "average" : nil)
                    MetricTile(title: "In your comfort band", value: band, unit: "%",
                               sub: Self.changesLine(t))
                }
                ForEach(actions.indices, id: \.self) { (i: Int) in
                    Label(actions[i], systemImage: "bed.double")
                        .font(.caption)
                        .fixedSize(horizontal: false, vertical: true)
                }
            }
        }
    }
}

extension NightBedCard {
    static func changesLine(_ t: NightTemps?) -> String {
        guard let n = t?.adjustmentCount else { return "of the night" }
        return n == 1 ? "1 change by the bed" : "\(n) changes by the bed"
    }
}

/// How much of the night each sensor covered.
struct NightCoverageCard: View {
    let coverage: NightCoverageMinutes?

    static func legend(_ name: String, _ minutes: Double, _ color: Color) -> some View {
        HStack(spacing: 4) {
            Circle().fill(color).frame(width: 7, height: 7).accessibilityHidden(true)
            Text(name + " " + DCFormat.minutes(minutes)).font(.caption2)
        }
    }

    private struct Part: Identifiable {
        let id: String
        let minutes: Double
        let color: Color
    }

    private var parts: [Part] {
        guard let c = coverage else { return [] }
        let all: [Part] = [Part(id: "Watch", minutes: max(0, c.watchMin ?? 0), color: Theme.good),
                           Part(id: "Phone", minutes: max(0, c.phoneMin ?? 0), color: Theme.cool),
                           Part(id: "Neither", minutes: max(0, c.neitherMin ?? 0), color: Color.white.opacity(0.2))]
        return all.filter { (p: Part) -> Bool in p.minutes > 0 }
    }

    var body: some View {
        let _ = PerfProbe.render("NightCoverageCard")
        let list = parts
        let total: Double = list.reduce(0) { (s: Double, p: Part) -> Double in s + p.minutes }
        if total > 0 {
            Card {
                SectionLabel(text: "Coverage")
                GeometryReader { geo in
                    let width: CGFloat = geo.size.width
                    HStack(spacing: 2) {
                        ForEach(list) { (p: Part) in
                            let frac = CGFloat(p.minutes / total)
                            Rectangle().fill(p.color)
                                .frame(width: max(2, width * frac - 2))
                        }
                    }
                }
                .frame(height: 10)
                .clipShape(Capsule())
                .accessibilityHidden(true)
                ViewThatFits(in: .horizontal) {
                    HStack(spacing: 12) {
                        ForEach(list) { (p: Part) in
                            NightCoverageCard.legend(p.id, p.minutes, p.color)
                        }
                    }
                    VStack(alignment: .leading, spacing: 3) {
                        ForEach(list) { (p: Part) in
                            NightCoverageCard.legend(p.id, p.minutes, p.color)
                        }
                    }
                }
                .foregroundStyle(.secondary)
            }
        }
    }
}
