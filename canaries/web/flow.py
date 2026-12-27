"""Add two notes in a real browser at phone and desktop width. Usage: flow.py <repo> <evidence folder>"""
import os
import socket
import subprocess
import sys
import time
import urllib.request

from playwright.sync_api import sync_playwright

repo, out = sys.argv[1:]
with sync_playwright() as p:
    browser = p.chromium.launch()
    for surface, width in (("phone", 390), ("desktop", 1280)):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            url = f"http://127.0.0.1:{s.getsockname()[1]}"
        server = subprocess.Popen(["node", "server.mjs"], cwd=repo, env={**os.environ, "PORT": url.rsplit(":", 1)[1]})
        try:
            for _ in range(100):
                try:
                    urllib.request.urlopen(url)
                    break
                except OSError:
                    time.sleep(0.05)
            page = browser.new_page(viewport={"width": width, "height": 800})
            page.goto(url)
            assert "No notes yet" in page.content() and "Notes (0)" in page.content()
            for text in ("milk", "<b>eggs</b> 🥚"):
                page.get_by_label("New note").fill(text)
                page.get_by_role("button", name="Add").click()
            assert page.locator("li").all_inner_texts() == ["milk", "<b>eggs</b> 🥚"]
            assert page.locator("h1").inner_text() == "Notes (2)"
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            page.screenshot(path=f"{out}/{surface}-add-notes.png")
        finally:
            server.kill()
print("web flow ok")
