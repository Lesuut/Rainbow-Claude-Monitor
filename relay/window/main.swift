// Rainbow Relay - the control window.
//
// A borderless Liquid Glass panel, built like the Rainbow Claude widget, that
// shows relay.html from the local Rainbow Relay server (relay.py) in a
// transparent WKWebView. No Dock icon: the app lives in the menu bar.
// The window moves on its own, independent of the Rainbow Claude widget.
//
//   drag the header      - move the widget (the position is remembered)
//   menu bar icon        - keep on top / reload / open the full panel / quit
//
// Built by install.sh with plain swiftc; no Xcode project.

import Cocoa
import WebKit

let serverURL = URL(string: CommandLine.arguments.dropFirst().first ?? "http://127.0.0.1:8790/")!
let widgetWidth: CGFloat = 380
let cornerRadius: CGFloat = 20
let dragStripHeight: CGFloat = 34

// Borderless windows refuse key status by default; the picker and buttons need it.
final class WidgetPanel: NSPanel {
    override var canBecomeKey: Bool { true }
    override var canBecomeMain: Bool { false }
}

// A transparent strip over the page header that moves the window.
final class DragStrip: NSView {
    var onMoved: (() -> Void)?
    var menuProvider: (() -> NSMenu)?
    override func mouseDown(with event: NSEvent) {
        window?.performDrag(with: event)
        onMoved?()
    }
    override func rightMouseDown(with event: NSEvent) {
        if let m = menuProvider?() { NSMenu.popUpContextMenu(m, with: event, for: self) }
    }
    override func acceptsFirstMouse(for event: NSEvent?) -> Bool { true }
}

final class TransparentWebView: WKWebView {
    override func acceptsFirstMouse(for event: NSEvent?) -> Bool { true }
}

final class AppDelegate: NSObject, NSApplicationDelegate, WKScriptMessageHandler, WKNavigationDelegate, NSWindowDelegate {
    var panel: WidgetPanel!
    var web: TransparentWebView!
    var strip: DragStrip!
    var statusItem: NSStatusItem!
    var appAgent: ClaudeAppAgent?
    let defaults = UserDefaults.standard

    var holder: NSView!
    var glassView: NSView?

    // On: the pane is drawn by the page itself - a faint fill and a lit rim
    // over the bare wallpaper, like the system widgets in the Clear style.
    // Off: the system's regular Liquid Glass sits behind the page instead.
    var clearGlass: Bool {
        get { defaults.object(forKey: "clearGlass") as? Bool ?? true }
        set { defaults.set(newValue, forKey: "clearGlass"); applyGlassStyle() }
    }

    var onTop: Bool {
        get { defaults.bool(forKey: "onTop") }
        set { defaults.set(newValue, forKey: "onTop"); applyLevel() }
    }

    func applicationDidFinishLaunching(_ note: Notification) {
        buildWindow()
        buildStatusItem()
        watchPointer()
        appAgent = ClaudeAppAgent(server: serverURL)
        appAgent?.start()
        load()
    }

    // MARK: window

