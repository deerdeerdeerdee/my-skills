#!/usr/bin/env python3
"""Thin CLI launcher shim for media-forge v2.0 (`mf` / `media-forge`)."""

from __future__ import annotations

from media_forge_pkg.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
