// The Claude desktop app as one more window for Rainbow Relay.
//
// The app is Electron: no AppleScript, no debug port (its fuses are off), so it
// is driven through the Accessibility API. This window app does it, because
// macOS grants Accessibility to a bundle, and the server (python3 under launchd)
// cannot get it cleanly.
//
// Every 2 s the agent reads the app's window and POSTs a report to the server
// (/api/app/report); the reply may carry a command to type a prompt, which is
// done and acknowledged on the next report.
//
//   typing   AXSelectedText into the composer; ProseMirror often ignores it, so
//            the fallback pastes through the clipboard (restored afterwards)
//            with Cmd+V sent to the app - that needs the app in front for a moment
//   sending  AXPress on "Send message" / "Start task"
//   busy     the sidebar row of the open chat reads "Running <title>"
//   answer   static text of the last "Message N of M" group, toolbars skipped
//
// Only windows in the current Space are visible to Accessibility. When the app
// sits in another Space, the agent brings it forward only to type.

import Cocoa

final class ClaudeAppAgent {
    let bundleID = "com.anthropic.claudefordesktop"
    let server: URL
    var timer: Timer?
    var pendingAck: [String: Any]?
    var busyCmd = false

    init(server: URL) { self.server = server }

    func start() {
        // Ask once; the system dialog sends the user to Privacy & Security.
        let opts = [kAXTrustedCheckOptionPrompt.takeUnretainedValue() as String: true] as CFDictionary
        _ = AXIsProcessTrustedWithOptions(opts)
        timer = Timer.scheduledTimer(withTimeInterval: 2, repeats: true) { [weak self] _ in self?.tick() }
    }

    // MARK: Accessibility helpers

    func attr(_ e: AXUIElement, _ a: String) -> AnyObject? {
        var v: AnyObject?
        AXUIElementCopyAttributeValue(e, a as CFString, &v)
        return v
    }
    func role(_ e: AXUIElement) -> String { attr(e, "AXRole") as? String ?? "" }
    func label(_ e: AXUIElement) -> String {
        (attr(e, "AXDescription") as? String).flatMap { $0.isEmpty ? nil : $0 } ?? (attr(e, "AXTitle") as? String) ?? ""
    }
    func children(_ e: AXUIElement) -> [AXUIElement] { (attr(e, "AXChildren") as? [AXUIElement]) ?? [] }

    func find(_ e: AXUIElement, depth: Int = 0, _ pred: (AXUIElement) -> Bool) -> AXUIElement? {
        if pred(e) { return e }
        if depth > 70 { return nil }
        for c in children(e) { if let r = find(c, depth: depth + 1, pred) { return r } }
        return nil
    }
    func all(_ e: AXUIElement, depth: Int = 0, _ pred: (AXUIElement) -> Bool, into out: inout [AXUIElement]) {
        if pred(e) { out.append(e) }
        if depth > 70 { return }
        for c in children(e) { all(c, depth: depth + 1, pred, into: &out) }
    }

    func appElement() -> (NSRunningApplication, AXUIElement)? {
        guard let app = NSRunningApplication.runningApplications(withBundleIdentifier: bundleID).first else { return nil }
        let el = AXUIElementCreateApplication(app.processIdentifier)
        // Electron builds its accessibility tree only when asked.
        AXUIElementSetAttributeValue(el, "AXManualAccessibility" as CFString, kCFBooleanTrue)
        return (app, el)
    }

    func mainWindow(_ el: AXUIElement) -> AXUIElement? {
        let wins = (attr(el, "AXWindows") as? [AXUIElement]) ?? []
        // The chat window holds the composer; skip settings and other small windows.
        return wins.first { find($0) { role($0) == "AXTextArea" } != nil } ?? wins.first
    }

    // MARK: reading

