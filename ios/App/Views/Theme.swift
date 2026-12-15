import SwiftUI

/// The app's look, matched to the icon: a night-indigo sky, warm moonlight, and the bed's
/// water running from cool teal to warm coral.
enum Theme {
    static let night = Color(red: 0.035, green: 0.04, blue: 0.11)
    static let sky = Color(red: 0.09, green: 0.10, blue: 0.26)
    static let card = Color(red: 0.10, green: 0.11, blue: 0.20)
    static let cardStroke = Color.white.opacity(0.08)
    static let moon = Color(red: 1.0, green: 0.84, blue: 0.56)
    static let cool = Color(red: 0.27, green: 0.80, blue: 0.86)
    static let mid = Color(red: 0.55, green: 0.55, blue: 1.0)
    static let warm = Color(red: 1.0, green: 0.55, blue: 0.45)
    /// The temperature buttons, the same everywhere and at every hour: Colder blue, Hotter red.
    static let colder = Color(red: 0.16, green: 0.48, blue: 1.0)
    static let hotter = Color(red: 1.0, green: 0.23, blue: 0.19)
    static let good = Color(red: 0.40, green: 0.86, blue: 0.55)

    /// The sky behind every screen.
    static var background: some View {
        LinearGradient(colors: [sky, night], startPoint: .top, endPoint: .bottom)
            .ignoresSafeArea()
    }

    /// Cool → warm across the dial (-100 ... 100).
    static func thermal(level: Double) -> Color {
        let t = max(0, min(1, (level + 100) / 200))
        return t < 0.5 ? mix(coolRGB, midRGB, t * 2) : mix(midRGB, warmRGB, (t - 0.5) * 2)
    }

    /// For an arc drawn from 0° and then rotated by 135° (ThermalArc): the gradient rotates
    /// with it, so it is laid out over the arc's own 0-270°.
    static let thermalGradient = AngularGradient(colors: [cool, mid, warm],
                                                 center: .center,
                                                 startAngle: .degrees(0), endAngle: .degrees(270))

    private static let coolRGB = (0.27, 0.80, 0.86)
    private static let midRGB = (0.55, 0.55, 1.0)
    private static let warmRGB = (1.0, 0.55, 0.45)

    private static func mix(_ a: (Double, Double, Double), _ b: (Double, Double, Double),
                            _ t: Double) -> Color {
        Color(red: a.0 + (b.0 - a.0) * t, green: a.1 + (b.1 - a.1) * t, blue: a.2 + (b.2 - a.2) * t)
    }
}

extension View {
    /// The night background for a screen, with the scroll/list's own background hidden.
    func nightBackground() -> some View {
        self.scrollContentBackground(.hidden)
            .background(Theme.background)
    }
}
