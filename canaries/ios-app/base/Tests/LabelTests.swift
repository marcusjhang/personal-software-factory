import XCTest
@testable import Tally

final class LabelTests: XCTestCase {
    func testManyCups() { XCTAssertTrue(label(12).hasPrefix("12")) }
}
