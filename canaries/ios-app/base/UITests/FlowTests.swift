import XCTest

final class FlowTests: XCTestCase {
    func testAddThenReopen() {
        let app = XCUIApplication()
        app.launch()
        app.buttons["Add"].tap()
        XCTAssertTrue(app.staticTexts["count"].label.hasPrefix("1"))
        shoot("iphone-one")
        app.buttons["Add"].tap()
        app.terminate()
        app.launch()
        XCTAssertTrue(app.staticTexts["count"].label.hasPrefix("2"), "the count was not kept")
        shoot("iphone-reopened")
    }

    private func shoot(_ name: String) {
        let shot = XCTAttachment(screenshot: XCUIScreen.main.screenshot())
        shot.name = name
        shot.lifetime = .keepAlways
        add(shot)
    }
}
