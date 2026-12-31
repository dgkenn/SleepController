import Charts
import SwiftUI

/// Caffeine on board (#11): the day's live mg curve from what you logged, a threshold line and a
/// "last coffee by" cutoff so you are under the threshold at bedtime, and the morning review of
/// what late caffeine did to your deep sleep / onset. Box: GET /day/caffeine.
struct CaffeineView: View {
    @State private var day: DayCaffeine?
    @State private var error: String?

    var body: some View {
        let _ = PerfProbe.render("CaffeineView")
        ScrollView {
            VStack(alignment: .leading, spacing: 16) {
                if let e = error { ErrorBanner(text: e) }
                if let d = day {
                    summary(d)
                    chart(d)
                    if let r = d.review, let head = r.headline { reviewCard(r, head) }
                    if let p = d.personalisation { personalCard(p) }
                } else if error == nil {
                    Card { Text("Loading…").foregroundStyle(.secondary) }
                }
            }
            .padding()
        }
        .nightBackground()
        .navigationTitle("Caffeine")
        .countsOpen("caffeine")
        .refreshable { await load() }
        .task { await load() }
    }

    private func summary(_ d: DayCaffeine) -> some View {
        Card {
            SectionLabel(text: "In your body now")
            HStack(alignment: .firstTextBaseline, spacing: 6) {
                Text("\(Int(d.nowMg ?? 0))").font(.system(size: 42, weight: .bold).monospacedDigit())
                Text("mg").font(.title3).foregroundStyle(.secondary)
            }
            Text("\(Int(d.totalMg ?? 0)) mg logged today").font(.footnote).foregroundStyle(.secondary)
            if let bed = d.bedtime, let proj = d.projectedBedtimeMg {
                let over = d.overThreshold ?? false
                Label(over ? "Still too much at bedtime: about \(Int(proj)) mg at \(bed)"
                           : "Low enough by bedtime: about \(Int(proj)) mg at \(bed)",
                      systemImage: over ? "exclamationmark.triangle.fill" : "checkmark.circle.fill")
                    .font(.subheadline).foregroundStyle(over ? Color.orange : Theme.good)
                    .fixedSize(horizontal: false, vertical: true)
            }
            if d.budgetSpent == true {
                Text("You are already near tonight's limit; more caffeine now will likely still be with you at bedtime.")
                    .font(.footnote).foregroundStyle(.orange)
            } else if let cut = d.lastCoffeeBy {
                Label("Last coffee by \(cut) to stay under \(Int(d.thresholdMg ?? 50)) mg tonight",
                      systemImage: "clock.fill")
                    .font(.subheadline.weight(.medium))
            }
        }
    }

    @ViewBuilder
    private func chart(_ d: DayCaffeine) -> some View {
        let pts = (d.curve ?? []).filter { $0.t != nil && $0.mg != nil }
        if pts.count > 1 {
            Card {
                SectionLabel(text: "Today")
                Chart {
                    ForEach(pts) { p in
                        AreaMark(x: .value("Time", (p.t ?? 0) / 60),
                                 y: .value("mg", p.mg ?? 0))
                            .foregroundStyle(LinearGradient(colors: [Theme.warm.opacity(0.35), .clear],
                                                            startPoint: .top, endPoint: .bottom))
                        LineMark(x: .value("Time", (p.t ?? 0) / 60),
                                 y: .value("mg", p.mg ?? 0))
                            .foregroundStyle(Theme.warm)
                            .interpolationMethod(.monotone)
                    }
                    if let thr = d.thresholdMg {
                        RuleMark(y: .value("Threshold", thr))
                            .foregroundStyle(.secondary.opacity(0.6))
                            .lineStyle(StrokeStyle(lineWidth: 1, dash: [4, 3]))
                            .annotation(position: .top, alignment: .leading) {
                                Text("\(Int(thr)) mg").font(.caption2).foregroundStyle(.secondary)
                            }
                    }
                    if let cut = hour(d.lastCoffeeBy) {
                        RuleMark(x: .value("Cutoff", cut))
                            .foregroundStyle(Theme.cool.opacity(0.8))
                            .lineStyle(StrokeStyle(lineWidth: 1.5))
                            .annotation(position: .topTrailing) {
                                Text("cutoff").font(.caption2).foregroundStyle(Theme.cool)
                            }
                    }
                    if let bed = hour(d.bedtime) {
                        RuleMark(x: .value("Bed", bed))
                            .foregroundStyle(Theme.moon.opacity(0.7))
                            .lineStyle(StrokeStyle(lineWidth: 1, dash: [2, 2]))
                            .annotation(position: .bottomTrailing) {
                                Text("bed").font(.caption2).foregroundStyle(Theme.moon)
                            }
                    }
                }
                .chartXScale(domain: 0...(hour(d.bedtime).map { max($0, 24) } ?? 24))
                .chartXAxis {
                    AxisMarks(values: [0, 6, 12, 18, 24]) { v in
                        AxisGridLine()
                        AxisValueLabel {
                            if let h = v.as(Double.self) { Text(clock(h)) }
                        }
                    }
                }
                .frame(height: 200)
                Text("Absorbs over ~45 min, then clears with about a \(halfLife(d))-hour half-life.")
                    .font(.caption2).foregroundStyle(.secondary)
            }
        }
    }

