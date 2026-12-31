import SwiftUI
import WebKit

/// "Advanced (web)": the web dashboard inside the app, already signed in (the app's token is
/// handed to the page as its session cookie), for what has no native screen yet: settings for
/// lights, the phone alarm, the wake plug, gym, shift and calendar; comfort calibration, the bed
/// self-test and priming; the learning pages' detail (phases, ledger, autopilot's evidence,
/// efficacy trials, decisions and parameters); the doctor's report; night notes; hypnogram
/// import; logs and recent events. Health, the Pod, learning status and every night's timeline
/// are native now (SystemView.swift, NightTimelineView.swift).
struct DashboardView: View {
    @AppStorage("dashboardPath") private var path = "/"
    @State private var reloadToken = 0

    var body: some View {
        let _ = PerfProbe.render("DashboardView")
        NavigationStack {
            WebDashboard(url: Self.dashboardURL(path: path), reloadToken: reloadToken)
                .ignoresSafeArea(edges: .bottom)
                .navigationTitle("Dashboard")
                .countsOpen("dashboard")
                .navigationBarTitleDisplayMode(.inline)
                .toolbar {
                    ToolbarItem(placement: .topBarTrailing) {
                        Button { reloadToken += 1 } label: { Image(systemName: "arrow.clockwise") }
                    }
                }
        }
    }

    /// The web dashboard's address: the Settings override, else the home address without /api.
    static func dashboardURL(path: String = "/") -> URL? {
        let s = Store.shared
        let custom = s.defaults.string(forKey: "dashboardURL") ?? ""
        var base = custom.isEmpty ? s.localURL : custom
        if base.hasSuffix("/api") { base = String(base.dropLast(4)) }
        while base.hasSuffix("/") { base = String(base.dropLast()) }
        return URL(string: base + path)
    }
}

struct WebDashboard: UIViewRepresentable {
    let url: URL?
    let reloadToken: Int

    func makeCoordinator() -> Coordinator { Coordinator() }

    func makeUIView(context: Context) -> WKWebView {
        let cfg = WKWebViewConfiguration()
        cfg.websiteDataStore = .default()
        let web = WKWebView(frame: .zero, configuration: cfg)
        web.allowsBackForwardNavigationGestures = true
        web.isOpaque = false
        web.backgroundColor = .black
        load(web)
        context.coordinator.lastToken = reloadToken
        return web
    }

    func updateUIView(_ web: WKWebView, context: Context) {
        if context.coordinator.lastToken != reloadToken {
            context.coordinator.lastToken = reloadToken
            load(web)
        }
    }

    private func load(_ web: WKWebView) {
        guard let url else { return }
        let go = { web.load(URLRequest(url: url)) }
        guard let token = Store.shared.token, let host = url.host,
              let cookie = HTTPCookie(properties: [.domain: host, .path: "/", .name: "session",
                                                   .value: token,
                                                   .expires: Date().addingTimeInterval(30 * 86400)])
        else { go(); return }
        web.configuration.websiteDataStore.httpCookieStore.setCookie(cookie) { go() }
    }

    final class Coordinator { var lastToken = 0 }
}
