"""Build an issue with the real command and read it at two widths. Usage: flow.py <repo> <evidence folder>"""
import json
import subprocess
import sys
from pathlib import Path

from playwright.sync_api import sync_playwright

repo, out = sys.argv[1:]
items = [{"title": f"Story {n} & more", "url": f"https://news.test/{n}", "summary": "What happened, in two lines. " * 3}
         for n in (1, 2, 1, 3)]
source, issue = Path(out, "items.json"), Path(out, "issue.html")
source.write_text(json.dumps(items))
subprocess.run([sys.executable, f"{repo}/build.py", source, issue], check=True)
with sync_playwright() as p:
    browser = p.chromium.launch()
    for width in (600, 390):
        page = browser.new_page(viewport={"width": width, "height": 800})
        page.goto(issue.as_uri())
        links = page.locator("h2 a").evaluate_all("a => a.map(x => [x.innerText, x.href])")
        assert links == [[f"Story {n} & more", f"https://news.test/{n}"] for n in (1, 2, 3)], links
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        page.screenshot(path=f"{out}/email-{width}.png", full_page=True)
print("newsletter flow ok")
