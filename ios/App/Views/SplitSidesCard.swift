import SwiftUI

// "Split sides": the other side of the bed gets its own temperature, on/off and nightly times
// (GET / PUT /bed/sides). A row under Alarm and Control with its switch in plain sight; turned
// on, a card opens under it. Everything shown at once, put back if it does not reach the bed
// (SidesModel). It sits BELOW the temperature control, so nothing above it ever moves.

struct SplitSidesCard: View {
    @Environment(AppModel.self) private var model

    var body: some View {
        let _ = PerfProbe.render("SplitSidesCard")
        let sides: SidesModel = model.sides
        let s: SidesShown = sides.shown
        let offline: Bool = model.boxUnreachable
        let off: Bool = offline || sides.missing
        VStack(spacing: 10) {
            RowGroup {
                HStack(spacing: 12) {
                    Image(systemName: "person.2.fill")
                        .font(.body)
                        .foregroundStyle(Theme.moon)
                        .frame(width: 28)
                    VStack(alignment: .leading, spacing: 2) {
                        Text("Split sides").font(.subheadline.weight(.semibold)).lineLimit(1)
                        Text(subLine(s, offline: offline, missing: sides.missing))
                            .font(.caption).foregroundStyle(.secondary)
                            .lineLimit(1).minimumScaleFactor(0.8)
                            .accessibilityIdentifier("sides.line")
                    }
                    Spacer(minLength: 8)
                    Toggle("Split sides", isOn: Binding<Bool>(
                        get: { s.split },
                        set: { (v: Bool) in sides.change(SidesPatch(split: v)) }))
                        .labelsHidden()
                        .disabled(off)
                        .accessibilityIdentifier("sides.split")
                }
                .padding(.horizontal, 14)
                .frame(maxWidth: .infinity, minHeight: 54, alignment: .leading)
            }
            if s.split && !sides.missing {
                SplitSidesDetail(shown: s, offline: offline)
            }
        }
        .task { await watch() }
    }

    /// Asks the box about the sides while the card is on screen (a few seconds apart).
    private func watch() async {
        while !Task.isCancelled {
            await model.sides.refresh()
            if model.sides.missing { return }
            try? await Task.sleep(nanoseconds: 5_000_000_000)
        }
    }

    private func subLine(_ s: SidesShown, offline: Bool, missing: Bool) -> String {
        if missing { return "Needs the newer software on the bed's computer" }
        if offline { return "Can't reach the bed's computer" }
        return SplitSides.rowLine(s)
    }
}

/// The open card: your side, the other side's temperature, on/off and times, and what the bed
/// is doing about it.
struct SplitSidesDetail: View {
    @Environment(AppModel.self) private var model
    let shown: SidesShown
    let offline: Bool

    var body: some View {
        let _ = PerfProbe.render("SplitSidesDetail")
        let sides: SidesModel = model.sides
        let other: String = SplitSides.sideName(shown.otherSide)
        Card {
            mineBlock(shown)
            Divider()
            if shown.needsSetup {
                setupBlock(shown)
            } else {
                otherBlock(sides, other: other)
            }
        }
        .disabled(offline)
        .opacity(offline ? 0.6 : 1)
    }

    // MARK: the other side

    /// Nothing can be sent there yet: what to do, instead of controls that would do nothing.
    private func setupBlock(_ s: SidesShown) -> some View {
        let steps: [String] = SplitSides.setupSteps(s)
        return VStack(alignment: .leading, spacing: 8) {
            Label("Not set up yet", systemImage: "exclamationmark.triangle.fill")
                .font(.subheadline.weight(.semibold))
                .foregroundStyle(Color.orange)
            Text(SplitSides.setupWhy(s))
                .font(.subheadline)
                .fixedSize(horizontal: false, vertical: true)
                .accessibilityIdentifier("sides.setup")
            ForEach(steps.indices, id: \.self) { (i: Int) in
                HStack(alignment: .firstTextBaseline, spacing: 8) {
                    Text("\(i + 1).").monospacedDigit()
                    Text(steps[i]).fixedSize(horizontal: false, vertical: true)
                }
                .font(.subheadline)
                .foregroundStyle(.secondary)
            }
        }
        .frame(maxWidth: .infinity, alignment: .leading)
    }

