"""Allow `python -m myhand` for background web and MCP daemons."""

from __future__ import annotations

import sys

from .cli import main

if __name__ == "__main__":
    sys.exit(main())
