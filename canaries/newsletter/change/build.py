"""Build one issue. Usage: build.py <items.json> <issue.html>"""
import html
import json
import sys
from pathlib import Path


def render(items: list) -> str:
    seen = {i["url"]: i for i in reversed(items)}          # the first mention of a link wins
    items = [i for i in items if seen[i["url"]] is i]
    rows = "".join(f'<h2><a href="{html.escape(i["url"], quote=True)}">{html.escape(i["title"])}</a></h2>'
                   f'<p>{html.escape(i["summary"])}</p>' for i in items)
    return ('<!doctype html><meta name="viewport" content="width=device-width"><title>Weekly</title>'
            '<body style="font:16px Georgia;margin:auto;max-width:560px;padding:16px"><h1>Weekly</h1>'
            f'{rows or "<p>Nothing worth your time this week.</p>"}</body>')


if __name__ == "__main__":
    source, target = map(Path, sys.argv[1:])
    target.write_text(render(json.loads(source.read_text(encoding="utf-8"))), encoding="utf-8")