    @ViewBuilder private func otherBlock(_ sides: SidesModel, other: String) -> some View {
        HStack {
            Text("Other side (\(other))").font(.subheadline.weight(.semibold))
            Spacer()
            Toggle("\(other.capitalized) side on", isOn: Binding<Bool>(
                get: { shown.on },
                set: { (v: Bool) in sides.change(SidesPatch(on: v)) }))
                .labelsHidden()
                .accessibilityIdentifier("sides.on")
        }
        Stepper(onIncrement: { step(1) }, onDecrement: { step(-1) }) {
            HStack {
                Text("Temperature")
                Spacer()
                Text(SplitSides.dialText(tempF: shown.tempF)).monospacedDigit().bold()
                Text("\(BedReadout.deg(shown.tempF)) water")
                    .monospacedDigit()
                    .foregroundStyle(.secondary)
            }
        }
        .disabled(!shown.on)
        .opacity(shown.on ? 1 : 0.5)
        .accessibilityIdentifier("sides.temp")
        timeRow(title: "Start at", fallback: "22:00", value: shown.onAt, id: "sides.onAt") {
            (v: String) in sides.change(SidesPatch(onAt: v))
        }
        timeRow(title: "Off at", fallback: "07:00", value: shown.offAt, id: "sides.offAt") {
            (v: String) in sides.change(SidesPatch(offAt: v))
        }
        stateBlock(sides)
    }

    // MARK: your side

    @ViewBuilder private func mineBlock(_ s: SidesShown) -> some View {
        let ask: Bool = SplitSides.needsSideChoice(s)
        VStack(alignment: .leading, spacing: 8) {
            Text(ask ? "Which side do you sleep on?" : SplitSides.mineLine(s))
                .font(.subheadline.weight(.semibold))
                .accessibilityIdentifier("sides.mine")
            HStack(spacing: 10) {
                sideButton("left", chosen: s.chosenSide)
                sideButton("right", chosen: s.chosenSide)
            }
            if ask {
                Text("It is never guessed. Pick one and the other side follows.")
                    .font(.caption).foregroundStyle(.secondary)
            }
        }
    }

    @ViewBuilder private func sideButton(_ side: String, chosen: String?) -> some View {
        let on: Bool = chosen == side
        let title: String = side.capitalized
        if on {
            Button(title) { model.sides.change(SidesPatch(mySide: side)) }
                .buttonStyle(.borderedProminent)
                .tint(Theme.mid)
                .frame(maxWidth: .infinity, minHeight: 40)
                .accessibilityIdentifier("sides.side.\(side)")
        } else {
            Button(title) { model.sides.change(SidesPatch(mySide: side)) }
                .buttonStyle(.bordered)
                .tint(Theme.mid)
                .frame(maxWidth: .infinity, minHeight: 40)
                .accessibilityIdentifier("sides.side.\(side)")
        }
    }

    // MARK: temperature and times

    private func step(_ n: Int) {
        let f: Double = SplitSides.stepped(tempF: shown.tempF, steps: n)
        guard abs(f - shown.tempF) > 0.05 else { return }
        model.sides.change(SidesPatch(tempF: f))
    }

    /// A nightly time that is either not set (the switch is off) or a time of day.
    @ViewBuilder private func timeRow(title: String, fallback: String, value: String, id: String,
                                      send: @escaping (String) -> Void) -> some View {
        let isSet: Bool = SplitSides.clock(value) != nil
        VStack(spacing: 6) {
            Toggle(title, isOn: Binding<Bool>(
                get: { isSet },
                set: { (v: Bool) in send(v ? fallback : "") }))
                .accessibilityIdentifier(id + ".on")
            if isSet {
                DatePicker(title, selection: Binding<Date>(
                    get: { Self.date(value) },
                    set: { (d: Date) in send(Self.hhmm(d)) }),
                    displayedComponents: .hourAndMinute)
                    .accessibilityIdentifier(id)
            }
        }
    }

    private static func date(_ hhmm: String) -> Date {
        let c: (hour: Int, minute: Int) = SplitSides.clock(hhmm) ?? (22, 0)
        return Calendar.current.date(bySettingHour: c.hour, minute: c.minute, second: 0,
                                     of: Date()) ?? Date()
    }

    private static func hhmm(_ d: Date) -> String {
        let c: DateComponents = Calendar.current.dateComponents([.hour, .minute], from: d)
        return SplitSides.hhmm(hour: c.hour ?? 0, minute: c.minute ?? 0)
    }

    // MARK: what the bed is doing

    @ViewBuilder private func stateBlock(_ sides: SidesModel) -> some View {
        let words: String = sides.failure ?? (SplitSides.stateLine(shown) ?? " ")
        let problem: Bool = sides.failure != nil || SplitSides.isProblem(shown.state)
        HStack(spacing: 6) {
            if sides.failure != nil {
                Image(systemName: "exclamationmark.circle")
            }
            Text(words)
                .fixedSize(horizontal: false, vertical: true)
                .accessibilityIdentifier("sides.state")
            if sides.failure != nil {
                Button("Retry") { sides.retry() }
                    .font(.caption.weight(.semibold))
                    .buttonStyle(.borderless)
                    .accessibilityIdentifier("sides.retry")
            }
            Spacer(minLength: 0)
        }
        .font(.caption)
        .foregroundStyle(problem ? Color.orange : Color.secondary)
    }
}
