"""Entry point for the self-contained Windows CLI bundled in the desktop installer."""

from __future__ import annotations

import sys
from pathlib import Path

if not getattr(sys, "frozen", False):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from myhand.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
