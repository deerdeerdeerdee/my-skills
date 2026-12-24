"""Unit tests for cad-forge CLI (self-contained, zero host-binary assumptions)."""
from __future__ import annotations

import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
import cad_forge_ctl as cf


def _seed_fake_three(root: Path) -> Path:
    (root / "build").mkdir(parents=True)
    (root / "examples" / "jsm" / "controls").mkdir(parents=True)
    (root / "examples" / "jsm" / "loaders").mkdir(parents=True)
    (root / "examples" / "jsm" / "environments").mkdir(parents=True)
    (root / "examples" / "jsm" / "utils").mkdir(parents=True)
    (root / "build" / "three.module.min.js").write_text("export const REVISION='170';", encoding="utf-8")
    (root / "examples" / "jsm" / "controls" / "OrbitControls.js").write_text("export class OrbitControls {}", encoding="utf-8")
    (root / "examples" / "jsm" / "loaders" / "GLTFLoader.js").write_text(
        "import { toTrianglesDrawMode } from '../utils/BufferGeometryUtils.js';\nexport class GLTFLoader {}",
        encoding="utf-8",
    )
    (root / "examples" / "jsm" / "environments" / "RoomEnvironment.js").write_text("export class RoomEnvironment {}", encoding="utf-8")
    (root / "examples" / "jsm" / "utils" / "BufferGeometryUtils.js").write_text("export function toTrianglesDrawMode(){}", encoding="utf-8")
    return root


def test_config_roundtrip_isolated(tmp_path: Path) -> None:
    cfg_path = cf.save_config({"cad_python": "/fake/python"}, home_dir=tmp_path)
    assert cfg_path.is_file()
    loaded = cf.load_config(home_dir=tmp_path)
    assert loaded["cad_python"] == "/fake/python"


def test_export_flat_three_vendor_patches_gltf_import(tmp_path: Path) -> None:
    src = _seed_fake_three(tmp_path / "npm_three")
    dst = tmp_path / "web_vendor"
    written = cf.export_flat_three_vendor(src, dst)
    assert len(written) == 5
    gltf_txt = (dst / "GLTFLoader.js").read_text(encoding="utf-8")
    assert "from './BufferGeometryUtils.js'" in gltf_txt
    assert "../utils/BufferGeometryUtils.js" not in gltf_txt


def test_generic_glb_viewer_html_standalone_and_web(tmp_path: Path) -> None:
    src = _seed_fake_three(tmp_path / "npm_three")
    mods = cf.load_three_modules(src)

    standalone = cf.build_generic_glb_viewer_html(
        glb_src="AA==",
        glb_mode="base64",
        title="Test Part",
        standalone_three=mods,
    )
    assert "data:text/javascript;base64," in standalone
    assert 'name="robots" content="noindex, nofollow, noarchive"' in standalone

    web_html = cf.build_generic_glb_viewer_html(
        glb_src="./models/part.glb",
        glb_mode="url",
        title="Test Part Web",
        standalone_three=None,
        vendor_url="/preview/_vendor/three",
    )
    assert "/preview/_vendor/three/three.module.min.js" in web_html
    assert "data:text/javascript;base64," not in web_html
    assert "./models/part.glb" in web_html


def test_init_with_fake_paths(tmp_path: Path, capsys) -> None:
    src = _seed_fake_three(tmp_path / "npm_three")
    fake_py = tmp_path / "python_fake"
    fake_py.write_text("", encoding="utf-8")
    rc = cf.main([
        "init",
        "--home-dir", str(tmp_path),
        "--cad-python", str(fake_py),
        "--three-source", str(src),
    ])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["three_exported"] == 5
