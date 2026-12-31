// Netpoke.app: the menu bar icon and the window. Everything else is the Python app next to it,
// which this program starts and talks to in JSON lines (see netpoke/gui/macshell.py).
//
// Netpoke              start, with a window
// Netpoke --background start without a window (at sign-in)
// Netpoke --restore    no UI: put back a proxy setting that a power cut left behind
//
// Built by build-app.sh with -parse-as-library, Swift 5 mode, for macOS 12 and later.
import AppKit
import WebKit

// Turning off can take a while: Python waits up to 660 s for its runs to put everything back, because one
// may be asking for an administrator's password. Normally it takes a second or two.
let quitLimit: TimeInterval = 670

/// Runs on the main thread. Not DispatchQueue.main: that queue stands still while one of its blocks
/// waits in a nested loop (an alert, or macOS waiting for us to quit). A run loop does not.
func onMain(_ work: @escaping @MainActor @Sendable () -> Void) {
    RunLoop.main.perform(inModes: [.common]) {
        MainActor.assumeIsolated { work() }
    }
    CFRunLoopWakeUp(CFRunLoopGetMain())
}

func after(_ seconds: TimeInterval, _ work: @escaping @MainActor @Sendable () -> Void) {
    DispatchQueue.global().asyncAfter(deadline: .now() + seconds) { onMain(work) }
}

// MARK: - files

enum Files {
    static var resources: URL {
        return Bundle.main.resourceURL ?? Bundle.main.bundleURL.appendingPathComponent("Contents/Resources")
    }

    /// The Python for the processor this copy runs on (under Rosetta: the Intel one).
    static var python: URL {
        #if arch(arm64)
        return resources.appendingPathComponent("python-arm64/bin/python3")
        #else
        return resources.appendingPathComponent("python-x86_64/bin/python3")
        #endif
    }

    static var log: URL {
        return FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent("Library/Logs/Netpoke/app.log")
    }

    /// Opens app.log for appending; a large one is set aside first.
    static func openLog() -> FileHandle? {
        let fm = FileManager.default
        let folder = log.deletingLastPathComponent()
        try? fm.createDirectory(at: folder, withIntermediateDirectories: true)
        let size = (try? fm.attributesOfItem(atPath: log.path))?[.size] as? NSNumber
        if let size = size, size.intValue > 1_000_000 {
            let old = folder.appendingPathComponent("app.old.log")
            try? fm.removeItem(at: old)
            try? fm.moveItem(at: log, to: old)
        }
        let fd = open(log.path, O_WRONLY | O_CREAT | O_APPEND | O_CLOEXEC, 0o600)
        return fd < 0 ? nil : FileHandle(fileDescriptor: fd, closeOnDealloc: true)
    }

    static func pythonProcess(_ arguments: [String], log: FileHandle?) -> Process {
        let p = Process()
        p.executableURL = python
        // -I: the user's own Python settings and packages must not leak into the app.
        p.arguments = ["-I", "-m"] + arguments
        p.currentDirectoryURL = URL(fileURLWithPath: "/")
        p.standardError = log ?? FileHandle.nullDevice
        return p
    }

    /// `netpoke off`: puts the Mac's proxy setting back if a run left it behind.
    /// `stop`: also ends a run that is still going (after a crash of the app).
    static func restoreProcess(stop: Bool = false) -> Process {
        let log = openLog()
        let p = pythonProcess(["netpoke", "off"] + (stop ? ["--stop"] : []), log: log)
        p.standardInput = FileHandle.nullDevice
        p.standardOutput = log ?? FileHandle.nullDevice
        return p
    }
}

// MARK: - the Python side

/// The running Python app: JSON lines out through its stdin, in through its stdout, stderr to app.log.
final class PythonApp: @unchecked Sendable {
    private let process: Process
    private let input = Pipe()
    private let output = Pipe()
    private let writer = DispatchQueue(label: "netpoke.python.stdin")
    private var logStart: UInt64 = 0

