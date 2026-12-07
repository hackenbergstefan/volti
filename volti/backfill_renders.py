"""Backfill cached SVG renders for scores already present in the database."""

import argparse
import os
from pathlib import Path

from .library import Library


def main() -> None:
    """Render scores missing cached SVG assets in the configured library."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--force",
        action="store_true",
        help="regenerate cached assets even for scores that already have them",
    )
    args = parser.parse_args()
    data_dir = os.environ.get("VOLTI_DATA", os.environ.get("SCROLLY_DATA", "/data"))
    count = Library(Path(data_dir) / "library.sqlite").backfill_renderings(force=args.force)
    print(f"{count} Partitur(en) mit Vorschaubild und Notenbild ergänzt.")


if __name__ == "__main__":
    main()
