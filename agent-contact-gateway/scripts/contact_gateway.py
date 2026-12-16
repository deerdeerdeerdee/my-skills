# /// script
# requires-python = ">=3.12"
# dependencies = ["pyyaml>=6.0.2"]
# ///
"""Zero-install PEP 723 runner for agent-contact-gateway."""
from __future__ import annotations

from pathlib import Path
import sys

SRC_DIR = Path(__file__).resolve().parent.parent / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from contact_gateway.cli import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
