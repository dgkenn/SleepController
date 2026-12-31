import SwiftUI

/// "Your week" (GET /scorecard), at the top of the Data tab's Trends. Shows nothing on a box
/// without it.
struct ScorecardCard: View {
    private var store: DataCenterStore { DataCenterStore.shared }

    var body: some View {
        let _ = PerfProbe.render("ScorecardCard")
        if let s = store.scorecard, s.shows {
            let since: Date? = store.savedFrom["scorecard"]
            ScorecardContent(card: s, savedSince: since)
        }
    }
}

struct ScorecardContent: View {
    let card: Scorecard
    var savedSince: Date? = nil

    var body: some View {
        let _ = PerfProbe.render("ScorecardContent")
        let items: [ScorecardItem] = card.items ?? []
        let weeks: [ScorecardWeek] = card.weeks ?? []
        let changes: [ScorecardChange] = card.changes ?? []
        let span: String? = ScorecardText.spanLine(card.week)
        Card {
            SectionLabel(text: "Your week")
            if let h = card.headline, !h.isEmpty {
                Text(h)
                    .font(.title3.weight(.bold))
                    .fixedSize(horizontal: false, vertical: true)
            }
            if let line = span {
                Text(line).font(.caption).foregroundStyle(.secondary)
            }
            if let since = savedSince {
                Text(DataCache.savedLine(since: since, now: Date()))
                    .font(.caption2)
                    .foregroundStyle(.secondary)
            }
            ForEach(items.indices, id: \.self) { (i: Int) in
                Divider().opacity(0.3)
                ScorecardRow(item: items[i], bars: ScorecardText.bars(weeks, item: items[i]))
            }
            if let f = card.freeze?.text, !f.isEmpty {
                Divider().opacity(0.3)
                Label(f, systemImage: "lock.fill")
                    .font(.footnote)
                    .fixedSize(horizontal: false, vertical: true)
            }
            if !changes.isEmpty {
                Divider().opacity(0.3)
                ScorecardChanges(changes: changes)
            }
        }
        .accessibilityElement(children: .contain)
        .accessibilityIdentifier("scorecard")
    }
}

struct ScorecardRow: View {
    let item: ScorecardItem
    let bars: [Double?]

    var body: some View {
        let _ = PerfProbe.render("ScorecardRow")
        let value: String = ScorecardText.valueText(item)
        let known: Bool = item.value != nil
        VStack(alignment: .leading, spacing: 4) {
            HStack(alignment: .firstTextBaseline, spacing: 8) {
                Text(item.displayLabel)
                    .font(.subheadline)
                    .fixedSize(horizontal: false, vertical: true)
                Spacer(minLength: 8)
                Text(value)
                    .font(known ? Font.subheadline.weight(.semibold) : Font.caption)
                    .foregroundStyle(known ? Color.primary : Color.secondary)
            }
            HStack(alignment: .center, spacing: 8) {
                ScorecardMark(change: item.change)
                if let b = ScorecardText.beforeText(item) {
                    Text(b).font(.caption).foregroundStyle(.secondary)
                }
                Spacer(minLength: 8)
                ScorecardBars(heights: bars)
            }
            if let t = item.text, !t.isEmpty {
                Text(t).font(.caption).foregroundStyle(.secondary)
                    .fixedSize(horizontal: false, vertical: true)
            }
        }
        .accessibilityElement(children: .ignore)
        .accessibilityLabel(ScorecardText.spoken(item))
    }
}

/// Better / worse / same / new: a shape and a word, then a colour.
struct ScorecardMark: View {
    let change: String?

    var body: some View {
        let _ = PerfProbe.render("ScorecardMark")
        if let word = ScorecardText.changeWord(change) {
            let color: Color = change == "better" ? Theme.good : (change == "worse" ? Color.orange : Color.secondary)
            HStack(spacing: 3) {
                Image(systemName: ScorecardText.changeSymbol(change))
                    .imageScale(.small)
                Text(word)
            }
            .font(.caption.weight(.semibold))
            .foregroundStyle(color)
        }
    }
}

/// The last eight weeks as small bars, newest on the right; a week without a value is a dot.
struct ScorecardBars: View {
    let heights: [Double?]

    var body: some View {
        let _ = PerfProbe.render("ScorecardBars")
        let values: [Double?] = heights
        Canvas { (ctx: inout GraphicsContext, size: CGSize) in
            let n: Int = values.count
            guard n > 0 else { return }
            let gap: CGFloat = 2
            let w: CGFloat = (size.width - gap * CGFloat(n - 1)) / CGFloat(n)
            for i in 0..<n {
                let x: CGFloat = CGFloat(i) * (w + gap)
                let newest: Bool = i == n - 1
                let tint: Color = newest ? Theme.moon : Color.white.opacity(0.3)
                if let v = values[i] {
                    let h: CGFloat = max(2, CGFloat(v) * size.height)
                    let r = CGRect(x: x, y: size.height - h, width: w, height: h)
                    ctx.fill(Path(r), with: .color(tint))
                } else {
                    let r = CGRect(x: x, y: size.height - 1, width: w, height: 1)
                    ctx.fill(Path(r), with: .color(Color.white.opacity(0.15)))
                }
            }
        }
        .frame(width: 62, height: 18)
        .accessibilityHidden(true)
    }
}

struct ScorecardChanges: View {
    let changes: [ScorecardChange]

    var body: some View {
        let _ = PerfProbe.render("ScorecardChanges")
        VStack(alignment: .leading, spacing: 4) {
            Text("What changed").font(.caption.weight(.semibold))
            ForEach(changes.indices, id: \.self) { (i: Int) in
                HStack(alignment: .firstTextBaseline, spacing: 8) {
                    Text(ScorecardText.day(changes[i].date))
                        .foregroundStyle(.secondary)
                    Text(changes[i].text ?? "")
                        .fixedSize(horizontal: false, vertical: true)
                }
                .font(.caption)
                .accessibilityElement(children: .combine)
            }
        }
    }
}
