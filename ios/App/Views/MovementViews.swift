import Charts
import SwiftUI

/// Today tab: today's movement target (push / maintain / recover from readiness, scaled from
/// your own usual day: GET /day/movement), progress with Health's live step count, the meal
/// walks, and the movement-break / meal-walk switches (App/MovementCoach.swift).
struct MovementTargetSection: View {
    @State private var day: DayMovement?
    @State private var liveSteps: Double?
    @AppStorage(MovementCoach.breaksKey, store: Store.shared.defaults) private var breaksOn = false
    @AppStorage(MovementCoach.mealWalksKey, store: Store.shared.defaults) private var mealWalksOn = true

    private var soFar: Double { max(day?.steps?.soFar ?? 0, liveSteps ?? 0) }
    private var target: Double { day?.steps?.target ?? 0 }

    var body: some View {
        let _ = PerfProbe.render("MovementTargetSection")
        Section {
            if let d = day, target > 0 {
                VStack(alignment: .leading, spacing: 6) {
                    // one sentence first, the numbers second
                    let pace = MovementPlanner.pace(soFar: soFar, target: target, profile: d.profile,
                                                    now: Date())
                    Text(PlainWords.movement(pace: pace)).font(.subheadline.weight(.medium))
                        .fixedSize(horizontal: false, vertical: true)
                    ProgressView(value: min(soFar, target), total: target)
                        .tint(tint(d.mode))
                    Text(PlainWords.steps(soFar: soFar, target: target) + " · " + (d.modeText ?? "your usual day"))
                        .font(.footnote).monospacedDigit()
                        .fixedSize(horizontal: false, vertical: true)
                    if let e = d.activeEnergy, let t = e.targetKcal, t > 0 {
                        Text("Active energy \(Int(e.soFarKcal ?? 0)) / \(Int(t)) kcal")
                            .font(.caption).foregroundStyle(.secondary)
                    }
                    if let n = d.note { Text(n).font(.caption2).foregroundStyle(.secondary) }
                }
                ForEach(d.mealWalks ?? []) { w in
                    LabeledContent("Walk after \(w.kind ?? "meal") \(w.at ?? "")",
                                   value: w.status == "walked" ? "done" : (w.status ?? "–"))
                        .font(.footnote)
                }
            } else {
                Text("Your target appears once Health has sent a few days of steps.")
                    .font(.footnote).foregroundStyle(.secondary)
            }
            Toggle("Movement breaks", isOn: $breaksOn)
                .onChange(of: breaksOn) { _, on in
                    Task {
                        if on, PermissionAsk.canAsk {
                            await MovementCoach.shared.requestAccess()
                        } else {
                            await MovementCoach.shared.refresh(force: false)
                        }
                    }
                }
            Toggle("Walk after meals", isOn: $mealWalksOn)
                .onChange(of: mealWalksOn) { _, on in
                    if on, PermissionAsk.canAsk { Task { await MovementCoach.shared.requestAccess() } }
                }
        } header: { Text("Move today") } footer: {
            Text("Breaks: a nudge after about 50 minutes sitting still, never in meetings, the evening or at night. Walks: a reminder 12 minutes after you log a meal. Quiet hours and the daily limit are in Settings > Notifications.")
        }
        .task {
            day = try? await APIClient.shared.dayMovement()
            liveSteps = await MovementCoach.shared.stepsToday()
        }
    }

    private func tint(_ mode: String?) -> Color {
        switch mode {
        case "push": return .green
        case "recover": return .orange
        default: return Theme.cool
        }
    }
}

/// Reports tab: is fitness improving, steady or slipping (GET /fitness/trend), with the
/// evidence and the weekly heart-rate recovery and resting heart rate.
struct FitnessTrendCard: View {
    @State private var trend: FitnessTrend?

    private struct Point: Identifiable {
        var id: String { week + series }
        let week: String
        let series: String
        let value: Double
    }

    private var points: [Point] {
        (trend?.weeks ?? []).flatMap { w -> [Point] in
            guard let wk = w.week?.suffix(5) else { return [] }
            var out: [Point] = []
            if let h = w.hrr1 { out.append(Point(week: String(wk), series: "HR recovery", value: h)) }
            if let r = w.restingHr { out.append(Point(week: String(wk), series: "Resting HR", value: r)) }
            return out
        }
    }

    var body: some View {
        let _ = PerfProbe.render("FitnessTrendCard")
        Card {
            SectionLabel(text: "Fitness trend")
            if let t = trend {
                Label(verdictTitle(t.verdict), systemImage: icon(t.verdict))
                    .font(.headline)
                    .foregroundStyle(color(t.verdict))
                if let h = t.headline { Text(h).font(.footnote) }
                ForEach(t.evidence ?? []) { e in
                    if let s = e.text {
                        Label(s, systemImage: (e.vote ?? 0) > 0 ? "arrow.up.right" :
                                ((e.vote ?? 0) < 0 ? "arrow.down.right" : "arrow.right"))
                            .font(.caption)
                    }
                }
                if !points.isEmpty {
                    Chart(points) { p in
                        LineMark(x: .value("Week", p.week), y: .value("bpm", p.value))
                            .foregroundStyle(by: .value("Series", p.series))
                        PointMark(x: .value("Week", p.week), y: .value("bpm", p.value))
                            .foregroundStyle(by: .value("Series", p.series))
                    }
                    .chartXAxis { AxisMarks(values: .automatic(desiredCount: 4)) }
                    .frame(height: 150)
                }
                if let n = t.note { Text(n).font(.caption2).foregroundStyle(.secondary) }
            } else {
                Text("Workouts with the Watch on, and resting heart rate in Health, give the trend.")
                    .font(.footnote).foregroundStyle(.secondary)
            }
        }
        .task { trend = try? await APIClient.shared.fitnessTrend() }
    }

    private func verdictTitle(_ v: String?) -> String {
        switch v {
        case "improving": return "Improving"
        case "slipping": return "Slipping"
        case "steady": return "Steady"
        default: return "Not enough data yet"
        }
    }

    private func icon(_ v: String?) -> String {
        switch v {
        case "improving": return "arrow.up.heart.fill"
        case "slipping": return "arrow.down.heart.fill"
        default: return "heart.fill"
        }
    }

    private func color(_ v: String?) -> Color {
        switch v {
        case "improving": return .green
        case "slipping": return .orange
        default: return .primary
        }
    }
}