    /// `onLine` gets each line, `onEOF` the end of stdout, `onExit` the exit code: all on the main thread.
    init(arguments: [String], onLine: @escaping @MainActor @Sendable (Data) -> Void,
         onEOF: @escaping @MainActor @Sendable () -> Void,
         onExit: @escaping @MainActor @Sendable (Int32) -> Void) throws {
        let log = Files.openLog()
        if let log = log {
            log.write(Data("--- \(Date()) Netpoke starts\n".utf8))
            logStart = log.seekToEndOfFile()
        }
        process = Files.pythonProcess(arguments, log: log)
        process.standardInput = input
        process.standardOutput = output
        process.terminationHandler = { p in
            let code = p.terminationReason == .uncaughtSignal ? -p.terminationStatus : p.terminationStatus
            onMain { onExit(code) }
        }
        try process.run()

        let out = output
        let reader = Thread {
            var pending = Data()
            var buffer = [UInt8](repeating: 0, count: 65536)
            let fd = out.fileHandleForReading.fileDescriptor
            while true {
                let n = read(fd, &buffer, buffer.count)
                if n < 0 && errno == EINTR { continue }
                if n <= 0 { break }
                pending.append(contentsOf: buffer[0..<n])
                while let end = pending.firstIndex(of: 10) {
                    let line = Data(pending[pending.startIndex..<end])
                    pending = Data(pending[pending.index(after: end)...])
                    if !line.isEmpty { onMain { onLine(line) } }
                }
            }
            onMain { onEOF() }
        }
        reader.name = "netpoke.python.stdout"
        reader.start()
    }

    var running: Bool { return process.isRunning }

    func send(_ message: [String: Any]) {
        guard var data = try? JSONSerialization.data(withJSONObject: message) else { return }
        data.append(10)
        let line = data
        writer.async {
            let fd = self.input.fileHandleForWriting.fileDescriptor
            line.withUnsafeBytes { (raw: UnsafeRawBufferPointer) in
                guard let base = raw.baseAddress else { return }
                var done = 0
                while done < raw.count {
                    let n = write(fd, base + done, raw.count - done)
                    if n < 0 && errno == EINTR { continue }
                    if n <= 0 { return }                // Python is gone: its exit is reported separately
                    done += n
                }
            }
        }
    }

    /// The end of what this run wrote to app.log.
    func errorTail() -> String {
        guard let file = try? FileHandle(forReadingFrom: Files.log) else { return "" }
        defer { try? file.close() }
        let end = file.seekToEndOfFile()
        let start = end < logStart ? 0 : logStart       // the log was replaced meanwhile
        file.seek(toFileOffset: max(start, end > 6000 ? end - 6000 : 0))
        return String(decoding: file.readDataToEndOfFile(), as: UTF8.self)
            .trimmingCharacters(in: .whitespacesAndNewlines)
    }
}

// MARK: - the menu bar icon

/// The logo as a template image (macOS colours it): a filled tile when on, an outline when off.
/// Coordinates are those of netpoke/gui/static/icon.svg.
func statusImage(on: Bool) -> NSImage {
    let size = NSSize(width: 18, height: 18)
    let image = NSImage(size: size, flipped: true) { rect in
        guard let cg = NSGraphicsContext.current?.cgContext else { return false }
        cg.scaleBy(x: rect.width / 64, y: rect.height / 64)
        cg.beginTransparencyLayer(auxiliaryInfo: nil)   // so cutting out does not touch the menu bar
        let tile = CGRect(x: 2, y: 2, width: 60, height: 60)
        cg.setFillColor(CGColor(gray: 0, alpha: 1))
        cg.setStrokeColor(CGColor(gray: 0, alpha: 1))
        if on {
            cg.addPath(CGPath(roundedRect: tile, cornerWidth: 14, cornerHeight: 14, transform: nil))
            cg.fillPath()
            cg.setBlendMode(.destinationOut)
        } else {
            cg.setLineWidth(4)
            cg.addPath(CGPath(roundedRect: tile, cornerWidth: 14, cornerHeight: 14, transform: nil))
            cg.strokePath()
        }
        cg.setFillColor(CGColor(gray: 0, alpha: 0.5))
        cg.addPath(CGPath(roundedRect: CGRect(x: 28, y: 32, width: 8, height: 20),
                          cornerWidth: 3, cornerHeight: 3, transform: nil))
        cg.fillPath()
        cg.setFillColor(CGColor(gray: 0, alpha: 1))
        cg.setLineWidth(6)
        cg.setLineCap(.round)
        cg.move(to: CGPoint(x: 14, y: 44))
        cg.addCurve(to: CGPoint(x: 50, y: 44), control1: CGPoint(x: 14, y: 20), control2: CGPoint(x: 50, y: 20))
        cg.strokePath()
        cg.fillEllipse(in: CGRect(x: 44, y: 38, width: 12, height: 12))
        cg.endTransparencyLayer()
        return true
    }
    image.isTemplate = true
    image.accessibilityDescription = on ? "Netpoke is on" : "Netpoke is off"
    return image
}