    private func reviewCard(_ r: CaffeineReview, _ head: String) -> some View {
        Card {
            SectionLabel(text: "What late caffeine does to your nights")
            Text(head).font(.footnote)
            ForEach(r.effects ?? []) { e in
                if e.clear == true {
                    Text("· \(e.outcome ?? "") \(fmtDiff(e.diff, e.unit)) (\(e.size ?? "") effect)")
                        .font(.caption).foregroundStyle(.secondary)
                }
            }
        }
    }

    private func personalCard(_ p: CaffeinePersonalisation) -> some View {
        Card {
            SectionLabel(text: "How fast you clear caffeine")
            if let e = p.evidence { Text(e).font(.caption).foregroundStyle(.secondary) }
            else if let n = p.note { Text(n).font(.caption).foregroundStyle(.secondary) }
        }
    }

    private func load() async {
        do { day = try await APIClient.shared.dayCaffeine(); error = nil }
        catch { self.error = error.localizedDescription }
    }

    private func hour(_ hhmm: String?) -> Double? {
        guard let hhmm else { return nil }
        let p = hhmm.split(separator: ":").compactMap { Int($0) }
        guard p.count >= 2 else { return nil }
        var h = Double(p[0]) + Double(p[1]) / 60
        if h < 6 { h += 24 }        // after-midnight bedtime on the same day axis
        return h
    }

    private func clock(_ h: Double) -> String {
        let hh = Int(h.rounded()) % 24
        return String(format: "%d%@", hh % 12 == 0 ? 12 : hh % 12, hh < 12 ? "a" : "p")
    }

    private func halfLife(_ d: DayCaffeine) -> String {
        String(format: "%g", d.halfLifeH ?? 5)
    }

    private func fmtDiff(_ v: Double?, _ unit: String?) -> String {
        guard let v else { return "" }
        return String(format: "%+.0f %@", v, unit ?? "")
    }
}

/// Daylight score (#12): a compact card for Today — morning light, day goal, dimming window and
/// whether the body clock is drifting. Box: GET /day/light.
struct DaylightCard: View {
    @State private var light: DaylightScore?

    var body: some View {
        let _ = PerfProbe.render("DaylightCard")
        Group {
            if let d = light, d.status != "no_data" {
                Card {
                    SectionLabel(text: "Daylight")
                    HStack {
                        Gauge(value: min(d.totalMin ?? 0, d.goalMin ?? 30), in: 0...(d.goalMin ?? 30)) {
                            Image(systemName: "sun.max.fill")
                        } currentValueLabel: {
                            Text("\(Int(d.totalMin ?? 0))")
                        }
                        .gaugeStyle(.accessoryCircularCapacity).tint(.yellow)
                        VStack(alignment: .leading, spacing: 3) {
                            if let h = d.headline { Text(h).font(.footnote) }
                            if d.morningStatus == "go", let p = d.morningPrompt {
                                Text(p).font(.caption).foregroundStyle(.orange)
                            }
                            if d.dimNow == true, let p = d.eveningPrompt {
                                Label(p, systemImage: "moon.fill").font(.caption).foregroundStyle(Theme.moon)
                            } else if let dim = d.dimFrom {
                                Text("Lights down from \(dim)").font(.caption).foregroundStyle(.secondary)
                            }
                        }
                    }
                    if let dr = d.drift, dr.drifting == true, let note = dr.note {
                        Label(note, systemImage: "arrow.left.arrow.right")
                            .font(.caption).foregroundStyle(.orange)
                    }
                }
            }
        }
        .task { light = try? await APIClient.shared.dayLight() }
    }
}

/// Meal timing (#13): a compact card for Today — eating window and the kitchen-closes time.
/// Box: GET /day/meals.
struct MealTimingCard: View {
    @State private var meals: DayMeals?

    var body: some View {
        let _ = PerfProbe.render("MealTimingCard")
        Group {
            if let m = meals, (m.mealsLogged ?? 0) > 0 || m.kitchenCloses != nil {
                Card {
                    SectionLabel(text: "Eating window")
                    if let f = m.firstMeal, let l = m.lastMeal {
                        LabeledContent("Today", value: "\(f)–\(l)"
                            + (m.eatingWindowH.map { String(format: " (%.1f h)", $0) } ?? ""))
                    }
                    if let k = m.kitchenCloses {
                        Label(PlainWords.lastMeal(finishBy: k, late: m.lateDinner) ?? "Finish eating by \(k)", systemImage: "fork.knife")
                            .font(.subheadline.weight(.medium))
                            .foregroundStyle(m.lateDinner == true ? Color.orange : .primary)
                    }
                    if let p = m.prompt { Text(p).font(.caption).foregroundStyle(.secondary) }
                    if let h = m.evidence?.headline { Text(h).font(.caption).foregroundStyle(.secondary) }
                }
            }
        }
        .task { meals = try? await APIClient.shared.dayMeals() }
    }
}
