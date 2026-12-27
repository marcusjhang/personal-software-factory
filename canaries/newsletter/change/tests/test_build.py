import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parents[1]))
from build import render

ITEM = {"title": "A & B", "url": "https://news.test/?a=1&b=2", "summary": "<i>x</i>"}


class BuildTest(unittest.TestCase):
    def test_escapes(self):
        self.assertIn("A &amp; B", render([ITEM]))
        self.assertNotIn("<i>", render([ITEM]))

    def test_empty_issue(self):
        self.assertIn("Nothing worth", render([]))

    def test_a_link_appears_once(self):
        out = render([ITEM, {**ITEM, "title": "Again"}])
        self.assertEqual(out.count("<h2>"), 1)
        self.assertNotIn("Again", out)
