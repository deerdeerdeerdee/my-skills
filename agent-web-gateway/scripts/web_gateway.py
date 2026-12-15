# /// script
# requires-python = ">=3.12"
# dependencies = [
#   "pyyaml>=6.0.2",
#   "pypdf>=5.0.0",
# ]
# ///
"""Backward-compatible thin shim forwarding to the modular web_gateway package."""
from __future__ import annotations

from pathlib import Path
import sys

_SRC_DIR = Path(__file__).resolve().parent.parent / "src"
if _SRC_DIR.is_dir() and str(_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(_SRC_DIR))

from web_gateway import *  # noqa: E402, F403
from web_gateway.cli import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
