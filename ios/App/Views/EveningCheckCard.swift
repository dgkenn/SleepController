import SwiftUI

/// "Tonight's check" (GET /evening-check): on the System screen always, on the Bed tab only
/// when this evening's check found something wrong.
struct EveningCheckCard: View {
    let check: EveningCheck

    var body: some View {
        let _ = PerfProbe.render("EveningCheckCard")
        let items: [EveningCheckItem] = check.items ?? []
        Card {
            SectionLabel(text: EveningCheckText.title)
            Text(whenLine)
                .font(.caption)
                .foregroundStyle(.secondary)
            ForEach(items.indices, id: \.self) { (i: Int) in
                EveningCheckRow(item: items[i])
            }
        }
        .accessibilityElement(children: .contain)
        .accessibilityIdentifier("evening.check")
    }

    private var whenLine: String {
        if let at = check.checkedDate {
            let today: Bool = Calendar.current.isDateInToday(at)
            let time: String = at.formatted(date: .omitted, time: .shortened)
            if today { return "Checked at " + time }
            let day: String = at.formatted(.dateTime.day().month(.abbreviated))
            return "Checked " + day + " at " + time
        }
        if let n = check.next { return "Next check at " + Fmt.clock(n) }
        return "Not checked yet"
    }
}

struct EveningCheckRow: View {
    let item: EveningCheckItem

    var body: some View {
        let _ = PerfProbe.render("EveningCheckRow")
        let bad: Bool = item.state == "warn" || item.state == "fail"
        let color: Color = bad ? Color.orange : (item.state == "ok" ? Theme.good : Color.secondary)
        VStack(alignment: .leading, spacing: 3) {
            HStack(alignment: .firstTextBaseline, spacing: 6) {
                Image(systemName: EveningCheckText.symbol(item.state))
                    .foregroundStyle(color)
                Text(item.displayTitle)
                    .font(.subheadline.weight(.medium))
                    .fixedSize(horizontal: false, vertical: true)
                Spacer(minLength: 4)
                Text(EveningCheckText.word(item.state))
                    .font(.caption.weight(.semibold))
                    .foregroundStyle(color)
            }
            if let d = item.detail, !d.isEmpty {
                Text(d).font(.caption).foregroundStyle(.secondary)
                    .fixedSize(horizontal: false, vertical: true)
            }
            if let f = item.fix, !f.isEmpty {
                Text("Fix: " + f).font(.caption)
                    .fixedSize(horizontal: false, vertical: true)
            }
        }
        .accessibilityElement(children: .ignore)
        .accessibilityLabel(EveningCheckText.spoken(item))
    }
}