    func buildWindow() {
        let height: CGFloat = 160
        let screen = NSScreen.main?.visibleFrame ?? NSRect(x: 0, y: 0, width: 1440, height: 900)
        var origin = NSPoint(x: screen.maxX - widgetWidth - 390, y: screen.maxY - height - 24)
        if let saved = defaults.string(forKey: "topLeft") {
            let p = NSPointFromString(saved)
            // Keep the saved spot only while it is still on some screen.
            if NSScreen.screens.contains(where: { $0.frame.contains(p) }) {
                origin = NSPoint(x: p.x, y: p.y - height)
            }
        }

        panel = WidgetPanel(contentRect: NSRect(origin: origin, size: NSSize(width: widgetWidth, height: height)),
                            styleMask: [.borderless, .nonactivatingPanel],
                            backing: .buffered, defer: false)
        panel.isOpaque = false
        panel.backgroundColor = .clear
        panel.hasShadow = true
        panel.hidesOnDeactivate = false
        panel.isReleasedWhenClosed = false
        // The task box takes typing, so a click must make the panel key.
        panel.becomesKeyOnlyIfNeeded = false
        panel.collectionBehavior = [.canJoinAllSpaces, .stationary, .ignoresCycle, .fullScreenAuxiliary]
        panel.delegate = self

        let config = WKWebViewConfiguration()
        config.userContentController.add(self, name: "relay")
        web = TransparentWebView(frame: .zero, configuration: config)
        web.setValue(false, forKey: "drawsBackground")
        web.underPageBackgroundColor = .clear
        web.navigationDelegate = self
        web.translatesAutoresizingMaskIntoConstraints = false

        // The page and the drag strip share one container, laid over the glass.
        holder = NSView()
        holder.translatesAutoresizingMaskIntoConstraints = false
        holder.addSubview(web)
        strip = DragStrip()
        strip.translatesAutoresizingMaskIntoConstraints = false
        strip.onMoved = { [weak self] in self?.savePosition() }
        strip.menuProvider = { [weak self] in self?.makeMenu() ?? NSMenu() }
        holder.addSubview(strip)
        NSLayoutConstraint.activate([
            web.leadingAnchor.constraint(equalTo: holder.leadingAnchor),
            web.trailingAnchor.constraint(equalTo: holder.trailingAnchor),
            web.topAnchor.constraint(equalTo: holder.topAnchor),
            web.bottomAnchor.constraint(equalTo: holder.bottomAnchor),
            strip.leadingAnchor.constraint(equalTo: holder.leadingAnchor),
            // Only the title: the mode switch on the right must stay clickable.
            strip.widthAnchor.constraint(equalToConstant: 165),
            strip.topAnchor.constraint(equalTo: holder.topAnchor),
            strip.heightAnchor.constraint(equalToConstant: dragStripHeight),
        ])

        let root = NSView()
        root.wantsLayer = true
        root.layer?.cornerRadius = cornerRadius
        root.layer?.masksToBounds = true
        root.addSubview(holder)
        NSLayoutConstraint.activate([
            holder.leadingAnchor.constraint(equalTo: root.leadingAnchor),
            holder.trailingAnchor.constraint(equalTo: root.trailingAnchor),
            holder.topAnchor.constraint(equalTo: root.topAnchor),
            holder.bottomAnchor.constraint(equalTo: root.bottomAnchor),
        ])
        panel.contentView = root
        applyGlassStyle()
        applyLevel()
        panel.orderFrontRegardless()
    }

    // Just over the wallpaper: under the desktop icons and every app window;
    // "on top" floats over them. Finder's desktop layer sits over the low
    // level and takes the clicks, so while the pointer is over the window it
    // rises just above the icons (still under app windows), and sinks back
    // when the pointer leaves.
    var hovered = false

    func applyLevel() {
        guard let panel = panel else { return }
        if onTop {
            panel.level = .floating
        } else if hovered {
            panel.level = NSWindow.Level(rawValue: Int(CGWindowLevelForKey(.desktopIconWindow)) + 1)
        } else {
            panel.level = NSWindow.Level(rawValue: Int(CGWindowLevelForKey(.desktopWindow)) + 1)
        }
        statusItem?.menu = makeMenu()
    }

    // Mouse-moved monitors need no Accessibility permission (only key events do).
    func watchPointer() {
        let check: () -> Void = { [weak self] in
            guard let self = self, let panel = self.panel else { return }
            let inside = panel.frame.contains(NSEvent.mouseLocation)
            if inside != self.hovered {
                self.hovered = inside
                // Keep the raised level for the whole drag, until the button is up.
                if !inside && NSEvent.pressedMouseButtons != 0 { self.hovered = true; return }
                self.applyLevel()
            }
        }
        NSEvent.addGlobalMonitorForEvents(matching: [.mouseMoved, .leftMouseDragged, .leftMouseUp]) { _ in check() }
        NSEvent.addLocalMonitorForEvents(matching: [.mouseMoved, .leftMouseDragged, .leftMouseUp]) { e in check(); return e }
    }

