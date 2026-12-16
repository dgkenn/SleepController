import SwiftUI

/// What a TimelineView gave its content (`tl.date`), from the Watch model's 15-s clock instead.
struct Tick { let date: Date }

/// Content that follows the clock (WatchModel.clock, moved every 15 s while the app is open).
/// Not a TimelineView: on the phone those held the main thread inside SwiftUI's update for up
/// to 15 s at a time (2026-12-15), and the Watch used the same construct.
struct WatchTicking<Content: View>: View {
    @Environment(WatchModel.self) private var model
    private let content: (Tick) -> Content
    init(@ViewBuilder content: @escaping (Tick) -> Content) { self.content = content }
    var body: some View { content(Tick(date: model.clock)) }
}
