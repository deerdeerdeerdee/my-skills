#!/usr/bin/env python3
"""CAD Forge (cad-forge / cadf) — Cross-Agent Lightweight 2D/3D CAD & Preview CLI.

Works identically across Antigravity, Claude Code, Codex, DeepSeek Harness, and headless
schedulers without requiring any IDE-specific CAD plugin or commercial desktop CAD license.

Subcommands:
  doctor            Probe CAD Python kernel, headless browser, and Three.js vendor cache.
  init              Save ~/.cad-forge/config.json and optionally bootstrap kernel venv/vendor.
  check-step        OpenCASCADE B-Rep validity, bounding box, volume, and mass check (--json).
  render-glb        Headless Three.js PBR 4-angle studio PNGs + qa-sheet + standalone & web HTML.
  export-web-vendor Export self-hosted Three.js ESM files for strict-'self'-CSP static hosting.
"""
from __future__ import annotations

import argparse
import base64
import functools
import http.server
import json
import os
from pathlib import Path
import shutil
import socketserver
import subprocess
import sys
import tempfile
import threading
from typing import Any


def _configure_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")


def default_state_dir(home_dir: Path | None = None) -> Path:
    base = Path(home_dir).resolve() if home_dir else Path.home()
    return base / ".cad-forge"


def load_config(home_dir: Path | None = None, *, include_home: bool = True) -> dict[str, Any]:
    if not include_home and home_dir is None:
        return {}
    cfg_path = default_state_dir(home_dir) / "config.json"
    if not cfg_path.is_file():
        return {}
    try:
        data = json.loads(cfg_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_config(cfg: dict[str, Any], home_dir: Path | None = None) -> Path:
    sdir = default_state_dir(home_dir)
    sdir.mkdir(parents=True, exist_ok=True)
    cfg_path = sdir / "config.json"
    cfg_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return cfg_path


def find_cad_python(home_dir: Path | None = None, *, include_home: bool = True) -> Path | None:
    """Resolve a Python executable that has build123d/OCP/ezdxf/trimesh installed."""
    env_py = os.environ.get("CAD_FORGE_PYTHON", "").strip()
    candidates: list[Path] = []
    if env_py:
        candidates.append(Path(env_py))

    cfg = load_config(home_dir, include_home=include_home)
    if cfg.get("cad_python"):
        candidates.append(Path(str(cfg["cad_python"])))

    if include_home or home_dir is not None:
        base = Path(home_dir).resolve() if home_dir else Path.home()
        if os.name == "nt":
            candidates.append(base / ".cad-forge" / "venv" / "Scripts" / "python.exe")
            candidates.append(base / ".gemini" / "antigravity" / "plugin_data" / "cad" / "venv" / "Scripts" / "python.exe")
        else:
            candidates.append(base / ".cad-forge" / "venv" / "bin" / "python")
            candidates.append(base / ".gemini" / "antigravity" / "plugin_data" / "cad" / "venv" / "bin" / "python")

    for cand in candidates:
        if cand.is_file():
            return cand
    return None


def find_headless_browser() -> Path | None:
    env_bin = os.environ.get("CAD_FORGE_BROWSER", "").strip()
    if env_bin and Path(env_bin).is_file():
        return Path(env_bin)

    win_candidates = [
        Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
        Path(r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"),
        Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe"),
        Path(r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"),
    ]
    if os.name == "nt":
        for p in win_candidates:
            if p.is_file():
                return p
    for name in ("msedge", "google-chrome", "chromium", "chromium-browser", "chrome"):
        found = shutil.which(name)
        if found:
            return Path(found)
    return None


def find_three_vendor_dir(home_dir: Path | None = None, *, include_home: bool = True) -> Path | None:
    """Locate self-hosted Three.js ESM modules (three.module.min.js + addons)."""
    env_dir = os.environ.get("CAD_FORGE_THREE_DIR", "").strip()
    candidates: list[Path] = []
    if env_dir:
        candidates.append(Path(env_dir))

    cfg = load_config(home_dir, include_home=include_home)
    if cfg.get("three_vendor_dir"):
        candidates.append(Path(str(cfg["three_vendor_dir"])))

    if include_home or home_dir is not None:
        sdir = default_state_dir(home_dir)
        candidates.append(sdir / "vendor" / "three")
        candidates.append(sdir / "node_modules" / "three")

    cwd = Path.cwd()
    candidates.append(cwd / ".soho-state" / "cad-assets" / "node_modules" / "three")
    candidates.append(cwd / "node_modules" / "three")

    for c in candidates:
        if (c / "three.module.min.js").is_file() or (c / "build" / "three.module.min.js").is_file():
            return c
    return None


def load_three_modules(vendor_dir: Path) -> dict[str, str]:
    """Read the 5 required Three.js ESM files from either a flat vendor dir or npm package dir."""
    if (vendor_dir / "three.module.min.js").is_file():
        files = {
            "three": vendor_dir / "three.module.min.js",
            "orbit": vendor_dir / "OrbitControls.js",
            "gltf": vendor_dir / "GLTFLoader.js",
            "room": vendor_dir / "RoomEnvironment.js",
            "bgu": vendor_dir / "BufferGeometryUtils.js",
        }
    else:
        files = {
            "three": vendor_dir / "build" / "three.module.min.js",
            "orbit": vendor_dir / "examples" / "jsm" / "controls" / "OrbitControls.js",
            "gltf": vendor_dir / "examples" / "jsm" / "loaders" / "GLTFLoader.js",
            "room": vendor_dir / "examples" / "jsm" / "environments" / "RoomEnvironment.js",
            "bgu": vendor_dir / "examples" / "jsm" / "utils" / "BufferGeometryUtils.js",
        }
    missing = [k for k, p in files.items() if not p.is_file()]
    if missing:
        raise FileNotFoundError(f"Missing Three.js files in {vendor_dir}: {', '.join(missing)}")
    return {k: p.read_text(encoding="utf-8") for k, p in files.items()}


def export_flat_three_vendor(src_dir: Path, dst_dir: Path) -> list[str]:
    mods = load_three_modules(src_dir)
    dst_dir.mkdir(parents=True, exist_ok=True)
    mods["gltf"] = mods["gltf"].replace(
        "from '../utils/BufferGeometryUtils.js'",
        "from './BufferGeometryUtils.js'",
    )
    mapping = {
        "three": "three.module.min.js",
        "orbit": "OrbitControls.js",
        "gltf": "GLTFLoader.js",
        "room": "RoomEnvironment.js",
        "bgu": "BufferGeometryUtils.js",
    }
    written: list[str] = []
    for k, fname in mapping.items():
        p = dst_dir / fname
        p.write_text(mods[k], encoding="utf-8")
        written.append(str(p))
    return written


def _probe_kernel_packages(cad_python: Path) -> dict[str, Any]:
    probe_code = """
import importlib, json
out = {}
for mod in ("build123d", "OCP", "ezdxf", "trimesh", "manifold3d"):
    try:
        m = importlib.import_module(mod)
        out[mod] = getattr(m, "__version__", "installed")
    except Exception as exc:
        out[mod] = f"missing ({exc.__class__.__name__})"
print(json.dumps(out))
"""
    creationflags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    proc = subprocess.run(
        [str(cad_python), "-c", probe_code],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
        stdin=subprocess.DEVNULL,
        creationflags=creationflags,
    )
    if proc.returncode != 0:
        return {"error": proc.stderr.strip() or f"rc={proc.returncode}"}
    try:
        return json.loads(proc.stdout.strip().splitlines()[-1])
    except Exception:
        return {"raw": proc.stdout.strip()}


def cmd_doctor(args: argparse.Namespace) -> int:
    home = Path(args.home_dir) if getattr(args, "home_dir", None) else None
    cad_py = find_cad_python(home)
    browser = find_headless_browser()
    three_dir = find_three_vendor_dir(home)
    pkgs = _probe_kernel_packages(cad_py) if cad_py else {}

    kernel_ok = bool(cad_py) and all(
        not str(pkgs.get(k, "missing")).startswith("missing")
        for k in ("build123d", "ezdxf", "trimesh")
    )
    report = {
        "ok": kernel_ok and bool(browser) and bool(three_dir),
        "cad_python": str(cad_py) if cad_py else None,
        "kernel_ok": kernel_ok,
        "packages": pkgs,
        "headless_browser": str(browser) if browser else None,
        "three_vendor_dir": str(three_dir) if three_dir else None,
        "state_dir": str(default_state_dir(home)),
    }
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["ok"] else 1


def cmd_init(args: argparse.Namespace) -> int:
    home = Path(args.home_dir) if getattr(args, "home_dir", None) else None
    sdir = default_state_dir(home)
    sdir.mkdir(parents=True, exist_ok=True)
    cfg = load_config(home)

    if args.cad_python:
        cfg["cad_python"] = str(Path(args.cad_python).resolve())
    elif args.install_kernel:
        uv_bin = shutil.which("uv")
        if not uv_bin:
            print(json.dumps({"ok": False, "error": "uv not found on PATH"}, ensure_ascii=False))
            return 1
        venv_dir = sdir / "venv"
        subprocess.run([uv_bin, "venv", "--python", "3.12", str(venv_dir)], check=True)
        py_bin = venv_dir / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        subprocess.run(
            [uv_bin, "pip", "install", "--python", str(py_bin), "build123d", "ezdxf", "trimesh", "manifold3d"],
            check=True,
        )
        cfg["cad_python"] = str(py_bin)
    else:
        found_py = find_cad_python(home)
        if found_py:
            cfg["cad_python"] = str(found_py)

    if args.three_source:
        exported = export_flat_three_vendor(Path(args.three_source).resolve(), sdir / "vendor" / "three")
        cfg["three_vendor_dir"] = str(sdir / "vendor" / "three")
    else:
        found_three = find_three_vendor_dir(home)
        if found_three:
            exported = export_flat_three_vendor(found_three, sdir / "vendor" / "three")
            cfg["three_vendor_dir"] = str(sdir / "vendor" / "three")
        else:
            exported = []

    cfg_path = save_config(cfg, home)
    print(json.dumps({"ok": True, "config_path": str(cfg_path), "config": cfg, "three_exported": len(exported)}, ensure_ascii=False, indent=2))
    return 0


def cmd_check_step(args: argparse.Namespace) -> int:
    step_path = Path(args.step_file).resolve()
    if not step_path.is_file():
        print(json.dumps({"ok": False, "error": f"STEP file not found: {step_path}"}, ensure_ascii=False))
        return 1
    cad_py = find_cad_python()
    if not cad_py:
        print(json.dumps({"ok": False, "error": "CAD Python kernel not found. Run `cad-forge init --install-kernel`."}, ensure_ascii=False))
        return 1

    density = float(args.density)
    checker_code = r"""
import json, sys
from build123d import import_step
from OCP.BRepCheck import BRepCheck_Analyzer

p = sys.argv[1]
density = float(sys.argv[2])
shape = import_step(p)
solids = list(shape.solids())
shells = list(shape.shells())
valid_solids = 0
for s in solids:
    if BRepCheck_Analyzer(s.wrapped).IsValid():
        valid_solids += 1
bb = shape.bounding_box()
dims = [round(bb.max.X - bb.min.X, 4), round(bb.max.Y - bb.min.Y, 4), round(bb.max.Z - bb.min.Z, 4)]
vol = round(float(shape.volume), 4)
mass_g = round(vol * density / 1000.0, 2)
passed = len(solids) >= 1 and valid_solids == len(solids) and vol > 0
print(json.dumps({
    "ok": True,
    "passed": passed,
    "file_path": p,
    "solid_count": len(solids),
    "valid_solid_count": valid_solids,
    "shell_count": len(shells),
    "volume_mm3": vol,
    "est_mass_g": mass_g,
    "density_g_cm3": density,
    "dimensions_mm": dims,
    "bbox_mm": [round(bb.min.X, 4), round(bb.min.Y, 4), round(bb.min.Z, 4), round(bb.max.X, 4), round(bb.max.Y, 4), round(bb.max.Z, 4)],
}, ensure_ascii=False, indent=2))
"""
    creationflags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    proc = subprocess.run(
        [str(cad_py), "-c", checker_code, str(step_path), str(density)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
        stdin=subprocess.DEVNULL,
        creationflags=creationflags,
    )
    if proc.returncode != 0:
        print(json.dumps({"ok": False, "error": proc.stderr.strip() or proc.stdout.strip()}, ensure_ascii=False))
        return 1
    print(proc.stdout.strip())
    return 0


def build_generic_glb_viewer_html(
    *,
    glb_src: str,
    glb_mode: str,
    title: str,
    standalone_three: dict[str, str] | None,
    vendor_url: str = "/preview/_vendor/three",
    studio_mode: bool = False,
) -> str:
    """Build a generic auto-framing Three.js PBR viewer for ANY .glb model."""
    if standalone_three is not None:
        gltf_patched = standalone_three["gltf"].replace(
            "from '../utils/BufferGeometryUtils.js'",
            "from 'three/addons/utils/BufferGeometryUtils.js'",
        )
        importmap_json = json.dumps(
            {
                "imports": {
                    "three": "data:text/javascript;base64," + base64.b64encode(standalone_three["three"].encode("utf-8")).decode("ascii"),
                    "three/addons/controls/OrbitControls.js": "data:text/javascript;base64," + base64.b64encode(standalone_three["orbit"].encode("utf-8")).decode("ascii"),
                    "three/addons/loaders/GLTFLoader.js": "data:text/javascript;base64," + base64.b64encode(gltf_patched.encode("utf-8")).decode("ascii"),
                    "three/addons/environments/RoomEnvironment.js": "data:text/javascript;base64," + base64.b64encode(standalone_three["room"].encode("utf-8")).decode("ascii"),
                    "three/addons/utils/BufferGeometryUtils.js": "data:text/javascript;base64," + base64.b64encode(standalone_three["bgu"].encode("utf-8")).decode("ascii"),
                }
            },
            indent=2,
        )
    else:
        vb = vendor_url.rstrip("/")
        importmap_json = json.dumps(
            {
                "imports": {
                    "three": f"{vb}/three.module.min.js",
                    "three/addons/controls/OrbitControls.js": f"{vb}/OrbitControls.js",
                    "three/addons/loaders/GLTFLoader.js": f"{vb}/GLTFLoader.js",
                    "three/addons/environments/RoomEnvironment.js": f"{vb}/RoomEnvironment.js",
                    "three/addons/utils/BufferGeometryUtils.js": f"{vb}/BufferGeometryUtils.js",
                }
            },
            indent=2,
        )

    hide_css = ".hud { display: none !important; }" if studio_mode else ""
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8"/>
<meta name="viewport" content="width=device-width, initial-scale=1"/>
<meta name="robots" content="noindex, nofollow, noarchive"/>
<title>{title}</title>
<script type="importmap">
{importmap_json}
</script>
<style>
  * {{ box-sizing: border-box; margin: 0; padding: 0; }}
  html, body {{ width: 100%; height: 100%; overflow: hidden; background: radial-gradient(circle at 50% 40%, #586374 0%, #37404e 62%, #232a35 100%); font-family: system-ui, -apple-system, "Segoe UI", sans-serif; color: #f8fafc; }}
  #wrap {{ position: fixed; inset: 0; }}
  .hud-top {{ position: fixed; top: 16px; left: 18px; background: rgba(15,20,28,0.82); backdrop-filter: blur(8px); border: 1px solid rgba(255,255,255,0.14); border-radius: 10px; padding: 10px 14px; z-index: 10; }}
  .hud-top h1 {{ font-size: 15px; font-weight: 600; }}
  .hud-bar {{ position: fixed; bottom: 18px; left: 50%; transform: translateX(-50%); display: flex; gap: 6px; background: rgba(15,20,28,0.86); border: 1px solid rgba(255,255,255,0.14); border-radius: 12px; padding: 8px 12px; z-index: 10; }}
  .btn {{ border: 1px solid rgba(255,255,255,0.2); background: rgba(255,255,255,0.08); color: #f1f5f9; padding: 6px 11px; border-radius: 7px; font-size: 12px; cursor: pointer; }}
  .btn:hover {{ background: rgba(255,255,255,0.2); }}
  {hide_css}
</style>
</head>
<body>
<div id="wrap"></div>
<div class="hud hud-top"><h1>{title}</h1></div>
<div class="hud hud-bar">
  <button class="btn" id="v-iso">Iso</button>
  <button class="btn" id="v-front">Front</button>
  <button class="btn" id="v-side">Side</button>
  <button class="btn" id="v-top">Top</button>
</div>
<script type="module">
import * as THREE from 'three';
import {{ OrbitControls }} from 'three/addons/controls/OrbitControls.js';
import {{ GLTFLoader }} from 'three/addons/loaders/GLTFLoader.js';
import {{ RoomEnvironment }} from 'three/addons/environments/RoomEnvironment.js';

const GLB_MODE = "{glb_mode}";
const GLB_SRC = {json.dumps(glb_src)};

const renderer = new THREE.WebGLRenderer({{ antialias: true, preserveDrawingBuffer: true, alpha: true }});
renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 2));
renderer.setSize(window.innerWidth, window.innerHeight);
renderer.toneMapping = THREE.ACESFilmicToneMapping;
renderer.toneMappingExposure = 0.96;
document.getElementById('wrap').appendChild(renderer.domElement);

const scene = new THREE.Scene();
const pmrem = new THREE.PMREMGenerator(renderer);
scene.environment = pmrem.fromScene(new RoomEnvironment(), 0.04).texture;
scene.environmentIntensity = 0.78;

const camera = new THREE.PerspectiveCamera(34, window.innerWidth / window.innerHeight, 0.1, 5000);
const controls = new OrbitControls(camera, renderer.domElement);
controls.enableDamping = true;

const k = new THREE.DirectionalLight(0xfff5e6, 2.2); k.position.set(80, 140, 120); scene.add(k);
const r = new THREE.DirectionalLight(0xdbeafe, 2.0); r.position.set(-100, 90, -80); scene.add(r);
const f = new THREE.DirectionalLight(0xffffff, 0.8); f.position.set(0, 20, 120); scene.add(f);

const loader = new GLTFLoader();
let center = new THREE.Vector3();
let radius = 50;

function b64ToBuf(b64) {{
  const bin = atob(b64);
  const u8 = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) u8[i] = bin.charCodeAt(i);
  return u8.buffer;
}}

const gltf = GLB_MODE === 'base64'
  ? await new Promise((res, rej) => loader.parse(b64ToBuf(GLB_SRC), '', res, rej))
  : await new Promise((res, rej) => loader.load(GLB_SRC, res, undefined, rej));
scene.add(gltf.scene);

const box = new THREE.Box3().setFromObject(gltf.scene);
const sphere = box.getBoundingSphere(new THREE.Sphere());
center = sphere.center;
radius = Math.max(sphere.radius, 1);
const dist = radius * 2.8;

function setView(name) {{
  const map = {{
    iso:   [0.65, 0.45, 0.95],
    front: [0.0,  0.05, 1.0],
    side:  [1.0,  0.08, 0.05],
    top:   [0.05, 1.0,  0.25],
  }};
  const v = new THREE.Vector3(...(map[name] || map.iso)).normalize().multiplyScalar(dist);
  camera.position.copy(center).add(v);
  controls.target.copy(center);
  controls.update();
  renderer.render(scene, camera);
}}

['iso', 'front', 'side', 'top'].forEach((n) => {{
  document.getElementById('v-' + n)?.addEventListener('click', () => setView(n));
}});

const initV = new URLSearchParams(window.location.search).get('view') || 'iso';
setView(initV);

window.addEventListener('resize', () => {{
  camera.aspect = window.innerWidth / window.innerHeight;
  camera.updateProjectionMatrix();
  renderer.setSize(window.innerWidth, window.innerHeight);
}});

function animate() {{ requestAnimationFrame(animate); controls.update(); renderer.render(scene, camera); }}
animate();
</script>
</body>
</html>"""


def cmd_render_glb(args: argparse.Namespace) -> int:
    glb_path = Path(args.glb_file).resolve()
    if not glb_path.is_file():
        print(json.dumps({"ok": False, "error": f"GLB not found: {glb_path}"}, ensure_ascii=False))
        return 1
    three_dir = find_three_vendor_dir()
    if not three_dir:
        print(json.dumps({"ok": False, "error": "Three.js vendor dir not found. Run `cad-forge init --three-source <dir>`."}, ensure_ascii=False))
        return 1
    browser = find_headless_browser()
    if not browser:
        print(json.dumps({"ok": False, "error": "Headless Edge/Chrome not found."}, ensure_ascii=False))
        return 1

    out_dir = Path(args.out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    mods = load_three_modules(three_dir)
    glb_b64 = base64.b64encode(glb_path.read_bytes()).decode("ascii")
    title = args.title or glb_path.stem

    preview_html = out_dir / "preview.html"
    preview_html.write_text(
        build_generic_glb_viewer_html(glb_src=glb_b64, glb_mode="base64", title=title, standalone_three=mods, studio_mode=False),
        encoding="utf-8",
    )
    studio_html = out_dir / "_studio.html"
    studio_html.write_text(
        build_generic_glb_viewer_html(glb_src=glb_b64, glb_mode="base64", title=title, standalone_three=mods, studio_mode=True),
        encoding="utf-8",
    )

    web_out = ""
    if args.web_out_dir:
        wdir = Path(args.web_out_dir).resolve()
        (wdir / "models").mkdir(parents=True, exist_ok=True)
        shutil.copy2(glb_path, wdir / "models" / glb_path.name)
        (wdir / "index.html").write_text(
            build_generic_glb_viewer_html(
                glb_src=f"./models/{glb_path.name}",
                glb_mode="url",
                title=title,
                standalone_three=None,
                vendor_url=args.vendor_url,
                studio_mode=False,
            ),
            encoding="utf-8",
        )
        web_out = str(wdir)

    class QuietHandler(http.server.SimpleHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            pass

    httpd = socketserver.TCPServer(("127.0.0.1", 0), functools.partial(QuietHandler, directory=str(out_dir)))
    port = httpd.server_address[1]
    threading.Thread(target=httpd.serve_forever, daemon=True).start()

    shots: dict[str, str] = {}
    qa_sheet = out_dir / "qa-sheet.png"
    try:
        with tempfile.TemporaryDirectory(prefix="cadf-edge-", ignore_cleanup_errors=True) as tmp_prof:
            flags = [
                str(browser),
                "--headless=new",
                f"--user-data-dir={tmp_prof}",
                "--no-first-run",
                "--no-default-browser-check",
                "--disable-gpu-sandbox",
                "--enable-webgl",
                "--ignore-gpu-blocklist",
                "--use-gl=angle",
                "--use-angle=swiftshader",
                "--enable-unsafe-swiftshader",
            ]
            for view in ("iso", "front", "side", "top"):
                sp = out_dir / f"view-{view}.png"
                subprocess.run(
                    [*flags, "--window-size=900,675", "--virtual-time-budget=4000", f"--screenshot={sp}", f"http://127.0.0.1:{port}/_studio.html?view={view}"],
                    check=False,
                    timeout=45,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                if sp.is_file():
                    shots[view] = str(sp)

            # Compose 2x2 QA sheet for multimodal cross-agent inspection
            cards = []
            for view in ("iso", "front", "side", "top"):
                p = Path(shots[view]) if view in shots else None
                b64 = ("data:image/png;base64," + base64.b64encode(p.read_bytes()).decode("ascii")) if p and p.is_file() else ""
                cards.append(f'<div class="c"><img src="{b64}"/><div class="cap">{view.upper()}</div></div>')
            qa_html = out_dir / "_qa.html"
            qa_html.write_text(
                f'<!DOCTYPE html><html><head><meta charset="utf-8"/><style>body{{margin:0;padding:10px;background:#fff;font-family:sans-serif;}}.g{{display:grid;grid-template-columns:1fr 1fr;gap:8px;}}.c{{border:1px solid #cbd5e1;border-radius:6px;overflow:hidden;}}.c img{{width:100%;height:340px;object-fit:cover;display:block;}}.cap{{background:#1e293b;color:#fff;font-size:12px;padding:4px 8px;}}</style></head><body><div class="g">{"".join(cards)}</div></body></html>',
                encoding="utf-8",
            )
            subprocess.run(
                [*flags, "--window-size=1100,800", f"--screenshot={qa_sheet}", f"http://127.0.0.1:{port}/_qa.html"],
                check=False,
                timeout=45,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            qa_html.unlink(missing_ok=True)
    finally:
        httpd.shutdown()
        httpd.server_close()
        studio_html.unlink(missing_ok=True)

    print(
        json.dumps(
            {
                "ok": True,
                "preview_html": str(preview_html),
                "qa_sheet_png": str(qa_sheet) if qa_sheet.is_file() else "",
                "views": shots,
                "web_out_dir": web_out,
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def cmd_export_web_vendor(args: argparse.Namespace) -> int:
    src = Path(args.source).resolve() if args.source else find_three_vendor_dir()
    if not src:
        print(json.dumps({"ok": False, "error": "Three.js vendor dir not found."}, ensure_ascii=False))
        return 1
    written = export_flat_three_vendor(src, Path(args.out_dir).resolve())
    print(json.dumps({"ok": True, "files": written}, ensure_ascii=False, indent=2))
    return 0


def main(argv: list[str] | None = None) -> int:
    _configure_stdio()
    parser = argparse.ArgumentParser(prog="cad-forge", description="Cross-agent lightweight 2D/3D CAD & preview CLI")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_doc = sub.add_parser("doctor", help="Check CAD kernel, headless browser, and Three.js readiness")
    p_doc.add_argument("--json", action="store_true", help="JSON output (default)")
    p_doc.add_argument("--home-dir", default="", help="Override home directory for testing")
    p_doc.set_defaults(func=cmd_doctor)

    p_init = sub.add_parser("init", help="Configure ~/.cad-forge/config.json and optional kernel/vendor")
    p_init.add_argument("--cad-python", default="", help="Path to existing CAD Python interpreter")
    p_init.add_argument("--install-kernel", action="store_true", help="Create ~/.cad-forge/venv with build123d+ezdxf+trimesh")
    p_init.add_argument("--three-source", default="", help="Path to npm three package or flat vendor dir to cache")
    p_init.add_argument("--home-dir", default="", help="Override home directory for testing")
    p_init.set_defaults(func=cmd_init)

    p_chk = sub.add_parser("check-step", help="Verify .STEP B-Rep validity, bbox, volume, and mass")
    p_chk.add_argument("step_file", help="Path to .step/.stp file")
    p_chk.add_argument("--density", type=float, default=7.85, help="Material density in g/cm3 (default 7.85 for steel)")
    p_chk.add_argument("--json", action="store_true", help="JSON output (default)")
    p_chk.set_defaults(func=cmd_check_step)

    p_ren = sub.add_parser("render-glb", help="Render 4-view PBR PNGs, qa-sheet.png, and interactive 3D HTML for any .glb")
    p_ren.add_argument("glb_file", help="Path to .glb file")
    p_ren.add_argument("--out-dir", required=True, help="Output directory")
    p_ren.add_argument("--title", default="", help="Viewer page title")
    p_ren.add_argument("--web-out-dir", default="", help="Optional static 'self'-CSP web bundle output directory")
    p_ren.add_argument("--vendor-url", default="/preview/_vendor/three", help="URL prefix for self-hosted Three.js vendor files")
    p_ren.set_defaults(func=cmd_render_glb)

    p_exp = sub.add_parser("export-web-vendor", help="Export 5 flat Three.js ESM files for strict-'self'-CSP static hosting")
    p_exp.add_argument("--source", default="", help="Optional source Three.js dir")
    p_exp.add_argument("--out-dir", required=True, help="Target static vendor directory")
    p_exp.set_defaults(func=cmd_export_web_vendor)

    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
