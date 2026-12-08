// outvol - change the output volume even when the default output is a
// multi-output device, and show what changed in a HUD.
//
// macOS gives a multi-output device no volume of its own, so the media keys do
// nothing while one is selected. This adjusts each sub-device that has a
// volume control instead (virtual devices such as BlackHole are skipped so a
// recording keeps its level). With an ordinary device selected it adjusts that
// device, so the same keys work either way.
//
// Usage: outvol up|down|mute [--no-hud]

import AppKit
import CoreAudio

let step: Float32 = 1.0 / 16.0
let hudSeconds: TimeInterval = 1.2
let dismissNotification = Notification.Name("local.outvol.dismiss")

// MARK: - Core Audio

func address(_ selector: AudioObjectPropertySelector,
             _ scope: AudioObjectPropertyScope = kAudioObjectPropertyScopeGlobal,
             _ element: AudioObjectPropertyElement = kAudioObjectPropertyElementMain)
    -> AudioObjectPropertyAddress
{
    AudioObjectPropertyAddress(mSelector: selector, mScope: scope, mElement: element)
}

func get<T: BitwiseCopyable>(_ id: AudioObjectID, _ addr: AudioObjectPropertyAddress, _ initial: T) -> T? {
    var addr = addr
    var value = initial
    var size = UInt32(MemoryLayout<T>.size)
    guard AudioObjectHasProperty(id, &addr),
          AudioObjectGetPropertyData(id, &addr, 0, nil, &size, &value) == noErr
    else { return nil }
    return value
}

func set<T: BitwiseCopyable>(_ id: AudioObjectID, _ addr: AudioObjectPropertyAddress, _ value: T) -> Bool {
    var addr = addr
    var value = value
    return AudioObjectSetPropertyData(id, &addr, 0, nil, UInt32(MemoryLayout<T>.size), &value) == noErr
}

func isSettable(_ id: AudioObjectID, _ addr: AudioObjectPropertyAddress) -> Bool {
    var addr = addr
    var settable: DarwinBoolean = false
    guard AudioObjectHasProperty(id, &addr),
          AudioObjectIsPropertySettable(id, &addr, &settable) == noErr
    else { return false }
    return settable.boolValue
}

func deviceName(_ id: AudioObjectID) -> String {
    var addr = address(kAudioObjectPropertyName)
    var name: Unmanaged<CFString>?
    var size = UInt32(MemoryLayout<Unmanaged<CFString>?>.size)
    guard AudioObjectGetPropertyData(id, &addr, 0, nil, &size, &name) == noErr,
          let name else { return "(unknown)" }
    return name.takeRetainedValue() as String
}

func defaultOutput() -> AudioObjectID? {
    get(AudioObjectID(kAudioObjectSystemObject),
        address(kAudioHardwarePropertyDefaultOutputDevice), AudioObjectID(0))
}

func transport(_ id: AudioObjectID) -> UInt32 {
    get(id, address(kAudioDevicePropertyTransportType), UInt32(0)) ?? 0
}

func subDevices(_ aggregate: AudioObjectID) -> [AudioObjectID] {
    var addr = address(kAudioAggregateDevicePropertyActiveSubDeviceList)
    var size: UInt32 = 0
    guard AudioObjectGetPropertyDataSize(aggregate, &addr, 0, nil, &size) == noErr, size > 0
    else { return [] }
    var ids = [AudioObjectID](repeating: 0, count: Int(size) / MemoryLayout<AudioObjectID>.size)
    guard AudioObjectGetPropertyData(aggregate, &addr, 0, nil, &size, &ids) == noErr
    else { return [] }
    return ids
}

/// A device's output volume: the main element if it has one, otherwise the
/// first two channels (many Bluetooth and USB devices expose only those).
struct Volume {
    let device: AudioObjectID
    let elements: [AudioObjectPropertyElement]

    init?(_ device: AudioObjectID) {
        let candidates: [[AudioObjectPropertyElement]] = [[kAudioObjectPropertyElementMain], [1, 2], [1]]
        guard let found = candidates.first(where: { els in
            els.allSatisfy { isSettable(device, address(kAudioDevicePropertyVolumeScalar, kAudioDevicePropertyScopeOutput, $0)) }
        }) else { return nil }
        self.device = device
        self.elements = found
    }

    var scalar: Float32 {
        get {
            let values = elements.compactMap {
                get(device, address(kAudioDevicePropertyVolumeScalar, kAudioDevicePropertyScopeOutput, $0), Float32(0))
            }
            return values.isEmpty ? 0 : values.reduce(0, +) / Float32(values.count)
        }
        nonmutating set {
            let clamped = min(max(newValue, 0), 1)
            for el in elements {
                _ = set(device, address(kAudioDevicePropertyVolumeScalar, kAudioDevicePropertyScopeOutput, el), clamped)
            }
        }
    }

    private var muteAddress: AudioObjectPropertyAddress {
        address(kAudioDevicePropertyMute, kAudioDevicePropertyScopeOutput)
    }

