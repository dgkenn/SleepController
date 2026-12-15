import SwiftUI

/// Every touch is a tap, however fast. SwiftUI's Button folds a quick second tap into a
/// double-tap and fires once: five quick Hotter taps reached the bed as three
/// (2026-12-15 simulator glitch check). For the temperature buttons, where quick repeated taps
/// are the whole point. Scrolling that starts on the button still scrolls (the gesture is
/// simultaneous and a moving touch is not a tap); VoiceOver and UI tests see a normal button.
struct RapidTap: ViewModifier {
    let enabled: Bool
    let action: () -> Void
    @State private var down = false

    func body(content: Content) -> some View {
        content
            .contentShape(Rectangle())
            .scaleEffect(down ? 0.94 : 1)
            .animation(.easeOut(duration: 0.08), value: down)
            .simultaneousGesture(
                DragGesture(minimumDistance: 0)
                    .onChanged { _ in if !down { down = true } }
                    .onEnded { v in
                        down = false
                        guard enabled, abs(v.translation.width) < 24,
                              abs(v.translation.height) < 24 else { return }
                        action()
                    })
            .accessibilityElement(children: .combine)
            .accessibilityAddTraits(.isButton)
            .accessibilityAction { if enabled { action() } }
            .disabled(!enabled)
    }
}

extension View {
    func rapidTap(enabled: Bool = true, _ action: @escaping () -> Void) -> some View {
        modifier(RapidTap(enabled: enabled, action: action))
    }
}
