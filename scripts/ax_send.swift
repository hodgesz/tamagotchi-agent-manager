// Sends your reviewed words into one Claude Code chat open in Cursor, as if you typed them, or refuses.
//
//   ax_send probe                       read only: lists every Claude "Message input" box in Cursor's windows
//   ax_send enter <bundle id>           presses Return only if that app is in front (the Codex app: its link already
//                                       put the words in the thread's box; its box is not readable from outside)
//   ax_send send <tab prefix> <text>    finds that chat's own input box, focuses it, pastes (the clipboard already
//                                       holds <text>), checks the box holds exactly <text>, then presses Return
//
// Prints one word and exits: "sent", or "refused: <why>" (nothing was typed after a refusal, or only the paste that
// was then found wrong, which is cleared again). Built from Codex's review on Dec 3: the old AppleScript accepted the
// chat's web page as the target and its Cmd+V went nowhere. Here only the textbox named "Message input" inside the
// tab whose label starts with <tab prefix> counts, and it must be unique, focused and empty before anything is typed.
import AppKit
import ApplicationServices
import Carbon

struct Refused: Error { let why: String }

func attr(_ e: AXUIElement, _ key: String) -> CFTypeRef? {
    var value: CFTypeRef?
    return AXUIElementCopyAttributeValue(e, key as CFString, &value) == .success ? value : nil
}
func text(_ e: AXUIElement, _ key: String) -> String? { attr(e, key) as? String }
func element(_ e: AXUIElement, _ key: String) -> AXUIElement? {
    guard let v = attr(e, key), CFGetTypeID(v) == AXUIElementGetTypeID() else { return nil }
    return (v as! AXUIElement)
}
func children(_ e: AXUIElement) -> [AXUIElement] { (attr(e, "AXChildren") as? [AXUIElement]) ?? [] }

struct Box { let element: AXUIElement; let tab: String }

/// Every "Message input" textbox inside a web area, with the nearest ancestor label (the chat tab's title).
func inputs(in root: AXUIElement) -> [Box] {
    var found: [Box] = []
    var stack: [(AXUIElement, String, Bool, Int)] = [(root, "", false, 0)]
    var visited = 0
    while let (e, label, inWeb, depth) = stack.popLast() {
        visited += 1
        if visited > 40000 || depth > 80 { break }
        let role = text(e, "AXRole") ?? ""
        let desc = text(e, "AXDescription") ?? ""
        let title = text(e, "AXTitle") ?? ""
        let web = inWeb || role == "AXWebArea"
        if web && (role == "AXTextArea" || role == "AXTextField") && (desc == "Message input" || title == "Message input") {
            found.append(Box(element: e, tab: label))
            continue
        }
        // The label to remember: the closest non-empty description above the box that is not the box itself.
        let next = (!desc.isEmpty && desc != "Message input") ? desc : label
        for child in children(e) { stack.append((child, next, web, depth + 1)) }
    }
    return found
}

func cursor() throws -> (pid_t, AXUIElement) {
    guard let app = NSWorkspace.shared.runningApplications.first(where: { $0.bundleIdentifier == "com.todesktop.230313mzl4w4u92" || $0.localizedName == "Cursor" }) else {
        throw Refused(why: "Cursor is not running")
    }
    return (app.processIdentifier, AXUIElementCreateApplication(app.processIdentifier))
}

func windows(_ app: AXUIElement) -> [AXUIElement] { (attr(app, "AXWindows") as? [AXUIElement]) ?? [] }

