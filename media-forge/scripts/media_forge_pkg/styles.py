"""Two-tier lightweight Style Kit loader (global ~/.media-forge/styles + project .media-forge/styles), prompt compiler, and golden ref manager."""

from __future__ import annotations

import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from media_forge_pkg.config import ForgeConfig, _atomic_write_text
from media_forge_pkg.traits import ResolvedTraits

MAX_GOLDEN_REFS = 5

BUILTIN_STYLES: dict[str, dict[str, Any]] = {
    "clean-white-catalog": {
        "id": "clean-white-catalog",
        "name": "Clean Commercial White Catalog",
        "palette": ["#ffffff", "#f5f6f7", "#1a202c"],
        "lighting": "Even diffused commercial studio daylight on pure white #FFFFFF background, subtle contact shadow",
        "composition": "Centered hero product filling 65-75% of frame, sharp edge-to-edge focus, zero clutter",
        "forbidden": ["watermarks", "garbled text", "fabricated CE/UL/TUV badges", "third-party brand logos"],
        "critic_emphasis": "Pure white seamless background, accurate physical product geometry, crisp catalog clarity.",
    },
    "raw-workshop": {
        "id": "raw-workshop",
        "name": "Authentic Industrial Workshop Daylight",
        "palette": ["#e8e4dc", "#4a5568", "#1f2937"],
        "lighting": "Natural unpolished workshop daylight, authentic matte surfaces, zero glossy CGI cinema glow",
        "composition": "Practical benchtop framing showing real tool handling and material texture",
        "forbidden": ["glossy sci-fi neon", "Western factory impersonating China", "fake marketing badges", "garbled text"],
        "critic_emphasis": "Must feel like genuine factory/workshop photography with realistic textures and zero AI plastic sheen.",
    },
    "saas-dark-glass": {
        "id": "saas-dark-glass",
        "name": "Modern Technical Dark Glass",
        "palette": ["#0f1419", "#171e26", "#38bdf8", "#f2f5f8"],
        "lighting": "Crisp directional studio rim lighting on matte slate and dark anodized surfaces",
        "composition": "Clean geometric minimalism with generous negative space, zero garbled UI text",
        "forbidden": ["garbled text", "cluttered fake UI labels", "cheap stock gradients"],
        "critic_emphasis": "Editorial technical restraint, clean contrast, zero garbled characters.",
    },
}


@dataclass
class StyleKit:
    id: str
    name: str
    palette: list[str] = field(default_factory=list)
    lighting: str = ""
    composition: str = ""
    forbidden: list[str] = field(default_factory=list)
    golden_refs: list[Path] = field(default_factory=list)
    anti_refs: list[Path] = field(default_factory=list)
    critic_emphasis: str = ""
    source_path: Path | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "palette": self.palette,
            "lighting": self.lighting,
            "composition": self.composition,
            "forbidden": self.forbidden,
            "golden_refs": [str(p) for p in self.golden_refs],
            "anti_refs": [str(p) for p in self.anti_refs],
            "critic_emphasis": self.critic_emphasis,
            "source_path": str(self.source_path) if self.source_path else "builtin",
        }


def _load_style_file(style_yaml: Path) -> StyleKit:
    raw = yaml.safe_load(style_yaml.read_text(encoding="utf-8")) or {}
    base = style_yaml.parent
    g_refs = [((base / p).resolve() if not Path(p).is_absolute() else Path(p)) for p in (raw.get("golden_refs") or [])]
    a_refs = [((base / p).resolve() if not Path(p).is_absolute() else Path(p)) for p in (raw.get("anti_refs") or [])]
    return StyleKit(
        id=str(raw.get("id") or base.name),
        name=str(raw.get("name") or base.name),
        palette=[str(x) for x in (raw.get("palette") or [])],
        lighting=str(raw.get("lighting") or ""),
        composition=str(raw.get("composition") or ""),
        forbidden=[str(x) for x in (raw.get("forbidden") or [])],
        golden_refs=[p for p in g_refs if p.exists()][:MAX_GOLDEN_REFS],
        anti_refs=[p for p in a_refs if p.exists()][:2],
        critic_emphasis=str(raw.get("critic_emphasis") or ""),
        source_path=style_yaml,
    )


