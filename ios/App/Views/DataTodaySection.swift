import SwiftUI

/// Data tab, Today (GET /datacenter/today): readiness, the day's plan, energy, movement,
/// daylight, caffeine, the last meal, stress and air. The reply is loosely typed, so each part
/// is a card made from whatever fields it carries. Logging (coffee, drinks, meals, mood) stays
/// in the Today tab.
struct DataTodaySection: View {
    private var store: DataCenterStore { DataCenterStore.shared }

    private struct Part: Identifiable {
        let id: String
        let title: String
        let icon: String
        let value: JSONValue
    }

    private static func title(_ key: String) -> (String, String) {
        switch key {
        case "readiness": return ("Readiness", "gauge.with.needle")
        case "day_plan": return ("Today's plan", "list.bullet.rectangle")
        case "energy": return ("Energy", "bolt.fill")
        case "movement": return ("Movement", "figure.walk")
        case "daylight": return ("Daylight", "sun.max.fill")
        case "caffeine": return ("Caffeine", "cup.and.saucer.fill")
        case "last_meal": return ("Last meal", "fork.knife")
        case "stress": return ("Stress", "waveform.path.ecg")
        case "air": return ("Air", "wind")
        default: return (DCKey.human(key), "circle")
        }
    }

    private var parts: [Part] {
        guard let t = store.today else { return [] }
        var out: [Part] = []
        for (key, value) in t.parts {
            let (title, icon) = Self.title(key)
            out.append(Part(id: key, title: title, icon: icon, value: value))
        }
        return out
    }

    var body: some View {
        let _ = PerfProbe.render("DataTodaySection")
        let list = parts
        VStack(alignment: .leading, spacing: 16) {
            DCLoadNote(load: store.state("today"), hasData: store.today != nil,
                       collecting: "Today's summary isn't on the bed's computer yet. The Today tab has caffeine, daylight and meals in the meantime.")
            if store.today != nil && list.isEmpty {
                DCCollectingCard(text: "Nothing for today yet: readiness arrives after the morning check-in, the rest as the day goes on.")
            }
            ForEach(list) { (p: Part) in
                DCLooseCard(title: p.title, icon: p.icon, value: p.value)
            }
        }
        .task { await DataCenterStore.shared.loadToday() }
    }
}
