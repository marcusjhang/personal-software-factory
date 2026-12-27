import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parents[1]))
import tally


class TallyTest(unittest.TestCase):
    def test_counts_words(self):
        self.assertEqual(tally.tally("b a B"), [("b", 2), ("a", 1)])

    def test_missing_file(self):
        self.assertEqual(tally.main(["/no/such/file"]), 1)
