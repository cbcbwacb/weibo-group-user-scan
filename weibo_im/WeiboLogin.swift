import AppKit
import WebKit

@available(macOS 14.0, *)
final class Login: NSObject, NSApplicationDelegate, NSWindowDelegate, WKNavigationDelegate, WKUIDelegate {
    let identifier: UUID
    let interactive: Bool
    var webView: WKWebView!
    var window: NSWindow?
    var checking = false

    init(identifier: UUID, interactive: Bool) {
        self.identifier = identifier
        self.interactive = interactive
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        DispatchQueue.global(qos: .utility).async {
            _ = readLine()
            DispatchQueue.main.async { NSApp.terminate(nil) }
        }
        let configuration = WKWebViewConfiguration()
        configuration.websiteDataStore = WKWebsiteDataStore(forIdentifier: identifier)
        webView = WKWebView(frame: .zero, configuration: configuration)
        webView.navigationDelegate = self
        webView.uiDelegate = self
        if interactive {
            let frame = NSRect(x: 0, y: 0, width: 980, height: 720)
            let loginWindow = NSWindow(contentRect: frame,
                styleMask: [.titled, .closable, .resizable], backing: .buffered, defer: false)
            loginWindow.title = "微博群聊归档 · 微博登录"
            loginWindow.contentView = webView
            loginWindow.delegate = self
            loginWindow.center()
            loginWindow.makeKeyAndOrderFront(nil)
            NSApp.activate(ignoringOtherApps: true)
            window = loginWindow
        }
        let address = interactive ? "https://passport.weibo.com/sso/signin" : "https://weibo.com/"
        webView.load(URLRequest(url: URL(string: address)!))
        Timer.scheduledTimer(withTimeInterval: 1, repeats: true) { [weak self] _ in
            self?.collectCookies()
        }
    }

    func windowWillClose(_ notification: Notification) {
        NSApp.terminate(nil)
    }

    func allowed(_ url: URL?) -> Bool {
        guard let url, url.scheme == "https", let host = url.host?.lowercased() else { return false }
        return ["weibo.com", "sina.com.cn", "sina.cn", "weibo.cn"].contains {
            host == $0 || host.hasSuffix("." + $0)
        }
    }

    func webView(_ webView: WKWebView, decidePolicyFor action: WKNavigationAction,
                 decisionHandler: @escaping (WKNavigationActionPolicy) -> Void) {
        decisionHandler(allowed(action.request.url) ? .allow : .cancel)
    }

    func webView(_ webView: WKWebView, createWebViewWith configuration: WKWebViewConfiguration,
                 for action: WKNavigationAction, windowFeatures: WKWindowFeatures) -> WKWebView? {
        if allowed(action.request.url) { webView.load(action.request) }
        return nil
    }

    func collectCookies() {
        guard !checking, let url = webView.url else { return }
        let atSignIn = url.host == "passport.weibo.com"
            && (url.path.hasPrefix("/sso/signin") || url.path.hasPrefix("/visitor"))
        if !interactive && atSignIn { exit(10) }
        guard url.host == "weibo.com" || url.host == "www.weibo.com" else { return }
        checking = true
        webView.configuration.websiteDataStore.httpCookieStore.getAllCookies { [weak self] cookies in
            guard let self else { return }
            checking = false
            var selected = [String: (Int, String)]()
            for cookie in cookies where !cookie.name.isEmpty && !cookie.value.isEmpty {
                let domain = cookie.domain.lowercased().trimmingCharacters(in: CharacterSet(charactersIn: "."))
                guard domain == "weibo.com" || domain.hasSuffix(".weibo.com")
                    || domain == "sina.com.cn" || domain.hasSuffix(".sina.com.cn") else { continue }
                let order = ["api.weibo.com", "weibo.com", "sina.com.cn"]
                let rank = order.firstIndex(of: domain) ?? order.count
                if rank < (selected[cookie.name]?.0 ?? Int.max) {
                    selected[cookie.name] = (rank, cookie.value)
                }
            }
            guard selected["SUB"] != nil else { return }
            let cookie = selected.keys.sorted().compactMap { name in
                selected[name].map { name + "=" + $0.1 }
            }.joined(separator: "; ")
            if let payload = try? JSONEncoder().encode(cookie) {
                FileHandle.standardOutput.write(payload + Data([10]))
            }
        }
    }
}

guard #available(macOS 14.0, *),
      CommandLine.arguments.count == 3,
      let identifier = UUID(uuidString: CommandLine.arguments[2]) else { exit(2) }
let mode = CommandLine.arguments[1]
let app = NSApplication.shared
app.setActivationPolicy(mode == "interactive" ? .regular : .accessory)
if mode == "remove" {
    let configuration = WKWebViewConfiguration()
    configuration.websiteDataStore = .nonPersistent()
    let bootstrap = WKWebView(frame: .zero, configuration: configuration)
    DispatchQueue.main.asyncAfter(deadline: .now() + 0.25) {
        WKWebsiteDataStore.remove(forIdentifier: identifier) { error in
            withExtendedLifetime(bootstrap) {}
            exit(error == nil ? 0 : 1)
        }
    }
    app.run()
    exit(0)
}
let login = Login(identifier: identifier, interactive: mode == "interactive")
app.delegate = login
app.run()
