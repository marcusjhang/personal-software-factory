"""Count words in a file. Usage: tally.py <file>"""
import sys
from collections import Counter
from pathlib import Path


def tally(text: str) -> list:
    return sorted(Counter(text.lower().split()).items(), key=lambda p: (-p[1], p[0]))


def main(argv: list) -> int:
    if len(argv) != 1:
        print(__doc__, file=sys.stderr)
        return 2
    path = Path(argv[0])
    if not path.is_file():
        print(f"no such file: {path}", file=sys.stderr)
        return 1
    rows = tally(path.read_text(encoding="utf-8"))
    if not rows:
        print("no words", file=sys.stderr)
    for word, count in rows:
        print(f"{count}\t{word}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
