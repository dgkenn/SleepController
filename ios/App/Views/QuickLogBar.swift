import SwiftUI

/// The one-tap logging bar: Coffee · Drink · Meal · Mood. A tap logs now; holding a button
/// offers the other sizes (espresso, tea, a snack, two drinks). Under it: "Coffee logged" with
/// Undo for a few seconds. Used at the top of Today; put it in any card or Form row
/// (`QuickLogBar()`), it brings its own state (App/QuickLogger.swift).
struct QuickLogBar: View {
    @State private var logger = QuickLogger.shared
    @State private var showMoods = false

    var body: some View {
        let _ = PerfProbe.render("QuickLogBar")
        VStack(alignment: .leading, spacing: 8) {
            HStack(spacing: 8) {
                QuickLogButton(title: "Coffee", symbol: QuickLog.coffee.symbol, id: "log.coffee",
                               items: QuickLog.caffeine, action: tap)
                QuickLogButton(title: "Drink", symbol: QuickLog.drink.symbol, id: "log.drink",
                               items: QuickLog.alcohol, action: tap)
                QuickLogButton(title: "Meal", symbol: QuickLog.meal.symbol, id: "log.meal",
                               items: QuickLog.food, action: tap)
                if #available(iOS 18.0, *) {
                    Button {
                        showMoods.toggle()
                    } label: {
                        QuickLogLabel(title: "Mood", symbol: "face.smiling", selected: showMoods)
                    }
                    .buttonStyle(.borderless)
                    .accessibilityIdentifier("log.mood")
                    .accessibilityLabel("Mood")
                }
            }
            if showMoods {
                HStack(spacing: 6) {
                    ForEach(QuickLog.moods) { m in
                        Button(m.title) {
                            showMoods = false
                            logger.log(m)
                        }
                        .font(.title)
                        .buttonStyle(.borderless)
                        .frame(maxWidth: .infinity, minHeight: 44)
                        .accessibilityIdentifier("log." + m.id)
                    }
                }
            }
            status
        }
        .disabled(logger.busy)
    }

    private func tap(_ item: QuickLogItem) {
        logger.log(item)
    }

    private var status: some View {
        HStack(alignment: .center, spacing: 6) {
            if let n = logger.note {
                Image(systemName: logger.failed ? "exclamationmark.triangle.fill" : "checkmark.circle.fill")
                    .foregroundStyle(logger.failed ? Color.orange : Theme.good)
                Text(n)
                    .foregroundStyle(logger.failed ? Color.orange : Color.primary)
                    .lineLimit(3)
                    .minimumScaleFactor(0.85)
                    .fixedSize(horizontal: false, vertical: true)
            } else {
                Text("Tap to log it now. Hold for other sizes.")
                    .foregroundStyle(.secondary)
                    .lineLimit(2)
                    .minimumScaleFactor(0.85)
            }
            Spacer(minLength: 4)
            if logger.undoable != nil {
                Button("Undo") {
                    Task { await logger.undo() }
                }
                .font(.footnote.weight(.semibold))
                .buttonStyle(.borderless)
                .accessibilityIdentifier("log.undo")
            }
        }
        .font(.footnote)
        .frame(minHeight: 30)
    }
}

/// One button of the bar: tap = the first item, hold = the list.
struct QuickLogButton: View {
    let title: String
    let symbol: String
    let id: String
    let items: [QuickLogItem]
    let action: (QuickLogItem) -> Void

    var body: some View {
        let _ = PerfProbe.render("QuickLogButton")
        Menu {
            ForEach(items) { item in
                Button {
                    action(item)
                } label: {
                    Label(Self.menuTitle(item), systemImage: item.symbol)
                }
            }
        } label: {
            QuickLogLabel(title: title, symbol: symbol, selected: false)
        } primaryAction: {
            if let first = items.first { action(first) }
        }
        .buttonStyle(.borderless)
        .accessibilityIdentifier(id)
        .accessibilityLabel(title)
        .accessibilityHint("Logs it now. Hold for other sizes.")
    }

    static func menuTitle(_ item: QuickLogItem) -> String {
        switch item.target {
        case .caffeine: return "\(item.title) · \(Int(item.amount)) mg"
        default: return item.title
        }
    }
}

struct QuickLogLabel: View {
    let title: String
    let symbol: String
    let selected: Bool

    var body: some View {
        let _ = PerfProbe.render("QuickLogLabel")
        VStack(spacing: 4) {
            Image(systemName: symbol).font(.title3)
            Text(title)
                .font(.caption.weight(.medium))
                .lineLimit(1)
                .minimumScaleFactor(0.6)
        }
        .foregroundStyle(Color.primary)
        .frame(maxWidth: .infinity, minHeight: 56)
        .background(selected ? Theme.mid.opacity(0.35) : Color.white.opacity(0.07),
                    in: RoundedRectangle(cornerRadius: 12))
        .contentShape(RoundedRectangle(cornerRadius: 12))
    }
}