    func snapshot() -> [String: Any] {
        var r: [String: Any] = ["trusted": AXIsProcessTrusted(), "running": false, "visible": false]
        guard let (_, el) = appElement() else { return r }
        r["running"] = true
        guard AXIsProcessTrusted(), let win = mainWindow(el) else { return r }
        r["visible"] = true
        r["busy"] = find(win) { self.role($0) == "AXButton" && self.label($0).hasPrefix("Running ") } != nil
        if let t = find(win, { self.role($0) == "AXButton" && self.label($0).hasSuffix(", rename session") }) {
            r["title"] = String(label(t).dropLast(", rename session".count))
        }
        var msgs: [AXUIElement] = []
        all(win, { self.role($0) == "AXGroup" && self.label($0).range(of: #"^Message \d+ of \d+$"#, options: .regularExpression) != nil }, into: &msgs)
        r["count"] = msgs.count
        if let last = msgs.last {
            var heading = ""
            if let h = find(last, { self.role($0) == "AXHeading" }) { heading = label(h) }
            r["lastFrom"] = heading.hasPrefix("You said") ? "user" : "claude"
            r["answer"] = text(of: last)
        }
        return r
    }

    func text(of e: AXUIElement) -> String {
        // Inline runs (bold, code) are separate static texts under one block
        // element; runs of the same block are glued, blocks go on new lines.
        var parts: [String] = []
        var lastBlock: AXUIElement?
        func walk(_ x: AXUIElement, _ d: Int, _ block: AXUIElement) {
            let ro = role(x)
            if ro == "AXToolbar" || d > 60 { return }
            if ro == "AXStaticText", let v = attr(x, "AXValue") as? String, !v.isEmpty,
               !v.hasPrefix("Claude responded:"), !v.hasPrefix("You said:") {
                if let lb = lastBlock, CFEqual(lb, block), !parts.isEmpty {
                    parts[parts.count - 1] += v
                } else {
                    parts.append(v)
                }
                lastBlock = block
            }
            let inline = ro == "AXStaticText" || ro == "AXLink"
            for c in children(x) { walk(c, d + 1, inline ? block : x) }
        }
        walk(e, 0, e)
        return parts.joined(separator: "\n")
    }

    // MARK: typing

    func send(_ text: String) -> String? {
        guard AXIsProcessTrusted() else { return "Rainbow Relay has no Accessibility permission" }
        guard let (app, el) = appElement() else { return "Claude app is not running" }
        let front = NSWorkspace.shared.frontmostApplication
        var win = mainWindow(el)
        if win == nil || NSWorkspace.shared.frontmostApplication?.bundleIdentifier != bundleID {
            // activate() from a background app is ignored since macOS 14; open
            // goes through Launch Services and also switches to the app's Space.
            bringForward(bundleID)
            for _ in 0..<80 where win == nil || NSWorkspace.shared.frontmostApplication?.bundleIdentifier != bundleID {
                Thread.sleep(forTimeInterval: 0.1)
                win = mainWindow(el)
            }
        }
        guard let w = win, let box = find(w, { self.role($0) == "AXTextArea" }) else { return "no chat window in the Claude app" }
        AXUIElementSetAttributeValue(box, kAXFocusedAttribute as CFString, kCFBooleanTrue)
        let probe = String(text.prefix(12))
        if !((attr(box, "AXValue") as? String) ?? "").contains(probe) {
            let pb = NSPasteboard.general
            let saved = pb.string(forType: .string)
            pb.clearContents()
            pb.setString(text, forType: .string)
            let src = CGEventSource(stateID: .hidSystemState)
            for (key, down) in [(UInt16(0), true), (0, false), (9, true), (9, false)] {   // Cmd+A, Cmd+V
                if let e = CGEvent(keyboardEventSource: src, virtualKey: key, keyDown: down) {
                    e.flags = .maskCommand
                    e.postToPid(app.processIdentifier)
                }
                Thread.sleep(forTimeInterval: 0.05)
            }
            Thread.sleep(forTimeInterval: 0.4)
            if let s = saved { pb.clearContents(); pb.setString(s, forType: .string) }
        }
        guard ((attr(box, "AXValue") as? String) ?? "").contains(probe) else { return "could not put the text into the composer" }
        var button: AXUIElement?
        for _ in 0..<20 {
            button = find(w) { self.role($0) == "AXButton" && (self.label($0) == "Start task" || self.label($0).hasPrefix("Send")) }
            if button != nil { break }
            Thread.sleep(forTimeInterval: 0.1)
        }
        guard let b = button else { return "no Send button" }
        AXUIElementPerformAction(b, kAXPressAction as CFString)
        if let f = front?.bundleIdentifier, f != bundleID {
            Thread.sleep(forTimeInterval: 0.3)
            bringForward(f)
        }
        return nil
    }

    func bringForward(_ id: String) {
        let p = Process()
        p.executableURL = URL(fileURLWithPath: "/usr/bin/open")
        p.arguments = ["-b", id]
        try? p.run()
        p.waitUntilExit()
    }

    // The app lives on its own desktop and Accessibility only sees the current
    // one. While an answer is awaited the server asks for a peek: switch to the
    // app's desktop, read it, switch straight back.
    func peek() {
        guard !busyCmd, AXIsProcessTrusted(), let (_, el) = appElement() else { return }
        let front = NSWorkspace.shared.frontmostApplication?.bundleIdentifier
        busyCmd = true
        bringForward(bundleID)
        for _ in 0..<80 where mainWindow(el) == nil { Thread.sleep(forTimeInterval: 0.1) }
        Thread.sleep(forTimeInterval: 0.2)
        let snap = snapshot()
        if let f = front, f != bundleID { bringForward(f) }
        busyCmd = false
        post(snap)
    }

    func post(_ body: [String: Any]) {
        var req = URLRequest(url: server.appendingPathComponent("api/app/report"))
        req.httpMethod = "POST"
        req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        req.httpBody = try? JSONSerialization.data(withJSONObject: body)
        req.timeoutInterval = 4
        URLSession.shared.dataTask(with: req).resume()
    }

    // MARK: server

    func tick() {
        if busyCmd { return }
        var body = snapshot()
        if let ack = pendingAck { body["ack"] = ack; pendingAck = nil }
        var req = URLRequest(url: server.appendingPathComponent("api/app/report"))
        req.httpMethod = "POST"
        req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        req.httpBody = try? JSONSerialization.data(withJSONObject: body)
        req.timeoutInterval = 4
        URLSession.shared.dataTask(with: req) { [weak self] data, _, _ in
            guard let self = self, let data = data,
                  let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else { return }
            if obj["peek"] as? Bool == true {
                DispatchQueue.main.async { self.peek() }
                return
            }
            guard let cmd = obj["command"] as? [String: Any], let id = cmd["id"] as? String,
                  let text = cmd["text"] as? String else { return }
            DispatchQueue.main.async {
                self.busyCmd = true
                let err = self.send(text)
                self.busyCmd = false
                self.pendingAck = ["id": id, "ok": err == nil, "error": err ?? ""]
                self.tick()
            }
        }.resume()
    }
}
