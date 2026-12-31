import SwiftUI

/// Your own experiments (the box's n-of-1 engine, sleepctl/experiments.py): pick a question,
/// the nights alternate between two arms with a washout night between, and the answer comes
/// back after about two weeks. One at a time.
struct ExperimentsView: View {
    @State private var templates: [ExperimentTemplate] = []
    @State private var running: ExperimentRecord?
    @State private var analysis: ExperimentAnalysis?
    @State private var finished: [ExperimentRecord] = []
    @State private var error: String?
    @State private var busy = false

    var body: some View {
        let _ = PerfProbe.render("ExperimentsView")
        Form {
            if let r = running {
                Section("Running") {
                    Text(r.name ?? "Experiment").font(.headline)
                    if let a = analysis?.recommendation { Text(a).font(.footnote) }
                    Button("Stop and keep the result", role: .destructive) {
                        Task { await act { try await APIClient.shared.stopExperiment(id: r.id) } }
                    }
                }
            } else {
                Section {
                    ForEach(templates) { t in
                        VStack(alignment: .leading, spacing: 4) {
                            Text(t.name ?? t.key).font(.headline)
                            if let h = t.hypothesis { Text(h).font(.footnote) }
                            if let a = t.armA, let b = t.armB {
                                Text("\(a)  vs  \(b)").font(.caption).foregroundStyle(.secondary)
                            }
                            Button("Start") {
                                Task { await act { try await APIClient.shared.startExperiment(key: t.key) } }
                            }
                            .buttonStyle(.bordered).disabled(busy)
                            .accessibilityIdentifier("experiment.start.\(t.key)")
                        }
                        .padding(.vertical, 4)
                    }
                } header: { Text("Try one") } footer: {
                    Text("About two weeks: two cycles of 3 nights per side, with a night off in between. The bed runs the temperature ones itself; for caffeine and bedtime, the Watch and Home show tonight's side.")
                }
            }
            if !finished.isEmpty {
                Section("Finished") {
                    ForEach(finished) { f in Text(f.name ?? "Experiment").font(.footnote) }
                }
            }
            if let e = error { Section { ErrorBanner(text: e) } }
        }
        .navigationTitle("Experiments")
        .countsOpen("experiments")
        .task { await load() }
        .refreshable { await load() }
    }

    private func act(_ op: @escaping () async throws -> Void) async {
        busy = true
        defer { busy = false }
        do {
            try await op()
            error = nil
        } catch { self.error = error.localizedDescription }
        await load()
    }

    private func load() async {
        do {
            let all = try await APIClient.shared.experiments()
            running = all.first { $0.status == "active" }
            finished = all.filter { $0.status == "complete" || $0.status == "stopped" }.suffix(5).reversed()
            if let r = running { analysis = try? await APIClient.shared.analyzeExperiment(id: r.id) }
            if running == nil { templates = (try? await APIClient.shared.experimentTemplates()) ?? [] }
        } catch { self.error = error.localizedDescription }
    }
}
