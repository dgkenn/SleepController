import SwiftUI

// The one temperature control, near the top of the Bed tab and always the same size: the dial
// number, big Colder / Hotter, a line that confirms every tap ("+2 · Sending…" → "Sent" →
// "Bed applied ✓", or "Didn't reach the bed · Retry"), where the bed is and where it is heading,
// who is in control, and whether the bed is on. Every line is always there (a blank holds its
// place) and digits are monospaced, so nothing moves when a value changes.

struct TempControlCard: View {
    @Environment(AppModel.self) private var model

    var body: some View {
        let _ = PerfProbe.render("TempControlCard")
        let s: BedStatus? = model.status
        let on: Bool = model.shownPower
        let canChange: Bool = on && model.shownMode != "view"
        let shown: Double? = model.shownLevel
        let phase: SendPhase = model.dialPhase
        let moving: Bool = phase != .idle && !phase.isFailed && phase != .applied
        Card {
            HStack {
                SectionLabel(text: "Bed · " + Fmt.stateText(s))
                Spacer()
                PowerChip(on: on)
            }
            TempValue(level: shown, on: on, moving: moving, canChange: canChange)
            ThermalBar(level: on ? shown : nil, nowLevel: on ? s?.bedNow?.nowLevel : nil)
            HStack(spacing: 12) {
                DialButton(symbol: "minus", enabled: canChange) { model.tapDial(-1) }
                DialButton(symbol: "plus", enabled: canChange) { model.tapDial(1) }
            }
            .sensoryFeedback(.selection, trigger: model.batch.pending)
            .sensoryFeedback(.error, trigger: model.dialRefusals)
            .sensoryFeedback(.success, trigger: model.dialApplies)
            SendStateLine(phase: phase, idle: model.dialNote ?? "", retry: { model.retryDial() },
                          sentNote: model.dialSentLine)
            TempReadout()
        }
    }
}

/// "On" / "Off", top right of the control.
struct PowerChip: View {
    let on: Bool
    var body: some View {
        let _ = PerfProbe.render("PowerChip")
        let ink: Color = on ? Theme.good : Color.secondary
        Label(on ? "On" : "Off", systemImage: "power")
            .font(.caption2.weight(.semibold))
            .foregroundStyle(ink)
            .padding(.horizontal, 8).padding(.vertical, 3)
            .background(ink.opacity(0.14), in: Capsule())
            .accessibilityLabel(on ? "Power on" : "Power off")
    }
}

/// The dial number (what the Eight Sleep app shows) with the water's °F under it.
struct TempValue: View {
    @Environment(AppModel.self) private var model
    let level: Double?
    let on: Bool
    /// A change is on its way: the number takes the colour of where it is going.
    let moving: Bool
    let canChange: Bool
    @State private var aboutSurface = false

    var body: some View {
        let _ = PerfProbe.render("TempValue")
        let number: String = on ? Fmt.dial(level: level) : "Off"
        let ink: Color = moving ? Theme.thermal(level: level ?? 0) : Color.primary
        VStack(spacing: 0) {
            Text(number)
                .font(.system(size: 60, weight: .bold, design: .rounded))
                .monospacedDigit()
                .contentTransition(.numericText())
                .foregroundStyle(ink)
                .animation(.snappy, value: level)
                .lineLimit(1)
                .minimumScaleFactor(0.6)
                .frame(height: 68)
                .accessibilityElement(children: .ignore)
                .accessibilityLabel("Bed temperature")
                .accessibilityValue(on ? "dial \(Fmt.dial(level: level))" : "off")
                .accessibilityAdjustableAction { (dir: AccessibilityAdjustmentDirection) in
                    guard canChange else { return }
                    model.tapDial(dir == .increment ? 1 : -1)
                }
            // one line, held whether or not there is a surface reading: nothing moves
            HStack(spacing: 6) {
                Text(on ? water : " ")
                    .foregroundStyle(.secondary)
                    .accessibilityHidden(true)
                surfaceButton
            }
            .font(.footnote)
            .monospacedDigit()
            .lineLimit(1)
            .minimumScaleFactor(0.7)
        }
        .frame(maxWidth: .infinity)
        .alert("Surface temperature", isPresented: $aboutSurface) {
            Button("OK", role: .cancel) {}
        } message: {
            Text(SurfaceLine.info)
        }
    }

    /// The measured surface, quieter than the water; a tap says what the difference is.
    @ViewBuilder private var surfaceButton: some View {
        if let t = SurfaceLine.text(model.status?.bedSurface, now: model.clock) {
            Button { aboutSurface = true } label: {
                HStack(spacing: 3) {
                    Text(t)
                    Image(systemName: "info.circle")
                }
                .font(.caption2)
                .foregroundStyle(.tertiary)
                .contentShape(Rectangle().inset(by: -10))
            }
            .buttonStyle(.plain)
            .accessibilityIdentifier("bed.surface")
        }
    }

    private var water: String {
        guard let l = level else { return "-- water" }
        return "\(BedReadout.deg(Dial.fahrenheit(level: l))) water"
    }
}

/// The dial as a bar, cool to warm: a dot where the bed is heading, a tick where it is now.
struct ThermalBar: View {
    let level: Double?
    let nowLevel: Double?