    func applyGlassStyle() {
        guard let root = panel?.contentView else { return }
        glassView?.removeFromSuperview()
        glassView = nil
        if !clearGlass {
            let glass: NSView
            if #available(macOS 26.0, *) {
                let g = NSGlassEffectView()
                g.cornerRadius = cornerRadius
                glass = g
            } else {
                let fx = NSVisualEffectView()
                fx.material = .hudWindow
                fx.blendingMode = .behindWindow
                fx.state = .active
                glass = fx
            }
            glass.frame = root.bounds
            glass.autoresizingMask = [.width, .height]
            root.addSubview(glass, positioned: .below, relativeTo: holder)
            glassView = glass
        }
        // A bare pane has no body for a shadow to fall from; system widgets cast none.
        panel.hasShadow = !clearGlass
        applyPageStyle()
        statusItem?.menu = makeMenu()
    }

    func applyPageStyle() {
        web?.evaluateJavaScript("document.documentElement.classList.toggle('pane', \(clearGlass))", completionHandler: nil)
    }

    func savePosition() {
        let f = panel.frame
        defaults.set(NSStringFromPoint(NSPoint(x: f.minX, y: f.maxY)), forKey: "topLeft")
    }

    func windowDidMove(_ notification: Notification) { savePosition() }

    // The page reports its own height; grow or shrink downwards from the top edge.
    func fit(height: CGFloat) {
        let h = max(60, min(height, 1400))
        var f = panel.frame
        if abs(f.height - h) < 1 { return }
        let top = f.maxY
        f.size.height = h
        f.origin.y = top - h
        panel.setFrame(f, display: true, animate: false)
    }

    // MARK: web

    func load() {
        web.load(URLRequest(url: serverURL, cachePolicy: .reloadIgnoringLocalCacheData, timeoutInterval: 5))
    }

    // The server may still be starting at login: keep knocking.
    func retrySoon() {
        DispatchQueue.main.asyncAfter(deadline: .now() + 2) { [weak self] in self?.load() }
    }

    func webView(_ webView: WKWebView, didFailProvisionalNavigation navigation: WKNavigation!, withError error: Error) {
        retrySoon()
    }

    func webView(_ webView: WKWebView, didFail navigation: WKNavigation!, withError error: Error) {
        retrySoon()
    }

    func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) { applyPageStyle() }

    func webViewWebContentProcessDidTerminate(_ webView: WKWebView) { load() }

    func userContentController(_ controller: WKUserContentController, didReceive message: WKScriptMessage) {
        guard let body = message.body as? [String: Any], let type = body["type"] as? String else { return }
        if type == "size", let h = body["height"] as? Double {
            fit(height: CGFloat(h))
        }
    }

    // MARK: menu

    func buildStatusItem() {
        statusItem = NSStatusBar.system.statusItem(withLength: NSStatusItem.squareLength)
        if let button = statusItem.button {
            let img = NSImage(systemSymbolName: "arrow.triangle.swap", accessibilityDescription: "Rainbow Relay")
            img?.isTemplate = true
            button.image = img
        }
        statusItem.menu = makeMenu()
    }

    func makeMenu() -> NSMenu {
        let m = NSMenu()
        let top = NSMenuItem(title: "Keep on top", action: #selector(toggleTop), keyEquivalent: "")
        top.state = onTop ? .on : .off
        top.target = self
        m.addItem(top)
        let clear = NSMenuItem(title: "Clear glass", action: #selector(toggleGlass), keyEquivalent: "")
        clear.state = clearGlass ? .on : .off
        clear.target = self
        m.addItem(clear)
        let show = NSMenuItem(title: "Show window", action: #selector(showWidget), keyEquivalent: "")
        show.target = self
        m.addItem(show)
        let reload = NSMenuItem(title: "Reload", action: #selector(reloadPage), keyEquivalent: "r")
        reload.target = self
        m.addItem(reload)
        let data = NSMenuItem(title: "Open the contexts folder", action: #selector(openData), keyEquivalent: "")
        data.target = self
        m.addItem(data)
        let reset = NSMenuItem(title: "Back to the top-right corner", action: #selector(resetPosition), keyEquivalent: "")
        reset.target = self
        m.addItem(reset)
        m.addItem(.separator())
        let quit = NSMenuItem(title: "Quit", action: #selector(quit), keyEquivalent: "q")
        quit.target = self
        m.addItem(quit)
        return m
    }

    @objc func toggleTop() { onTop.toggle() }
    @objc func toggleGlass() { clearGlass.toggle() }
    @objc func showWidget() { panel.orderFrontRegardless() }
    @objc func reloadPage() { load() }
    @objc func openData() { NSWorkspace.shared.open(URL(fileURLWithPath: NSHomeDirectory() + "/.rainbow-relay")) }
    @objc func resetPosition() {
        let screen = NSScreen.main?.visibleFrame ?? .zero
        var f = panel.frame
        f.origin = NSPoint(x: screen.maxX - f.width - 24, y: screen.maxY - f.height - 24)
        panel.setFrame(f, display: true)
        savePosition()
        panel.orderFrontRegardless()
    }
    @objc func quit() { NSApp.terminate(nil) }
}

let app = NSApplication.shared
app.setActivationPolicy(.accessory)
let delegate = AppDelegate()
app.delegate = delegate
app.run()
