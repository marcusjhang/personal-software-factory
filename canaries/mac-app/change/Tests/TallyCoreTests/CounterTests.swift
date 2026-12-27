import XCTest
@testable import TallyCore

final class CounterTests: XCTestCase {
    let suite = "tally-tests-\(UUID().uuidString)"
    override func tearDown() { UserDefaults().removePersistentDomain(forName: suite) }

    func testCountSurvivesARestart() {
        let store = UserDefaults(suiteName: suite)!
        Counter(store: store).add()
        XCTAssertEqual(Counter(store: store).value, 1)
    }

    func testResetIsKeptAfterARestart() {
        let store = UserDefaults(suiteName: suite)!
        let counter = Counter(store: store)
        counter.add()
        counter.reset()
        XCTAssertEqual(counter.value, 0)
        XCTAssertEqual(Counter(store: store).value, 0)
    }
}