    var body: some View {
        let _ = PerfProbe.render("ThermalBar")
        GeometryReader { (g: GeometryProxy) in
            let w: CGFloat = g.size.width
            ZStack(alignment: .leading) {
                Capsule()
                    .fill(LinearGradient(colors: [Theme.cool, Theme.mid, Theme.warm],
                                         startPoint: .leading, endPoint: .trailing))
                    .opacity(level == nil ? 0.25 : 0.8)
                    .frame(width: w, height: 6)
                if let n = nowLevel {
                    Capsule().fill(Color.white.opacity(0.85))
                        .frame(width: 3, height: 14)
                        .offset(x: spot(n, w) - 1.5)
                }
                if let l = level {
                    Circle()
                        .fill(Theme.thermal(level: l))
                        .overlay(Circle().stroke(Color.white, lineWidth: 2))
                        .frame(width: 14, height: 14)
                        .offset(x: spot(l, w) - 7)
                        .animation(.snappy, value: l)
                }
            }
            .frame(width: w, height: 16, alignment: .leading)
        }
        .frame(height: 16)
        .accessibilityHidden(true)
    }

    private func spot(_ level: Double, _ width: CGFloat) -> CGFloat {
        let t: Double = max(0, min(1, (level + 100) / 200))
        return CGFloat(t) * width
    }
}

/// Colder (blue, down arrow) / Hotter (red, up arrow). `symbol` "minus"/"plus" only names the
/// button for the UI tests (dial.minus / dial.plus).
struct DialButton: View {
    let symbol: String
    let enabled: Bool
    let action: () -> Void
    var body: some View {
        let _ = PerfProbe.render("DialButton")
        let hotter = symbol == "plus"
        let tint = hotter ? Theme.hotter : Theme.colder
        Label(hotter ? "Hotter" : "Colder", systemImage: hotter ? "arrow.up" : "arrow.down")
            .font(.title2.weight(.bold))
            .foregroundStyle(.white)
            .frame(maxWidth: .infinity, minHeight: 76)
            .background(tint, in: RoundedRectangle(cornerRadius: 20))
            .rapidTap(enabled: enabled, action)
            .opacity(enabled ? 1 : 0.4)
            .accessibilityLabel(hotter ? "Hotter" : "Colder")
            .accessibilityIdentifier("dial.\(symbol)")
    }
}

/// Two lines under the buttons: "Bed now 85.2°F → heading to 86°F · ~2 min", and who is in
/// control ("Yours until 11:04 pm, then Auto" / "Auto" / "Manual: holds steady at 85.2°F").
struct TempReadout: View {
    @Environment(AppModel.self) private var model

    var body: some View {
        let _ = PerfProbe.render("TempReadout")
        Ticking { (tl: Tick) in
            let on: Bool = model.shownPower
            let mode: String = model.shownMode
            let nowText: String = BedReadout.nowLine(status: model.status, shownLevel: model.shownLevel,
                                                     powerOn: on)
            let hold: HoldInfo? = model.status?.hold
            let until: String? = heldUntil(mode, tl.date)
            let boxHold: AppHold? = HeldTemp.active(model.status?.appHold, now: tl.date)
            let held: Bool = until != nil || boxHold != nil
                || (hold?.live != false && hold?.ownerLevel != nil)
            // Manual has no window of its own, but a change made there is locked too
            let guess: Date? = model.holdUntil.flatMap { (d: Date) -> Date? in d > tl.date ? d : nil }
            let owner: String = BedReadout.ownerLine(mode: mode, powerOn: on, holdUntil: until,
                                                     hold: hold, appHold: boxHold,
                                                     deviceLevel: model.status?.deviceLevel,
                                                     now: tl.date, phoneUntil: guess,
                                                     autoLimit: model.status?.autoLimit,
                                                     offPending: model.status?.offPending)
            VStack(alignment: .leading, spacing: 5) {
                line(nowText, icon: "thermometer.medium")
                    .accessibilityIdentifier("bed.now")
                line(owner, icon: ownerIcon(mode, on, held))
                    .accessibilityIdentifier("bed.owner")
            }
        }
    }

    private func line(_ text: String, icon: String) -> some View {
        HStack(spacing: 6) {
            Image(systemName: icon).frame(width: 16)
            Text(text).lineLimit(1).minimumScaleFactor(0.7)
            Spacer(minLength: 0)
        }
        .font(.caption)
        .monospacedDigit()
        .foregroundStyle(.secondary)
        .frame(maxWidth: .infinity, minHeight: 18, alignment: .leading)
        .accessibilityElement(children: .combine)
    }

    /// Until when an app change holds in Auto, written out ("11:04 pm"); nil once it is over.
    private func heldUntil(_ mode: String, _ now: Date) -> String? {
        guard mode == "auto", let until = model.holdUntil, until > now else { return nil }
        return until.formatted(date: .omitted, time: .shortened)
    }

    private func ownerIcon(_ mode: String, _ on: Bool, _ held: Bool) -> String {
        if !on { return "power" }
        switch mode {
        case "manual": return "slider.horizontal.3"
        case "view": return "eye"
        default: return held ? "hand.raised.fill" : "wand.and.stars"
        }
    }
}