func key(_ code: CGKeyCode, command: Bool = false, option: Bool = false, noText: Bool = false) {
    let src = CGEventSource(stateID: .hidSystemState)
    let down = CGEvent(keyboardEventSource: src, virtualKey: code, keyDown: true)
    let up = CGEvent(keyboardEventSource: src, virtualKey: code, keyDown: false)
    // Always exactly these modifiers, never whatever the source carries: a Return that picked up Option made a new
    // line in Codex instead of sending (Dec 3).
    let flags: CGEventFlags = command ? .maskCommand : option ? .maskAlternate : []
    down?.flags = flags
    up?.flags = flags
    if noText {  // the shortcut only: no character, whatever the keyboard layout (Option+L is "@" on German)
        down?.keyboardSetUnicodeString(stringLength: 0, unicodeString: nil)
        up?.keyboardSetUnicodeString(stringLength: 0, unicodeString: nil)
    }
    down?.post(tap: .cghidEventTap)
    up?.post(tap: .cghidEventTap)
}

/// The box holds nothing you typed. An empty composer reports its grey hint ("⌘ Esc to focus or unfocus Claude",
/// "Queue another message…") as its value (Dec 3: taken for a draft), so the hint counts as empty.
/// The hints come from the extension's own composer (webview/index.js, Claude Code 2.1.335). Since Dec 16 it reads
/// "Ask Claude. ⌘ Esc to focus or unfocus Claude", 44 characters, which the old 40 limit took for a draft.
let hints: Set<String> = ["Listening…", "Queue another message…", "Reply to Claude", "Ask Claude to edit",
                          "Ask Claude to plan", "Ask Claude to edit…"]
func isEmpty(_ box: AXUIElement) -> Bool {
    let value = normalized(text(box, "AXValue") ?? "")
    if value.isEmpty || hints.contains(value) { return true }
    if value.hasSuffix(" to focus or unfocus Claude") || value.hasSuffix(" to attach selected text") { return value.count < 60 }
    if let hint = text(box, "AXPlaceholderValue"), !hint.isEmpty, value == normalized(hint) { return true }
    return false
}

/// What a key with Option types on the keyboard layout in use now ("@" for Option+L on German, "¬" on US English),
/// and whether it is a dead key (an accent that waits for the next letter).
func typedWithOption(_ code: UInt16) -> (text: String, dead: Bool)? {
    guard let source = TISCopyCurrentKeyboardLayoutInputSource()?.takeRetainedValue(),
          let raw = TISGetInputSourceProperty(source, kTISPropertyUnicodeKeyLayoutData) else { return nil }
    let data = Unmanaged<CFData>.fromOpaque(raw).takeUnretainedValue() as Data
    var dead: UInt32 = 0
    var length = 0
    var chars = [UniChar](repeating: 0, count: 8)
    let status = data.withUnsafeBytes { bytes -> OSStatus in
        guard let layout = bytes.bindMemory(to: UCKeyboardLayout.self).baseAddress else { return -1 }
        return UCKeyTranslate(layout, code, UInt16(kUCKeyActionDown), UInt32((optionKey >> 8) & 0xFF),
                              UInt32(LMGetKbdType()), 0, &dead, chars.count, &length, &chars)
    }
    guard status == noErr else { return nil }
    return (String(utf16CodeUnits: chars, count: length), dead != 0)
}

func point(_ e: AXUIElement, _ key: String) -> CGPoint? {
    guard let v = attr(e, key), CFGetTypeID(v) == AXValueGetTypeID() else { return nil }
    var p = CGPoint.zero
    return AXValueGetValue(v as! AXValue, .cgPoint, &p) ? p : nil
}
func size(_ e: AXUIElement, _ key: String) -> CGSize? {
    guard let v = attr(e, key), CFGetTypeID(v) == AXValueGetTypeID() else { return nil }
    var s = CGSize.zero
    return AXValueGetValue(v as! AXValue, .cgSize, &s) ? s : nil
}

