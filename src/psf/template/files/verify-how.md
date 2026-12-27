=== web
## 2. Run it
Start the app the way `README.md` says, on a free port, with a throwaway copy of its data. Drive it in a real browser
(Playwright works without adding it to the repo: `uv run --with playwright python <script>`, or `npx playwright`). Go
through each flow at phone width (390) and desktop width (1280). Watch the console and failed requests. Look at every
screenshot: text cut off, overlap, sideways scrolling, unreadable contrast.
=== mac-app
## 2. Run it
Build and open the real app, not only its tests, with throwaway settings and data. Drive it as a user would (UI tests,
`osascript`, or by hand). Capture its window with `screencapture -x -o -l <window id> app-<flow>.png`. Look at every screenshot. Quit and
reopen it, and check that what should be kept is kept. Try light and dark mode when the change is visible.
=== ios-app
## 2. Run it
Install the app on a simulator (`xcrun simctl`), with a fresh install and, when stored data changed, an update over the old
version. Drive it with a UI test or by hand. Capture with `xcrun simctl io <device> screenshot iphone-<flow>.png`. Look at
every screenshot. Kill and reopen the app. Try the largest text size when the change is visible.
=== python
## 2. Run it
Run the real command or service from a clean folder, as `README.md` says, with throwaway data. Do not import its functions
as a stand-in. Save each command with its full output and exit code. Look at what it wrote to disk or sent back.
=== newsletter
## 2. Run it
Produce a complete issue from sample sources with the real command. Never send it. Open the HTML at 600 and 390 width and
capture both. Read it as a subscriber: every link goes where its text says, nothing is repeated, missing or cut, the
dates and counts are right, and the plain-text version (if any) says the same.
=== library
## 2. Run it
Use the package from a small separate project, installed the way `README.md` says, through its public API only. Save each
script with its output.
