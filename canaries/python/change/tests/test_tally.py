import contextlib
import io
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parents[1]))
import tally


class TallyTest(unittest.TestCase):
    def test_counts_words(self):
        self.assertEqual(tally.tally("b a B"), [("b", 2), ("a", 1)])

    def test_missing_file(self):
        self.assertEqual(tally.main(["/no/such/file"]), 1)

    def test_says_when_a_file_has_no_words(self):
        with tempfile.NamedTemporaryFile() as f, contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(tally.main([f.name]), 0)
        self.assertEqual(err.getvalue(), "no words\n")
