import Foundation

/// A count that survives a restart.
public final class Counter: ObservableObject {
    @Published public private(set) var value: Int
    private let store: UserDefaults

    public init(store: UserDefaults) {
        self.store = store
        value = store.integer(forKey: "count")
    }

    public func add() { set(value + 1) }

    public func reset() { set(0) }

    private func set(_ new: Int) {
        value = new
        store.set(new, forKey: "count")
    }
}