    var canMute: Bool { isSettable(device, muteAddress) }

    var muted: Bool {
        get { (get(device, muteAddress, UInt32(0)) ?? 0) != 0 }
        nonmutating set { _ = set(device, muteAddress, UInt32(newValue ? 1 : 0)) }
    }
}

// MARK: - Action

enum Action: String { case up, down, mute }

struct Change {
    let name: String
    let before: Float32
    let after: Float32
    let mutedBefore: Bool
    let mutedAfter: Bool
}

struct Outcome {
    let route: String?      // the multi-output device the change went through, if any
    let changes: [Change]
    let problem: String?
}

func perform(_ action: Action) -> Outcome {
    guard let output = defaultOutput() else {
        return Outcome(route: nil, changes: [], problem: "出力デバイスが見つかりません")
    }

    var route: String? = nil
    var targets = [output]
    if transport(output) == kAudioDeviceTransportTypeAggregate {
        route = deviceName(output)
        targets = subDevices(output).filter { transport($0) != kAudioDeviceTransportTypeVirtual }
    }

    let volumes = targets.compactMap(Volume.init)
    guard !volumes.isEmpty else {
        return Outcome(route: route, changes: [],
                       problem: "\(route ?? deviceName(output)) には音量を変えられるデバイスがありません")
    }

    // Mute toggles as a group: if any target is audible, mute them all.
    let muteAll = volumes.contains { !$0.muted }

    let changes = volumes.map { v -> Change in
        let before = v.scalar
        let mutedBefore = v.canMute && v.muted
        switch action {
        case .up:
            if mutedBefore { v.muted = false }
            v.scalar = before + step
        case .down:
            v.scalar = before - step
        case .mute:
            if v.canMute { v.muted = muteAll }
        }
        return Change(name: deviceName(v.device), before: before, after: v.scalar,
                      mutedBefore: mutedBefore, mutedAfter: v.canMute && v.muted)
    }
    return Outcome(route: route, changes: changes, problem: nil)
}

// MARK: - HUD

func percent(_ v: Float32) -> String { "\(Int((v * 100).rounded()))%" }

func symbol(for c: Change) -> String {
    if c.mutedAfter || c.after == 0 { return "speaker.slash.fill" }
    if c.after < 1.0 / 3 { return "speaker.wave.1.fill" }
    if c.after < 2.0 / 3 { return "speaker.wave.2.fill" }
    return "speaker.wave.3.fill"
}

func label(_ text: String, size: CGFloat, weight: NSFont.Weight = .regular,
           color: NSColor = .labelColor) -> NSTextField {
    let field = NSTextField(labelWithString: text)
    field.font = .systemFont(ofSize: size, weight: weight)
    field.textColor = color
    field.lineBreakMode = .byTruncatingTail
    return field
}

/// One 16-segment bar. Segments that were lit before and still are use the
/// label color; segments this press added are the accent color; segments it
/// removed are drawn as faint outlines, so the size of the change is visible.
final class SegmentBar: NSView {
    let before: Int
    let after: Int
    let dimmed: Bool

    init(before: Float32, after: Float32, dimmed: Bool) {
        self.before = Int((before / step).rounded())
        self.after = Int((after / step).rounded())
        self.dimmed = dimmed
        super.init(frame: .zero)
    }

    required init?(coder: NSCoder) { fatalError() }

    override var intrinsicContentSize: NSSize { NSSize(width: 16 * 12 - 3, height: 8) }

    override func draw(_ dirtyRect: NSRect) {
        let w: CGFloat = 9, gap: CGFloat = 3
        for i in 0..<16 {
            let rect = NSRect(x: CGFloat(i) * (w + gap), y: 0, width: w, height: bounds.height)
            let path = NSBezierPath(roundedRect: rect, xRadius: 2, yRadius: 2)
            let lit = i < after
            let added = lit && i >= before
            let removed = !lit && i < before
            let base: NSColor = dimmed ? .tertiaryLabelColor : .labelColor
            if added {
                NSColor.controlAccentColor.setFill(); path.fill()
            } else if lit {
                base.setFill(); path.fill()
            } else if removed {
                NSColor.labelColor.withAlphaComponent(0.5).setStroke()
                path.lineWidth = 1; path.stroke()
            } else {
                NSColor.labelColor.withAlphaComponent(0.12).setFill(); path.fill()
            }
        }
    }
}

