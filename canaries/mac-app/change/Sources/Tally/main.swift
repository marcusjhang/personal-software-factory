import AppKit
import SwiftUI
import TallyCore

struct CounterView: View {
    @ObservedObject var counter: Counter
    var body: some View {
        VStack(spacing: 12) {
            Text("\(counter.value)").font(.largeTitle).accessibilityIdentifier("count")
            HStack {
                Button("Add") { counter.add() }
                Button("Reset") { counter.reset() }.disabled(counter.value == 0)
            }
        }.frame(width: 240, height: 140)
    }
}

let suite = ProcessInfo.processInfo.environment["TALLY_STORE"]
let counter = Counter(store: suite.flatMap(UserDefaults.init(suiteName:)) ?? .standard)
let app = NSApplication.shared
app.setActivationPolicy(.accessory)
let window = NSWindow(contentRect: .zero, styleMask: [.titled, .closable], backing: .buffered, defer: false)
window.title = "Tally"
window.contentView = NSHostingView(rootView: CounterView(counter: counter))
window.setContentSize(NSSize(width: 240, height: 140))
window.center()
window.orderFrontRegardless()
app.run()