def _style_search_dirs(cfg: ForgeConfig) -> list[Path]:
    dirs: list[Path] = []
    if cfg.project_root is not None:
        dirs.append(cfg.project_root / ".media-forge" / "styles")
    dirs.append(cfg.home_dir / "styles")
    return dirs


def load_style_kit(cfg: ForgeConfig, style_id: str | None) -> StyleKit | None:
    if not style_id:
        return None
    for sdir in _style_search_dirs(cfg):
        cand = sdir / style_id / "style.yaml"
        if cand.is_file():
            return _load_style_file(cand)
    if style_id in BUILTIN_STYLES:
        b = BUILTIN_STYLES[style_id]
        return StyleKit(**b)
    # Free-form custom style description fallback
    return StyleKit(id="custom", name="Custom Freeform Style", lighting=style_id, critic_emphasis=style_id)


def list_style_kits(cfg: ForgeConfig) -> list[dict[str, Any]]:
    found: dict[str, StyleKit] = {k: StyleKit(**v) for k, v in BUILTIN_STYLES.items()}
    for sdir in reversed(_style_search_dirs(cfg)):
        if sdir.is_dir():
            for sy in sorted(sdir.glob("*/style.yaml")):
                sk = _load_style_file(sy)
                found[sk.id] = sk
    return [sk.to_dict() for sk in found.values()]


def add_golden_ref(cfg: ForgeConfig, *, style_id: str, image_path: Path, project_scope: bool = True) -> dict[str, Any]:
    if not image_path.exists():
        raise FileNotFoundError(f"Golden reference image not found: {image_path}")
    base_styles = (cfg.project_root / ".media-forge" / "styles") if (project_scope and cfg.project_root) else (cfg.home_dir / "styles")
    sdir = base_styles / style_id
    gdir = sdir / "golden"
    gdir.mkdir(parents=True, exist_ok=True)
    sy = sdir / "style.yaml"
    if sy.is_file():
        data = yaml.safe_load(sy.read_text(encoding="utf-8")) or {}
    else:
        seed = BUILTIN_STYLES.get(style_id, {"id": style_id, "name": style_id})
        data = dict(seed)

    refs = list(data.get("golden_refs") or [])
    dest = gdir / image_path.name
    if image_path.resolve() != dest.resolve():
        shutil.copy2(image_path, dest)
    rel = f"golden/{dest.name}"
    if rel not in refs:
        refs.append(rel)
    if len(refs) > MAX_GOLDEN_REFS:
        refs = refs[-MAX_GOLDEN_REFS:]
    data["golden_refs"] = refs
    _atomic_write_text(sy, yaml.safe_dump(data, sort_keys=False, allow_unicode=True))
    return {"style_yaml": str(sy), "golden_refs": refs, "cap": MAX_GOLDEN_REFS}


def compile_prompt(
    raw_prompt: str,
    *,
    traits: ResolvedTraits,
    style_kit: StyleKit | None = None,
    lessons: list[dict[str, Any]] | None = None,
) -> str:
    """Compile user prompt + 5-axis fidelity constraints + Style Kit grammar + learned lessons."""
    chunks: list[str] = [raw_prompt.strip().rstrip(".") + "."]
    if traits.fidelity == "real_clean":
        chunks.append("Preserve the exact real product geometry, proportions, and surface finish from the reference image while cleanly removing overlaid Chinese text, watermarks, or promotional labels.")
    elif traits.fidelity == "grounded_edit":
        chunks.append("Keep exact physical geometry, hole/component counts, and rigid structure faithful to the reference image.")
    if traits.motion_audio == "silent_bench":
        chunks.append("Fixed close industrial bench camera, steady rigid tools, natural motion, zero sound or text overlays.")
    elif traits.motion_audio == "raw_handheld":
        chunks.append("Unpolished handheld workshop daylight look, zero cinematic color grading or artificial effects.")
    if style_kit is not None:
        if style_kit.lighting:
            chunks.append(f"Lighting & mood: {style_kit.lighting}.")
        if style_kit.composition:
            chunks.append(f"Composition: {style_kit.composition}.")
        if style_kit.forbidden:
            chunks.append("Strictly avoid: " + ", ".join(style_kit.forbidden) + ".")
    if lessons:
        hints = [str(x.get("fix_rule") or "").strip() for x in lessons[:2] if x.get("fix_rule")]
        if hints:
            chunks.append("Learned safeguards: " + "; ".join(hints) + ".")
    return " ".join(chunks)