// MARK: - the app

@MainActor
final class Shell: NSObject, NSApplicationDelegate, NSWindowDelegate, NSMenuDelegate,
                   WKNavigationDelegate, WKUIDelegate, WKScriptMessageHandler {
    private var python: PythonApp?
    private var pythonEnded = false
    private var quitting = false                // the user, macOS or Python asked for the end
    private var awaitingReply = false           // macOS waits for our answer to "may I quit you?"

    private var statusItem: NSStatusItem?
    private let toggleItem = NSMenuItem(title: "Turn on", action: #selector(Shell.toggle), keyEquivalent: "")
    private var popover: NSPopover?

    private var window: NSWindow?
    private var webView: WKWebView?
    private var windowID = 0
    private var frameName = ""
    private var page: URL?
    private var panel: NSOpenPanel?

    // MARK: start and end

    func applicationDidFinishLaunching(_ notification: Notification) {
        makeMainMenu()
        if runsFromTemporaryPlace() {
            alert("Move Netpoke to Applications first",
                  "Drag Netpoke to the Applications folder, then open it from there.")
            pythonEnded = true
            NSApp.terminate(nil)
            return
        }
        makeStatusItem()
        var arguments = ["netpoke.gui", "--shell"]
        if CommandLine.arguments.contains("--background") { arguments.append("--background") }
        do {
            python = try PythonApp(arguments: arguments,
                                   onLine: { [weak self] line in self?.received(line) },
                                   onEOF: { [weak self] in self?.pythonClosedOutput() },
                                   onExit: { [weak self] code in self?.pythonExited(code) })
        } catch {
            pythonEnded = true
            alert("Netpoke can't start", "This copy of Netpoke is damaged. Download it again.\n\n"
                  + error.localizedDescription)
            NSApp.terminate(nil)
        }
    }

    /// On the disk image, or where macOS runs a downloaded app that was not moved yet.
    private func runsFromTemporaryPlace() -> Bool {
        let bundle = Bundle.main.bundleURL
        if bundle.path.contains("/AppTranslocation/") { return true }
        let values = try? bundle.resourceValues(forKeys: [.volumeIsReadOnlyKey])
        return values?.volumeIsReadOnly ?? false
    }

    func applicationShouldTerminate(_ sender: NSApplication) -> NSApplication.TerminateReply {
        guard !pythonEnded, let python = python else { return .terminateNow }
        if !awaitingReply {
            awaitingReply = true
            quitting = true
            closeWindow()
            statusItem?.button?.toolTip = "Netpoke is turning off"
            python.send(["event": "menu", "item": "quit"])
            // Python also ends when we are gone (its stdin closes), and goes on cleaning up.
            after(quitLimit) { [weak self] in self?.replyToTerminate() }
        }
        return .terminateLater
    }

    private func replyToTerminate() {
        guard awaitingReply else { return }
        awaitingReply = false
        pythonEnded = true
        NSApp.reply(toApplicationShouldTerminate: true)
    }

    /// Ends the app from the run loop itself, never from inside a callback that others wait for.
    private func terminateSoon() {
        NSApp.perform(#selector(NSApplication.terminate(_:)), with: nil, afterDelay: 0,
                      inModes: [.common])
    }

    private func pythonClosedOutput() {
        // Normally its exit follows at once, and tells whether it crashed.
        after(5) { [weak self] in
            guard let self = self, !self.pythonEnded, !self.quitting else { return }
            self.quitting = true
            self.terminateSoon()
        }
    }

    private func pythonExited(_ code: Int32) {
        guard !pythonEnded else { return }
        pythonEnded = true
        if awaitingReply {
            awaitingReply = false
            NSApp.reply(toApplicationShouldTerminate: true)
            return
        }
        closeWindow()
        if code != 0 && !quitting {
            // The run may have gone down with it: make sure the Mac's proxy setting is not left behind.
            try? Files.restoreProcess(stop: true).run()
            showCrash(code)
        }
        terminateSoon()
    }

    private func showCrash(_ code: Int32) {
        let tail = python?.errorTail() ?? ""
        let box = NSAlert()
        box.alertStyle = .critical
        box.messageText = "Netpoke stopped because of an error"
        box.informativeText = "Open Netpoke again to go on. The details are in \(Files.log.path) (code \(code))."
        box.addButton(withTitle: "Close")
        box.addButton(withTitle: "Show Details File")
        if !tail.isEmpty {
            let scroll = NSScrollView(frame: NSRect(x: 0, y: 0, width: 440, height: 150))
            let text = NSTextView(frame: scroll.bounds)
            text.isEditable = false
            text.font = NSFont.monospacedSystemFont(ofSize: 11, weight: .regular)
            text.string = tail
            text.autoresizingMask = [.width]
            text.isVerticallyResizable = true
            scroll.hasVerticalScroller = true
            scroll.borderType = .bezelBorder
            scroll.documentView = text
            text.scrollToEndOfDocument(nil)
            box.accessoryView = scroll
        }
        NSApp.activate(ignoringOtherApps: true)
        if box.runModal() == .alertSecondButtonReturn {
            NSWorkspace.shared.activateFileViewerSelecting([Files.log])
        }
    }

    private func alert(_ title: String, _ text: String) {
        let box = NSAlert()
        box.messageText = title
        box.informativeText = text
        NSApp.activate(ignoringOtherApps: true)
        box.runModal()
    }

    /// Opened again while running (Finder, Dock, Spotlight).
    func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows flag: Bool) -> Bool {
        python?.send(["event": "reopen"])
        return false
    }

    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool {
        return false
    }

    func applicationSupportsSecureRestorableState(_ app: NSApplication) -> Bool {
        return true
    }

    // MARK: what Python says

    private func received(_ line: Data) {
        guard let message = (try? JSONSerialization.jsonObject(with: line)) as? [String: Any],
              let command = message["cmd"] as? String else {
            NSLog("Netpoke: not a command: %@", String(decoding: line.prefix(200), as: UTF8.self))
            return
        }
        let text = { (key: String) -> String in message[key] as? String ?? "" }
        let number = { (key: String) -> Int? in (message[key] as? NSNumber)?.intValue }
        switch command {
        case "open":
            guard !quitting else { return }
            openWindow(text("url"), width: number("width") ?? 480, height: number("height") ?? 680,
                       id: number("id") ?? 0)
        case "focus":
            showWindow()
        case "close":
            closeWindow()
        case "status":
            let on = message["on"] as? Bool ?? false
            toggleItem.title = message["toggle"] as? String ?? (on ? "Turn off" : "Turn on")
            statusItem?.button?.image = statusImage(on: on)
            statusItem?.button?.toolTip = text("tip")
        case "balloon":
            showBalloon(text("title"), text("text"))
        case "theme":
            // The title bar follows the theme chosen in the settings.
            let name: NSAppearance.Name? = ["dark": .darkAqua, "light": .aqua][text("value")]
            NSApp.appearance = name.flatMap { NSAppearance(named: $0) }
        case "choose":
            choose(number("id") ?? 0)
        case "quit":
            // Python is on its way out: its exit ends the app. If it hangs, the time limit does.
            quitting = true
            closeWindow()
            after(15) { [weak self] in
                guard let self = self, !self.pythonEnded else { return }
                self.terminateSoon()
            }
        default:
            NSLog("Netpoke: unknown command %@", command)
        }
    }

    // MARK: the window

    private func openWindow(_ address: String, width: Int, height: Int, id: Int) {
        guard let url = URL(string: address), url.scheme == "http", url.host == "127.0.0.1" else { return }
        closeWindow()
        let configuration = WKWebViewConfiguration()
        configuration.websiteDataStore = .nonPersistent()
        // A web view ignores these two calls of the page, so they are passed on to us.
        configuration.userContentController.addUserScript(WKUserScript(source: """
            window.resizeTo = (w, h) => window.webkit.messageHandlers.netpoke.postMessage({ width: w, height: h });
            window.close = () => window.webkit.messageHandlers.netpoke.postMessage({ close: true });
            """, injectionTime: .atDocumentStart, forMainFrameOnly: true))
        configuration.userContentController.add(self, name: "netpoke")

        let size = NSRect(x: 0, y: 0, width: width, height: height)
        let web = WKWebView(frame: size, configuration: configuration)
        web.navigationDelegate = self
        web.uiDelegate = self
        web.autoresizingMask = [.width, .height]
        web.allowsLinkPreview = false
        web.isHidden = true                     // until the page is there: no white flash in dark mode

        let new = NSWindow(contentRect: size, styleMask: [.titled, .closable, .miniaturizable, .resizable],
                           backing: .buffered, defer: false)
        new.title = "Netpoke"
        new.isReleasedWhenClosed = false
        new.isRestorable = false
        new.tabbingMode = .disallowed
        new.contentMinSize = NSSize(width: 420, height: 480)
        let content = NSView(frame: size)
        web.frame = content.bounds
        content.addSubview(web)
        new.contentView = content
        new.delegate = self
        // The narrow and the wide (developer) window each remember their own place and size.
        frameName = "Netpoke \(width)"
        if !new.setFrameUsingName(frameName) { new.center() }

        window = new
        webView = web
        windowID = id
        page = url
        web.load(URLRequest(url: url))
        showWindow()
    }

    private func showWindow() {
        guard let window = window else { return }
        NSApp.setActivationPolicy(.regular)
        if NSApp.isHidden { NSApp.unhide(nil) }
        if window.isMiniaturized { window.deminiaturize(nil) }
        window.makeKeyAndOrderFront(nil)
        window.orderFrontRegardless()
        NSApp.activate(ignoringOtherApps: true)
        // Right after the policy change macOS may still show the previous app's menus: ask once more.
        after(0.2) { [weak self] in
            guard let self = self, self.window === window, window.isVisible else { return }
            NSApp.activate(ignoringOtherApps: true)
        }
    }

    private func closeWindow() {
        if let panel = panel { panel.cancel(nil) }
        window?.close()                         // windowWillClose does the rest
    }

    func windowWillClose(_ notification: Notification) {
        guard let closing = notification.object as? NSWindow, closing === window else { return }
        closing.saveFrame(usingName: frameName)
        webView?.stopLoading()
        webView?.navigationDelegate = nil
        webView?.uiDelegate = nil
        webView?.configuration.userContentController.removeScriptMessageHandler(forName: "netpoke")
        webView?.removeFromSuperview()          // ends the page, and with it its questions to Python
        webView = nil
        window = nil
        page = nil
        python?.send(["event": "closed", "id": windowID])
        NSApp.setActivationPolicy(.accessory)
    }

    func userContentController(_ controller: WKUserContentController, didReceive message: WKScriptMessage) {
        guard let window = window, let body = message.body as? [String: Any] else { return }
        if body["close"] != nil {
            closeWindow()
        } else if let w = body["width"] as? NSNumber, let h = body["height"] as? NSNumber {
            window.saveFrame(usingName: frameName)
            frameName = "Netpoke \(w.intValue)"
            var frame = window.frame
            let size = window.frameRect(forContentRect: NSRect(x: 0, y: 0, width: w.doubleValue,
                                                               height: h.doubleValue)).size
            frame.origin.y = frame.maxY - size.height       // the title bar stays where it is
            frame.size = size
            if let screen = window.screen?.visibleFrame {
                frame.size.width = min(frame.width, screen.width)
                frame.size.height = min(frame.height, screen.height)
                frame.origin.x = max(screen.minX, min(frame.minX, screen.maxX - frame.width))
                frame.origin.y = max(screen.minY, min(frame.minY, screen.maxY - frame.height))
            }
            window.setFrame(frame, display: true, animate: true)
        }
    }

    // The async form: the one with a closure changed its type between Xcode versions, and a method
    // that does not match exactly is silently never called.
    func webView(_ webView: WKWebView, decidePolicyFor navigationAction: WKNavigationAction)
        async -> WKNavigationActionPolicy {
        guard let to = navigationAction.request.url, let page = page else { return .cancel }
        if to.absoluteString == "about:blank" { return .allow }         // our own message below
        return to.scheme == page.scheme && to.host == page.host && to.port == page.port ? .allow : .cancel
    }

    func webView(_ webView: WKWebView, createWebViewWith configuration: WKWebViewConfiguration,
                 for navigationAction: WKNavigationAction, windowFeatures: WKWindowFeatures) -> WKWebView? {
        return nil
    }

    func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {
        webView.isHidden = false
        window?.makeFirstResponder(webView)
    }

    func webView(_ webView: WKWebView, didFailProvisionalNavigation navigation: WKNavigation!,
                 withError error: Error) {
        NSLog("Netpoke: the page did not load: %@", error.localizedDescription)
        webView.loadHTMLString("""
            <meta name="color-scheme" content="light dark">
            <p style="font: 15px -apple-system; margin: 40px">Netpoke couldn't show its window.
            Close it and open it again from the menu bar icon.</p>
            """, baseURL: nil)
    }

    /// The page's own process ended: Python opens a new window (the old address works only once).
    func webViewWebContentProcessDidTerminate(_ webView: WKWebView) {
        closeWindow()
        python?.send(["event": "reopen"])
    }

    // MARK: choosing an app

    private func choose(_ id: Int) {
        guard panel == nil else {
            python?.send(["event": "chosen", "id": id, "path": ""])
            return
        }
        let dialog = NSOpenPanel()
        dialog.message = "Choose an app"
        dialog.prompt = "Choose"
        dialog.canChooseFiles = true            // an .app counts as a file here
        dialog.canChooseDirectories = false
        dialog.allowsMultipleSelection = false
        dialog.directoryURL = URL(fileURLWithPath: "/Applications")
        panel = dialog
        let finished: (NSApplication.ModalResponse) -> Void = { [weak self] answer in
            guard let self = self else { return }
            self.panel = nil
            let path = answer == .OK ? dialog.url?.path ?? "" : ""
            self.python?.send(["event": "chosen", "id": id, "path": path])
        }
        if let window = window {
            dialog.beginSheetModal(for: window, completionHandler: finished)
        } else {
            NSApp.activate(ignoringOtherApps: true)
            dialog.begin(completionHandler: finished)
        }
    }

    // MARK: the menu bar icon

    private func makeStatusItem() {
        let item = NSStatusBar.system.statusItem(withLength: NSStatusItem.squareLength)
        item.button?.image = statusImage(on: false)
        item.button?.toolTip = "Netpoke is off"
        let menu = NSMenu()
        menu.delegate = self
        let open = NSMenuItem(title: "Open Netpoke", action: #selector(openFromMenu), keyEquivalent: "")
        let quit = NSMenuItem(title: "Quit", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "")
        open.target = self
        toggleItem.target = self
        quit.target = NSApp
        menu.addItem(open)
        menu.addItem(toggleItem)
        menu.addItem(NSMenuItem.separator())
        menu.addItem(quit)
        item.menu = menu
        statusItem = item
    }

    func menuWillOpen(_ menu: NSMenu) {
        popover?.close()
    }

    @objc private func openFromMenu() {
        python?.send(["event": "menu", "item": "open"])
    }

    @objc private func toggle() {
        python?.send(["event": "menu", "item": "toggle"])
    }

    @objc private func balloonClicked() {
        popover?.close()
        openFromMenu()
    }

    /// A small note under the icon. Unlike a notification it needs no permission.
    private func showBalloon(_ title: String, _ text: String) {
        guard !quitting, let button = statusItem?.button, button.window != nil else { return }
        popover?.close()
        let head = NSTextField(labelWithString: title)
        head.font = NSFont.boldSystemFont(ofSize: NSFont.systemFontSize)
        let body = NSTextField(wrappingLabelWithString: text)
        body.isSelectable = false
        body.preferredMaxLayoutWidth = 250
        // Without these the note takes the width of the shortest line it can make.
        head.setContentCompressionResistancePriority(.required, for: .horizontal)
        body.widthAnchor.constraint(equalToConstant: 250).isActive = true
        let stack = NSStackView(views: [head, body])
        stack.orientation = .vertical
        stack.alignment = .leading
        stack.spacing = 4
        stack.edgeInsets = NSEdgeInsets(top: 12, left: 14, bottom: 12, right: 14)
        stack.addGestureRecognizer(NSClickGestureRecognizer(target: self, action: #selector(balloonClicked)))
        stack.layoutSubtreeIfNeeded()
        let controller = NSViewController()
        controller.view = stack
        let new = NSPopover()
        new.behavior = .applicationDefined      // "transient" would vanish at once: another app is active
        new.contentViewController = controller
        new.contentSize = stack.fittingSize
        new.show(relativeTo: button.bounds, of: button, preferredEdge: .minY)
        popover = new
        after(10) { [weak self] in
            new.close()
            if self?.popover === new { self?.popover = nil }
        }
    }

    // MARK: the menus at the top of the screen (they also make Cmd-C, Cmd-V, Cmd-W... work)

    private func makeMainMenu() {
        let bar = NSMenu()
        func add(_ title: String, _ items: [NSMenuItem]) -> NSMenu {
            let menu = NSMenu(title: title)
            for item in items { menu.addItem(item) }
            let holder = NSMenuItem(title: title, action: nil, keyEquivalent: "")
            holder.submenu = menu
            bar.addItem(holder)
            return menu
        }
        func item(_ title: String, _ action: Selector, _ key: String = "",
                  _ modifiers: NSEvent.ModifierFlags = .command) -> NSMenuItem {
            let new = NSMenuItem(title: title, action: action, keyEquivalent: key)
            new.keyEquivalentModifierMask = modifiers
            return new
        }
        _ = add("Netpoke", [
            item("About Netpoke", #selector(NSApplication.orderFrontStandardAboutPanel(_:))),
            NSMenuItem.separator(),
            item("Hide Netpoke", #selector(NSApplication.hide(_:)), "h"),
            item("Hide Others", #selector(NSApplication.hideOtherApplications(_:)), "h", [.command, .option]),
            item("Show All", #selector(NSApplication.unhideAllApplications(_:))),
            NSMenuItem.separator(),
            item("Quit Netpoke", #selector(NSApplication.terminate(_:)), "q")])
        _ = add("File", [item("Close Window", #selector(NSWindow.performClose(_:)), "w")])
        _ = add("Edit", [
            item("Undo", Selector(("undo:")), "z"),
            item("Redo", Selector(("redo:")), "z", [.command, .shift]),
            NSMenuItem.separator(),
            item("Cut", #selector(NSText.cut(_:)), "x"),
            item("Copy", #selector(NSText.copy(_:)), "c"),
            item("Paste", #selector(NSText.paste(_:)), "v"),
            item("Select All", #selector(NSText.selectAll(_:)), "a")])
        NSApp.mainMenu = bar
        NSApp.windowsMenu = add("Window", [
            item("Minimize", #selector(NSWindow.performMiniaturize(_:)), "m"),
            item("Zoom", #selector(NSWindow.performZoom(_:)))])
    }
}

// MARK: - start

@main
enum Main {
    @MainActor static let shell = Shell()       // kept here: NSApplication does not keep its delegate

    @MainActor static func main() {
        signal(SIGPIPE, SIG_IGN)                // Python may be gone while we write to it
        if CommandLine.arguments.contains("--restore") {
            let p = Files.restoreProcess()
            do { try p.run() } catch { exit(1) }
            p.waitUntilExit()
            exit(p.terminationStatus)
        }
        // macOS must not slow Netpoke down because it has no window: other apps' traffic depends on it.
        let activity = ProcessInfo.processInfo.beginActivity(options: .userInitiatedAllowingIdleSystemSleep,
                                                             reason: "Netpoke")
        let app = NSApplication.shared
        app.delegate = shell
        app.setActivationPolicy(.accessory)
        app.disableRelaunchOnLogin()            // only our own sign-in entry starts it, once
        app.run()
        ProcessInfo.processInfo.endActivity(activity)
    }
}
