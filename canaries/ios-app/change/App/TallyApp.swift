import SwiftUI

@main struct TallyApp: App {
    var body: some Scene { WindowGroup { CounterView() } }
}

struct CounterView: View {
    @AppStorage("count") private var count = 0
    var body: some View {
        VStack(spacing: 24) {
            Text(label(count)).font(.largeTitle).accessibilityIdentifier("count")
            Button("Add") { count += 1 }.buttonStyle(.borderedProminent)
        }
    }
}

func label(_ count: Int) -> String { count == 1 ? "1 cup" : "\(count) cups" }
