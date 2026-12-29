"""Bring the documents and charts up to date with `docs/benchmarks/results.json`.

Run `python -m meridian.benchmarks` in the root of the repository.
"""

import sys
from pathlib import Path

from meridian.benchmarks._pages import render


def main() -> int:
    try:
        files = render(Path())
    except (OSError, ValueError) as error:
        print(error, file=sys.stderr)
        return 1
    for path, content in files.items():
        if not path.exists() or path.read_text(encoding="utf-8") != content:
            path.write_text(content, encoding="utf-8")
            print(f"wrote {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