func row(for c: Change) -> NSView {
    let icon = NSImageView(image: NSImage(systemSymbolName: symbol(for: c), accessibilityDescription: nil)!)
    icon.symbolConfiguration = .init(pointSize: 18, weight: .medium)
    icon.contentTintColor = c.mutedAfter ? .secondaryLabelColor : .labelColor
    icon.setContentHuggingPriority(.required, for: .horizontal)
    icon.widthAnchor.constraint(equalToConstant: 26).isActive = true

    let name = label(c.name, size: 12, weight: .semibold)

    var detail: String
    if c.mutedAfter != c.mutedBefore {
        detail = c.mutedAfter ? "ミュート" : "ミュート解除  \(percent(c.after))"
    } else if c.mutedAfter {
        detail = "ミュート中"
    } else if c.before == c.after {
        detail = "\(percent(c.after))（\(c.after >= 1 ? "最大" : "最小")）"
    } else {
        detail = "\(percent(c.before)) → \(percent(c.after))"
    }
    let value = label(detail, size: 12, color: .secondaryLabelColor)
    value.font = .monospacedDigitSystemFont(ofSize: 12, weight: .regular)

    let header = NSStackView(views: [name, value])
    header.distribution = .fill
    header.spacing = 8
    name.setContentCompressionResistancePriority(.defaultLow, for: .horizontal)
    value.setContentHuggingPriority(.required, for: .horizontal)

    let bar = SegmentBar(before: c.before, after: c.after, dimmed: c.mutedAfter)
    let text = NSStackView(views: [header, bar])
    text.orientation = .vertical
    text.alignment = .leading
    text.spacing = 6
    header.widthAnchor.constraint(equalTo: bar.widthAnchor).isActive = true

    let row = NSStackView(views: [icon, text])
    row.spacing = 10
    row.alignment = .centerY
    return row
}

func showHUD(_ outcome: Outcome) {
    let app = NSApplication.shared
    app.setActivationPolicy(.accessory)

    var views: [NSView] = []
    if let route = outcome.route {
        views.append(label("\(route) 経由", size: 11, color: .secondaryLabelColor))
    }
    if let problem = outcome.problem {
        views.append(label(problem, size: 12, weight: .semibold))
    }
    views += outcome.changes.map(row)

    let stack = NSStackView(views: views)
    stack.orientation = .vertical
    stack.alignment = .leading
    stack.spacing = 10
    stack.edgeInsets = NSEdgeInsets(top: 14, left: 16, bottom: 14, right: 16)

    let effect = NSVisualEffectView()
    effect.material = .hudWindow
    effect.state = .active
    effect.blendingMode = .behindWindow
    effect.wantsLayer = true
    effect.layer?.cornerRadius = 14
    effect.layer?.masksToBounds = true
    stack.translatesAutoresizingMaskIntoConstraints = false
    effect.addSubview(stack)
    NSLayoutConstraint.activate([
        stack.leadingAnchor.constraint(equalTo: effect.leadingAnchor),
        stack.trailingAnchor.constraint(equalTo: effect.trailingAnchor),
        stack.topAnchor.constraint(equalTo: effect.topAnchor),
        stack.bottomAnchor.constraint(equalTo: effect.bottomAnchor),
    ])

    let panel = NSPanel(contentRect: .zero, styleMask: [.borderless, .nonactivatingPanel],
                        backing: .buffered, defer: false)
    panel.isOpaque = false
    panel.backgroundColor = .clear
    panel.hasShadow = true
    panel.level = .statusBar
    panel.ignoresMouseEvents = true
    panel.collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary, .stationary]
    panel.contentView = effect
    effect.layoutSubtreeIfNeeded()
    panel.setContentSize(effect.fittingSize)

    let screen = NSScreen.screens.first { NSMouseInRect(NSEvent.mouseLocation, $0.frame, false) }
        ?? NSScreen.main!
    let area = screen.visibleFrame
    panel.setFrameTopLeftPoint(NSPoint(x: area.maxX - panel.frame.width - 12, y: area.maxY - 12))
    panel.orderFrontRegardless()

    // A newer press replaces this HUD instead of stacking on top of it.
    let me = ProcessInfo.processInfo.processIdentifier
    DistributedNotificationCenter.default().addObserver(
        forName: dismissNotification, object: nil, queue: .main
    ) { note in
        if note.object as? String != String(me) { exit(0) }
    }

    DispatchQueue.main.asyncAfter(deadline: .now() + hudSeconds) {
        NSAnimationContext.runAnimationGroup({ ctx in
            ctx.duration = 0.25
            panel.animator().alphaValue = 0
        }, completionHandler: { exit(0) })
    }
    app.run()
}

// MARK: - Main

let args = Array(CommandLine.arguments.dropFirst())
guard let action = args.first.flatMap(Action.init(rawValue:)) else {
    FileHandle.standardError.write("usage: outvol up|down|mute [--no-hud]\n".data(using: .utf8)!)
    exit(2)
}

DistributedNotificationCenter.default().postNotificationName(
    dismissNotification, object: String(ProcessInfo.processInfo.processIdentifier),
    userInfo: nil, deliverImmediately: true)

let outcome = perform(action)
for c in outcome.changes {
    print("\(c.name)\t\(percent(c.before))\t\(percent(c.after))\tmuted=\(c.mutedAfter)")
}
if let problem = outcome.problem {
    FileHandle.standardError.write("\(problem)\n".data(using: .utf8)!)
}
if !args.contains("--no-hud") { showHUD(outcome) }
exit(outcome.problem == nil ? 0 : 1)
