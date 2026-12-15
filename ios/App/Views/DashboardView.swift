import SwiftUI
import WebKit

/// Everything else, exactly as it is today: the full web dashboard (Data, Learning, Airway,
/// Experiments, settings for lights, phone alarm, gym, shift...) inside the app, already signed
/// in (the app's token is handed to the page as its session cookie).
struct DashboardView: View {
    @AppStorage("dashboardPath") private var path = "/"
    @State private var reloadToken = 0

    var body: some View {
        let _ = PerfProbe.render("DashboardView")
        NavigationStack {
            WebDashboard(url: Self.dashboardURL(path: path), reloadToken: reloadToken)
                .ignoresSafeArea(edges: .bottom)
                .navigationTitle("Dashboard")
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
