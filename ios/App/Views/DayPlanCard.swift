import SwiftUI

/// Bed > More > Today's plan, in the morning and by day: the day's call from readiness (Push /
/// Maintain / Recover), training guidance for the workout app (Zone), the caffeine cutoff,
/// tonight's bedtime and wind-down, the one or two actions that matter, and the energy forecast.
/// Box: `day_plan` in GET /watch/today (sleepctl/learning/day_plan.py); GET /day/energy.
struct DayPlanCard: View {
    @Environment(AppModel.self) private var model
    let phase: DayPhase

    var body: some View {
        let _ = PerfProbe.render("DayPlanCard")
        if phase == .morning || phase == .day, let p = model.today?.dayPlan, let label = p.label {
            Card {
                HStack(alignment: .firstTextBaseline) {
                    SectionLabel(text: "Day plan")
                    Spacer()
                    Text(label.uppercased())
                        .font(.caption.weight(.heavy))
                        .padding(.horizontal, 10).padding(.vertical, 4)
                        .foregroundStyle(tint(p.call))
                        .background(tint(p.call).opacity(0.18), in: Capsule())
                }
                if let h = p.headline { Text(h).font(.headline) }
                if let s = p.suggestion {
                    Label(s, systemImage: "figure.run").font(.subheadline)
                }
                if let line = p.trainingLine {
                    Text(line).font(.footnote).foregroundStyle(.secondary)
                }
                HStack(alignment: .top, spacing: 18) {
                    if let c = p.caffeineCutoff { fact("cup.and.saucer.fill", "Caffeine until", c) }
                    if let b = p.bed { fact("bed.double.fill", "In bed by", b) }
                    if let w = p.windDown { fact("moon.stars.fill", "Wind down", w) }
                }
                if let acts = p.actions, !acts.isEmpty {
                    VStack(alignment: .leading, spacing: 6) {
                        ForEach(Array(acts.enumerated()), id: \.offset) { item in
                            Label(item.element, systemImage: item.offset == 0 ? "1.circle.fill" : "2.circle.fill")
                                .font(.subheadline)
                        }
                    }
                }
                if p.illness == true, let comfort = p.tonightComfort {
                    Label("Tonight: \(comfort)", systemImage: "thermometer.medium")
                        .font(.footnote).foregroundStyle(.orange)
                }
                EnergyChart()
                Text("Wellness guidance from your own baselines, not medical advice.")
                    .font(.caption2).foregroundStyle(.tertiary)
            }
        }
    }

    private func fact(_ icon: String, _ title: String, _ value: String) -> some View {
        VStack(alignment: .leading, spacing: 2) {
            Label(title, systemImage: icon).font(.caption2).foregroundStyle(.secondary)
            Text(Fmt.clock(value)).font(.subheadline.bold())
        }
    }

    private func tint(_ call: String?) -> Color {
        switch call {
        case "PUSH": return Theme.good
        case "RECOVER": return .orange
        default: return Theme.mid
        }
    }
}
