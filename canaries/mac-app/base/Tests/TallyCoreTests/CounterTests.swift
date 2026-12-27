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
}
