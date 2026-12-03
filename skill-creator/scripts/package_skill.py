#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.12"
# dependencies = []
# ///
"""Skill Packager - Validates SKILL.md (stdlib UTF-8) and packages a .skill archive."""

from __future__ import annotations

import fnmatch
import re
import sys
import zipfile
from pathlib import Path

EXCLUDE_DIRS = {"__pycache__", "node_modules", ".skill-evals"}
EXCLUDE_GLOBS = {"*.pyc"}
EXCLUDE_FILES = {".DS_Store"}
ROOT_EXCLUDE_DIRS = {"evals"}
ALLOWED_FM_KEYS = {"name", "description", "license", "allowed-tools", "metadata", "compatibility"}
KEBAB_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
SAFE_DESC_OPS_RE = re.compile(r"(?:->|<-|>=|<=)")


def parse_frontmatter(text: str) -> tuple[bool, dict[str, str], str]:
    """Parse YAML frontmatter with stdlib only (supports scalar and multiline > / | values)."""
    if not text.startswith("---"):
        return False, {}, "No YAML frontmatter found"
    match = re.match(r"^---\r?\n(.*?)\r?\n---(?:\r?\n|$)", text, re.DOTALL)
    if not match:
        return False, {}, "Invalid YAML frontmatter delimiters"

    data: dict[str, str] = {}
    current_key: str | None = None
    for raw_line in match.group(1).splitlines():
        if not raw_line.strip() or raw_line.lstrip().startswith("#"):
            continue
        kv = re.match(r"^([A-Za-z0-9_-]+):\s*(.*)$", raw_line)
        if kv:
            key, val = kv.group(1), kv.group(2).strip()
            if val in (">", "|", ">-", "|-"):
                data[key] = ""
                current_key = key
            else:
                if (val.startswith('"') and val.endswith('"')) or (val.startswith("'") and val.endswith("'")):
                    val = val[1:-1]
                data[key] = val
                current_key = key
        elif current_key and raw_line.startswith((" ", "\t")):
            sep = " " if data[current_key] else ""
            data[current_key] = f"{data[current_key]}{sep}{raw_line.strip()}"
        else:
            return False, {}, f"Malformed frontmatter line: {raw_line}"
    return True, data, "OK"


def validate_skill(skill_path: Path | str) -> tuple[bool, str]:
    """Validate skill folder structure and UTF-8 SKILL.md metadata."""
    skill_dir = Path(skill_path).resolve()
    skill_md = skill_dir / "SKILL.md"
    if not skill_md.is_file():
        return False, "SKILL.md not found"

    content = skill_md.read_text(encoding="utf-8")
    ok, fm, err = parse_frontmatter(content)
    if not ok:
        return False, err

    unexpected = set(fm.keys()) - ALLOWED_FM_KEYS
    if unexpected:
        return False, f"Unexpected frontmatter key(s): {', '.join(sorted(unexpected))}"

    name = fm.get("name", "").strip()
    if not name:
        return False, "Missing 'name' in frontmatter"
    if len(name) > 64 or not KEBAB_RE.match(name):
        return False, f"Invalid kebab-case skill name: '{name}'"
    if name != skill_dir.name:
        return False, f"Frontmatter name '{name}' != directory '{skill_dir.name}'"

    desc = fm.get("description", "").strip()
    if len(desc) < 20:
        return False, "Description must be >= 20 characters"
    if len(desc) > 1024:
        return False, f"Description is too long ({len(desc)} characters). Maximum is 1024."
    desc_no_ops = SAFE_DESC_OPS_RE.sub("", desc)
    if "<" in desc_no_ops or ">" in desc_no_ops:
        return False, "Description cannot contain raw angle brackets or XML tags (< or >)"

    compat = fm.get("compatibility", "").strip()
    if len(compat) > 500:
        return False, f"Compatibility is too long ({len(compat)} characters). Maximum is 500."

    return True, "Skill is valid!"


def should_exclude(rel_path: Path) -> bool:
    """Check whether a path inside the skill folder should be skipped during packaging."""
    parts = rel_path.parts
    if any(part in EXCLUDE_DIRS or part.endswith("-workspace") for part in parts):
        return True
    if len(parts) > 1 and parts[1] in ROOT_EXCLUDE_DIRS:
        return True
    name = rel_path.name
    if name in EXCLUDE_FILES:
        return True
    return any(fnmatch.fnmatch(name, pat) for pat in EXCLUDE_GLOBS)


def package_skill(skill_path: Path | str, output_dir: Path | str | None = None) -> Path | None:
    """Validate and package a skill directory into a .skill zip archive."""
    skill_dir = Path(skill_path).resolve()
    if not skill_dir.is_dir():
        print(f"Error: Skill directory not found: {skill_dir}", file=sys.stderr)
        return None

    valid, message = validate_skill(skill_dir)
    if not valid:
        print(f"Validation failed: {message}", file=sys.stderr)
        return None

    out_dir = Path(output_dir).resolve() if output_dir else Path.cwd()
    out_dir.mkdir(parents=True, exist_ok=True)
    archive_path = out_dir / f"{skill_dir.name}.skill"

    with zipfile.ZipFile(archive_path, "w", zipfile.ZIP_DEFLATED) as zipf:
        for file_path in sorted(skill_dir.rglob("*")):
            if not file_path.is_file():
                continue
            arcname = file_path.relative_to(skill_dir.parent)
            if should_exclude(arcname):
                continue
            zipf.write(file_path, arcname.as_posix())

    print(f"Packaged: {archive_path}")
    return archive_path


def main() -> None:
    if len(sys.argv) < 2 or len(sys.argv) > 3:
        print("Usage: uv run package_skill.py <skill-dir> [output-dir]", file=sys.stderr)
        sys.exit(1)

    skill_path = sys.argv[1]
    output_dir = sys.argv[2] if len(sys.argv) == 3 else None
    result = package_skill(skill_path, output_dir)
    sys.exit(0 if result else 1)


if __name__ == "__main__":
    main()
