import XCTest
@testable import Tally

final class LabelTests: XCTestCase {
    func testManyCups() { XCTAssertTrue(label(12).hasPrefix("12")) }
    func testNoneAndOne() {
        XCTAssertEqual(label(0), "0 cups")
        XCTAssertEqual(label(1), "1 cup")
    }
}