/// One left click in the Codex app's message box: bottom center of its front window, then the pointer goes back.
func clickCodexBox() throws {
    guard let app = NSWorkspace.shared.runningApplications.first(where: { $0.bundleIdentifier == "com.openai.codex" }) else {
        throw Refused(why: "the Codex app is not running")
    }
    let ax = AXUIElementCreateApplication(app.processIdentifier)
    guard let window = element(ax, "AXFocusedWindow") ?? element(ax, "AXMainWindow"),
          let origin = point(window, "AXPosition"), let extent = size(window, "AXSize"),
          extent.width > 400, extent.height > 300 else { throw Refused(why: "no Codex window") }
    // The box spans the conversation pane at the bottom; its first text line is about 90 points above the bottom
    // edge. The center of the pane (right of the sidebar, if shown) is inside it.
    let target = CGPoint(x: origin.x + extent.width * 0.62, y: origin.y + extent.height - 90)
    let back = CGEvent(source: nil)?.location ?? target
    let src = CGEventSource(stateID: .hidSystemState)
    for type in [CGEventType.leftMouseDown, .leftMouseUp] {
        let e = CGEvent(mouseEventSource: src, mouseType: type, mouseCursorPosition: target, mouseButton: .left)
        e?.flags = []
        e?.post(tap: .cghidEventTap)
        Thread.sleep(forTimeInterval: 0.05)
    }
    CGEvent(mouseEventSource: src, mouseType: .mouseMoved, mouseCursorPosition: back, mouseButton: .left)?.post(tap: .cghidEventTap)
}

func normalized(_ s: String) -> String {
    s.replacingOccurrences(of: "\r\n", with: "\n").replacingOccurrences(of: "\r", with: "\n")
        .trimmingCharacters(in: .whitespacesAndNewlines)
}

func wait(_ seconds: Double, until test: () -> Bool) -> Bool {
    let end = Date().addingTimeInterval(seconds)
    repeat {
        if test() { return true }
        Thread.sleep(forTimeInterval: 0.05)
    } while Date() < end
    return test()
}

func probe() throws {
    let (_, app) = try cursor()
    var n = 0
    for w in windows(app) {
        for box in inputs(in: w) {
            n += 1
            let value = text(box.element, "AXValue")
            print("\(n). tab=\"\(box.tab)\" role=\(text(box.element, "AXRole") ?? "?") value=\(value == nil ? "unreadable" : "\(value!.count) chars") placeholder=\"\(text(box.element, "AXPlaceholderValue") ?? "-")\" chars=\((attr(box.element, "AXNumberOfCharacters") as? Int).map(String.init) ?? "-") empty=\(isEmpty(box.element)) focused=\((attr(box.element, "AXFocused") as? Bool) ?? false)")
        }
    }
    if n == 0 { print("no Message input found (is a Claude Code chat open in Cursor?)") }
}

func send(prefix: String, words: String) throws {
    guard !prefix.isEmpty, !normalized(words).isEmpty else { throw Refused(why: "no chat name or no words") }
    let (pid, app) = try cursor()
    // The tab label Cursor shows ("Review the login fl…") must be the start of the chat's full title, using
    // every character it shows, not only the first 14 (Codex review, Dec 3).
    func matching() -> [Box] {
        // Only the window in front: a chat with the same name in another window is not the one just opened.
        guard NSWorkspace.shared.frontmostApplication?.processIdentifier == pid,
              let window = element(app, "AXFocusedWindow") else { return [] }
        return inputs(in: window).filter { box in
            var label = box.tab.trimmingCharacters(in: .whitespaces)
            while label.hasSuffix("…") || label.hasSuffix(".") { label.removeLast() }
            label = label.trimmingCharacters(in: .whitespaces)
            return !label.isEmpty && prefix.hasPrefix(label) && label.count >= min(prefix.count, 12)
        }
    }
    // Opening a chat that was not open yet takes a few seconds: Cursor comes to the front and the chat loads its box
    // (Dec 16: one look at 1.5 s missed it). Nothing is typed until then.
    var matches = matching()
    let end = Date().addingTimeInterval(8)
    while matches.isEmpty && Date() < end {
        Thread.sleep(forTimeInterval: 0.3)
        matches = matching()
    }
    guard NSWorkspace.shared.frontmostApplication?.processIdentifier == pid else { throw Refused(why: "Cursor is not in front") }
    guard matches.count == 1 else { throw Refused(why: matches.isEmpty ? "that chat's input box is not on screen" : "\(matches.count) chats match that name") }
    let box = matches[0].element
    guard let before = text(box, "AXValue") else { throw Refused(why: "the input box cannot be read") }
    guard isEmpty(box) else { throw Refused(why: "the input box already has a draft") }
    AXUIElementSetAttributeValue(box, "AXFocused" as CFString, kCFBooleanTrue)
    guard wait(2, until: { element(app, "AXFocusedUIElement").map { CFEqual($0, box) } ?? false }) else {
        throw Refused(why: "could not put the cursor in the input box")
    }
    guard NSWorkspace.shared.frontmostApplication?.processIdentifier == pid else { throw Refused(why: "Cursor lost the front") }
    key(9, command: true)  // Cmd+V: the clipboard holds the words
    guard wait(3, until: { normalized(text(box, "AXValue") ?? "") == normalized(words) }) else {
        // Something else landed in the box: leave it as it was, do not send.
        if !isEmpty(box), normalized(text(box, "AXValue") ?? "") != normalized(words) {
            AXUIElementSetAttributeValue(box, "AXValue" as CFString, "" as CFString)
        }
        throw Refused(why: "the words did not show up in the input box")
    }
    // Last look before Return: still in front, still that box, still exactly the words.
    guard NSWorkspace.shared.frontmostApplication?.processIdentifier == pid,
          element(app, "AXFocusedUIElement").map({ CFEqual($0, box) }) ?? false,
          normalized(text(box, "AXValue") ?? "") == normalized(words) else {
        throw Refused(why: "the focus moved before sending")
    }
    key(36)  // Return
    print("sent")
}

let args = CommandLine.arguments
do {
    guard AXIsProcessTrusted() else { throw Refused(why: "no Accessibility permission") }
    switch args.count > 1 ? args[1] : "" {
    case "probe": try probe()
    case "send" where args.count == 4: try send(prefix: args[2], words: args[3])
    case "enter" where args.count == 3 || args.count == 4:
        guard NSWorkspace.shared.frontmostApplication?.bundleIdentifier == args[2] else { throw Refused(why: "\(args[2]) is not in front") }
        if args.count == 4, args[2] == "com.openai.codex" {
            // The Codex window's title is the thread's title: anything else on screen, no click and no Return
            // (Codex review, Dec 3: the click is at a computed point).
            guard let app = NSWorkspace.shared.runningApplications.first(where: { $0.bundleIdentifier == args[2] }),
                  let window = element(AXUIElementCreateApplication(app.processIdentifier), "AXFocusedWindow"),
                  let shown = text(window, "AXTitle"), !args[3].isEmpty,
                  shown.trimmingCharacters(in: .whitespaces).lowercased() == args[3].trimmingCharacters(in: .whitespaces).lowercased() else {
                throw Refused(why: "the Codex window shows another chat")
            }
        }
        if args[2] == "com.openai.codex" {
            // Codex's link fills the thread's box but does not put the cursor there, and its box is not readable from
            // outside. A shortcut for focus types a character on some keyboards (Option+L is "@" on German, Dec 3), so
            // instead: one click inside the box, which sits at the bottom center of its window, then the mouse goes back.
            try clickCodexBox()
            Thread.sleep(forTimeInterval: 0.4)
            guard NSWorkspace.shared.frontmostApplication?.bundleIdentifier == args[2] else { throw Refused(why: "the app lost the front") }
        }
        key(36)
        print("sent")
    default: throw Refused(why: "usage: ax_send probe | ax_send send <tab prefix> <text>")
    }
    exit(0)
} catch let r as Refused {
    print("refused: \(r.why)")
    exit(0)
} catch {
    print("refused: \(error)")
    exit(0)
}
