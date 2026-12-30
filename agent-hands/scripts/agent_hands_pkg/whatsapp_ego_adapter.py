"""Live WhatsApp Web (`web.whatsapp.com`) adapter over Ego Lite for Agent Hands v2.1 CommitGate & SurfaceFencer."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import time
from typing import Any
import uuid

from .config import hands_home_dir
from .win_health import WindowsJobObject

_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_CREATE_NEW_PROCESS_GROUP = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)


def resolve_ego_browser_bin() -> str:
    found = shutil.which("ego-browser")
    if found:
        return found
    home = Path.home()
    local_app = Path(os.environ.get("LOCALAPPDATA") or (home / "AppData/Local"))
    for cand in (
        home / ".local/share/ego/active_version_dir/ego-browser.exe",
        home / ".local/bin/ego-browser.exe",
        local_app / "ego/active_version_dir/ego-browser.exe",
    ):
        if cand.is_file():
            return str(cand)
    raise FileNotFoundError("ego-browser executable not found")


def _digits_only(text: str) -> str:
    return re.sub(r"\D+", "", str(text or ""))


def normalize_wa_identity(raw_wid_or_phone: str) -> str:
    """Extract canonical phone digits from WhatsApp `last-wid-md` like '\"8613032859610:4@c.us\"'."""
    s = str(raw_wid_or_phone or "").strip().strip('"').strip("'")
    if ":" in s:
        s = s.split(":", 1)[0]
    if "@" in s:
        s = s.split("@", 1)[0]
    return _digits_only(s) or s.lower()


def identity_matches_hint(observed_identity: str, expected_hint: str) -> bool:
    exp_d = normalize_wa_identity(expected_hint)
    obs_d = normalize_wa_identity(observed_identity)
    if not exp_d or not obs_d:
        return False
    if exp_d == obs_d:
        return True
    if len(exp_d) >= 7 and (exp_d in obs_d or obs_d in exp_d):
        return True
    return str(expected_hint).strip().lower() in str(observed_identity).strip().lower()


def recipient_matches_anchor(observed_header: str, observed_spans: list[str], observed_aria: str, target_ref: str) -> bool:
    """Match expected recipient reference against live WhatsApp chat header and composer aria-label."""
    t_raw = str(target_ref or "").strip()
    if not t_raw:
        return False
    combined = " ".join([observed_header or "", *(observed_spans or []), observed_aria or ""]).strip()
    comb_low = combined.lower()
    t_low = t_raw.lower()
    if t_low in comb_low:
        return True
    # Handle self-chat aliases (Message Yourself)
    self_tokens = ("(自己)", "(you)", "给自己发消息", "message yourself")
    if t_low in ("self", "message_yourself", "message yourself", "(自己)", "(you)") or t_low.startswith("self:"):
        if any(tok in comb_low for tok in self_tokens):
            suffix = t_low.split(":", 1)[1].strip() if ":" in t_low else ""
            if not suffix or suffix in comb_low:
                return True
    t_digits = _digits_only(t_raw)
    if len(t_digits) >= 7:
        comb_digits = _digits_only(combined)
        if t_digits in comb_digits:
            return True
    return False


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class WhatsAppEgoAdapter:
    """Live Ego Lite Space-N WhatsApp Web runner with triple-verify, atomic commit click, reconcile, and tab reaping."""

    def __init__(
        self,
        *,
        home_dir: Path | None = None,
        space_id: int = 1,
        session_prefix: str = "ahands-wa",
    ) -> None:
        self.home_dir = hands_home_dir(home_dir)
        self.scratch_dir = self.home_dir / "scratch"
        self.evidence_dir = self.home_dir / "evidence"
        self.scratch_dir.mkdir(parents=True, exist_ok=True)
        self.evidence_dir.mkdir(parents=True, exist_ok=True)
        self.space_id = int(space_id)
        self.session_prefix = session_prefix
        self._seq = 0

    def _run_mjs(
        self,
        script_body: str,
        *,
        session_name: str = "",
        timeout_sec: int = 90,
        job_object: WindowsJobObject | None = None,
    ) -> dict[str, Any]:
        self._seq += 1
        tag = f"wa_{int(time.time())}_{self._seq}_{uuid.uuid4().hex[:6]}"
        mjs_path = self.scratch_dir / f"{tag}.mjs"
        out_json = self.evidence_dir / f"{tag}.json"
        rendered = script_body.replace("__OUT_JSON__", out_json.resolve().as_posix())
        mjs_path.write_text(rendered, encoding="utf-8")

        ego_bin = resolve_ego_browser_bin()
        sess = re.sub(r"[^a-z0-9-]+", "-", (session_name or f"{self.session_prefix}-{self._seq}").lower()).strip("-")[:60]
        file_url = "file:///" + mjs_path.resolve().as_posix().lstrip("/")
        cmd = [
            ego_bin,
            "nodejs",
            "--session",
            sess,
            "--timeout-ms",
            str(max(15000, int(timeout_sec * 1000))),
            "-e",
            f"await (await import('{file_url}')).default()",
        ]
        cflags = _CREATE_NO_WINDOW | _CREATE_NEW_PROCESS_GROUP
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=cflags,
        )
        if job_object is not None:
            try:
                job_object.assign_pid(proc.pid)
            except Exception:
                pass
        try:
            stdout, stderr = proc.communicate(timeout=timeout_sec + 10)
            rc = int(proc.returncode or 0)
        except subprocess.TimeoutExpired:
            proc.kill()
            stdout, stderr = proc.communicate()
            return {"ok": False, "error": "subprocess_timeout", "returncode": -1, "stdout": stdout, "stderr": stderr}

        if not out_json.is_file():
            return {
                "ok": False,
                "error": "missing_output_json",
                "returncode": rc,
                "stdout": (stdout or "")[-500:],
                "stderr": (stderr or "")[-500:],
            }
        data = json.loads(out_json.read_text(encoding="utf-8"))
        data["_returncode"] = rc
        data["_script_path"] = str(mjs_path)
        data["_result_json"] = str(out_json)
        return data

    def run_live_session_flow(
        self,
        *,
        phone_digits: str,
        action: str,
        draft_text: str = "",
        tamper_draft_after_prefill: str = "",
        switch_recipient_after_prefill: bool = False,
        expected_bubble_text: str = "",
        evidence_tag: str = "",
        session_name: str = "",
        keep_tab_open_for_fencing: bool = False,
        simulated_slow_ms: int = 0,
        tag_marker: str = "",
        skip_post_confirm: bool = False,
    ) -> dict[str, Any]:
        """Run a real WhatsApp Web flow in an ephemeral Space-1 tab with strict cleanup.

        Supported actions:
        - `verify_only`: open chat, prefill draft (optional), optionally tamper/switch, inspect triple-verify state, close tab (ZERO send).
        - `prefill_and_send`: open chat, prefill draft, capture pre-shot, verify live DOM, click real Send button, wait 3s, capture post-shot & check outgoing bubble, close tab.
        - `reconcile_readonly`: open chat read-only (NEVER touch composer or Send), capture reconcile-shot, scan outgoing bubbles for `expected_bubble_text`, close tab.
        - `reap_tagged_tabs`: close ONLY ephemeral tabs matching `tag_marker` in URL/title and verify disappearance.
        - `quiesce_probe`: read-only check that no tab with `tag_marker` remains and Space 1 IPC responds cleanly.
        """
        ev_prefix = evidence_tag or f"wa_{action}_{uuid.uuid4().hex[:6]}"
        pre_png = (self.evidence_dir / f"{ev_prefix}_pre.png").resolve().as_posix()
        post_png = (self.evidence_dir / f"{ev_prefix}_post.png").resolve().as_posix()
        rec_png = (self.evidence_dir / f"{ev_prefix}_reconcile.png").resolve().as_posix()

        params = {
            "space_id": self.space_id,
            "phone_digits": _digits_only(phone_digits),
            "action": action,
            "draft_text": draft_text,
            "tamper_draft_after_prefill": tamper_draft_after_prefill,
            "switch_recipient_after_prefill": bool(switch_recipient_after_prefill),
            "expected_bubble_text": expected_bubble_text,
            "pre_png": pre_png,
            "post_png": post_png,
            "rec_png": rec_png,
            "keep_tab_open": bool(keep_tab_open_for_fencing),
            "simulated_slow_ms": int(simulated_slow_ms),
            "tag_marker": str(tag_marker or ""),
            "skip_post_confirm": bool(skip_post_confirm),
        }
        params_json = json.dumps(params, ensure_ascii=False)

        mjs = f"""import fs from "node:fs";
const PARAMS = {params_json};
const OUT_JSON = "__OUT_JSON__";
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

async function waitWaReady(page, maxSec = 30) {{
  for (let i = 0; i < maxSec; i++) {{
    await sleep(1000);
    const st = await page.evaluate(() => {{
      const qr = document.querySelector('canvas[aria-label*="Scan"], div[data-ref], [data-testid="qrcode"]');
      const side = document.querySelector("#pane-side");
      const composer =
        document.querySelector('#main footer div[contenteditable="true"][role="textbox"]') ||
        document.querySelector('#main footer div[contenteditable="true"]');
      const dialogs = Array.from(document.querySelectorAll('[role="dialog"]')).filter((d) => {{
        const r = d.getBoundingClientRect();
        return r.width > 10 && r.height > 10;
      }});
      return {{
        hasQr: !!qr,
        hasSide: !!side,
        hasComposer: !!composer,
        visibleDialogCount: dialogs.length,
        dialogText: dialogs.map((d) => (d.innerText || "").trim()).join(" | ").slice(0, 160),
      }};
    }});
    if (st.hasQr) return {{ ready: false, state: "qr_login_required", ...st }};
    if (st.hasComposer && st.visibleDialogCount === 0) return {{ ready: true, state: "composer_ready", ...st }};
  }}
  return {{ ready: false, state: "timeout" }};
}}

async function inspectDom(page) {{
  return await page.evaluate(() => {{
    let lastWid = "";
    try {{
      lastWid = localStorage.getItem("last-wid-md") || "";
    }} catch {{}}
    const qr = document.querySelector('canvas[aria-label*="Scan"], div[data-ref], [data-testid="qrcode"]');
    const side = document.querySelector("#pane-side");
    const header = document.querySelector("#main header");
    const headerSpans = header
      ? Array.from(header.querySelectorAll("span[dir='auto'], span[title]"))
          .map((el) => (el.getAttribute("title") || el.textContent || "").trim())
          .filter(Boolean)
          .slice(0, 8)
      : [];
    const composer =
      document.querySelector('#main footer div[contenteditable="true"][role="textbox"]') ||
      document.querySelector('#main footer div[contenteditable="true"]');
    const composerText = composer ? (composer.innerText || "").replace(/\\r\\n/g, "\\n").trim() : "";
    const composerAria = composer ? composer.getAttribute("aria-label") || "" : "";
    const rowNodes = Array.from(document.querySelectorAll('#main [role="row"]'));
    const outNodes = [];
    for (const row of rowNodes) {{
      const isLegacyOut = !!row.querySelector("div.message-out, [data-id^='true_']");
      const isModernOut = !!(
        row.querySelector('span[aria-label="你："], span[aria-label="You:"], [data-testid="tail-out"], [data-icon="tail-out"], [data-icon*="dblcheck"], [data-icon*="msg-check"], [data-icon*="msg-time"], [data-testid*="dblcheck"], [data-testid*="msg-check"]')
      );
      if (isLegacyOut || isModernOut) {{
        outNodes.push(row);
      }}
    }}
    const outgoing = outNodes.slice(-15).map((n) => {{
      const idEl = n.querySelector("[data-id]") || n.closest("[data-id]");
      const did = idEl ? idEl.getAttribute("data-id") || "" : "";
      const preEl = n.querySelector("[data-pre-plain-text]");
      const prePlain = preEl ? preEl.getAttribute("data-pre-plain-text") || "" : "";
      const copyable = n.querySelector(".copyable-text span.selectable-text, span.selectable-text");
      const rawText = (copyable ? copyable.innerText : n.innerText) || "";
      return {{
        data_id: did,
        pre_plain_text: prePlain,
        text: rawText.replace(/\\r\\n/g, "\\n").trim(),
        full_text: (n.innerText || "").replace(/\\s+/g, " ").trim().slice(0, 260),
      }};
    }});
    return {{
      href: location.href,
      domain: location.hostname,
      title: document.title,
      logged_in: !!side && !qr,
      qr_visible: !!qr,
      last_wid_md: lastWid,
      header_text: header ? (header.innerText || "").replace(/\\s+/g, " ").trim().slice(0, 180) : "",
      header_spans: headerSpans,
      composer_found: !!composer,
      composer_aria: composerAria,
      composer_text: composerText,
      outgoing_count: outNodes.length,
      outgoing_tail: outgoing,
    }};
  }});
}}

async function setComposerText(page, text) {{
  const box = await page.evaluate(() => {{
    const el =
      document.querySelector('#main footer div[contenteditable="true"][role="textbox"]') ||
      document.querySelector('#main footer div[contenteditable="true"]');
    if (!el) return null;
    el.focus();
    const r = el.getBoundingClientRect();
    return {{ x: r.x + r.width / 2, y: r.y + r.height / 2 }};
  }});
  if (!box) throw new Error("composer_not_found");
  await page.mouse.click(box.x, box.y);
  await sleep(150);
  // Clear any existing draft safely
  await page.keyboard.down("Control");
  await page.keyboard.press("a");
  await page.keyboard.up("Control");
  await page.keyboard.press("Backspace");
  await sleep(120);
  if (text) {{
    await page.keyboard.insertText(text);
    await sleep(250);
  }}
}}

async function clickSendButton(page) {{
  const btn = await page.evaluate(() => {{
    const candidates = [
      document.querySelector('#main footer button[aria-label*="发送"]'),
      document.querySelector('#main footer button[aria-label*="Send"]'),
      document.querySelector('#main footer span[data-icon="wds-ic-send-filled"]')?.closest("button"),
      document.querySelector('#main footer span[data-icon="send"]')?.closest("button"),
    ].filter(Boolean);
    for (const b of candidates) {{
      const r = b.getBoundingClientRect();
      if (r.width > 4 && r.height > 4) {{
        const cx = r.x + r.width / 2;
        const cy = r.y + r.height / 2;
        const inViewport = cx > 4 && cx < window.innerWidth - 4 && cy > 4 && cy < window.innerHeight - 4;
        return {{
          x: cx,
          y: cy,
          innerWidth: window.innerWidth,
          innerHeight: window.innerHeight,
          inViewport,
          aria: b.getAttribute("aria-label") || "",
        }};
      }}
    }}
    return null;
  }});
  if (btn && btn.inViewport) {{
    await page.mouse.click(btn.x, btn.y);
    return {{ ...btn, method: "mouse_click" }};
  }}
  // Narrow viewport fallback (e.g. Ego Lite ~700px pane clips the right-edge Send button):
  // Focus composer and press Enter (native WhatsApp Web send shortcut).
  const focused = await page.evaluate(() => {{
    const el =
      document.querySelector('#main footer div[contenteditable="true"][role="textbox"]') ||
      document.querySelector('#main footer div[contenteditable="true"]');
    if (!el) return false;
    el.focus();
    return true;
  }});
  if (!focused) throw new Error("send_button_clipped_and_composer_not_found");
  await sleep(100);
  await page.keyboard.press("Enter");
  return {{ ...(btn || {{}}), method: "composer_enter_viewport_clipped_fallback" }};
}}

export default async function main() {{
  const res = {{ ok: false, action: PARAMS.action, space_id: PARAMS.space_id }};
  const spaces = await listTaskSpaces();
  const target = spaces.find((s) => Number(s.id) === PARAMS.space_id) || spaces.find((s) => Number(s.id) > 0);
  if (!target) {{
    res.error = "no_non_space0";
    fs.writeFileSync(OUT_JSON, JSON.stringify(res, null, 2), "utf-8");
    return;
  }}
  let task;
  try {{
    task = await claimTaskSpace(target.id);
  }} catch {{
    task = await takeOverTaskSpace(target.id);
  }}

  if (PARAMS.action === "reap_tagged_tabs") {{
    const before = await task.tabs();
    const closed = [];
    for (const t of before || []) {{
      const u = String(t.url || "");
      const title = String(t.title || "");
      if (PARAMS.tag_marker && (u.includes(PARAMS.tag_marker) || title.includes(PARAMS.tag_marker))) {{
        try {{
          const pg = t.label ? task.page(t.label) : await task.adopt(t.page);
          await pg.close();
          closed.push({{ label: t.label || "", url: u, title }});
        }} catch (e) {{
          closed.push({{ label: t.label || "", url: u, error: String(e) }});
        }}
      }}
    }}
    await sleep(400);
    const after = await task.tabs();
    const remaining = (after || []).filter(
      (t) => PARAMS.tag_marker && (String(t.url || "").includes(PARAMS.tag_marker) || String(t.title || "").includes(PARAMS.tag_marker))
    );
    res.ok = remaining.length === 0;
    res.closed_verified = remaining.length === 0;
    res.closed = closed;
    res.remaining_count = remaining.length;
    res.tabs_before_count = (before || []).length;
    res.tabs_after_count = (after || []).length;
    fs.writeFileSync(OUT_JSON, JSON.stringify(res, null, 2), "utf-8");
    return;
  }}

  if (PARAMS.action === "quiesce_probe") {{
    const t0 = Date.now();
    const tabs1 = await task.tabs();
    const markerLeft1 = (tabs1 || []).filter(
      (t) => PARAMS.tag_marker && (String(t.url || "").includes(PARAMS.tag_marker) || String(t.title || "").includes(PARAMS.tag_marker))
    );
    await sleep(2500);
    const tabs2 = await task.tabs();
    const markerLeft2 = (tabs2 || []).filter(
      (t) => PARAMS.tag_marker && (String(t.url || "").includes(PARAMS.tag_marker) || String(t.title || "").includes(PARAMS.tag_marker))
    );
    res.ok = markerLeft1.length === 0 && markerLeft2.length === 0;
    res.quiescent = res.ok && (tabs1 || []).length === (tabs2 || []).length;
    res.residual_mutation_detected = !res.quiescent;
    res.elapsed_ms = Date.now() - t0;
    res.tab_count_t0 = (tabs1 || []).length;
    res.tab_count_t1 = (tabs2 || []).length;
    fs.writeFileSync(OUT_JSON, JSON.stringify(res, null, 2), "utf-8");
    return;
  }}

  const createdPages = [];
  try {{
    const beforeTabs = await task.tabs();
    res.tabs_before_count = (beforeTabs || []).length;

    const page = await task.newPage();
    createdPages.push(page);

    if (PARAMS.action === "slow_fencing_worker") {{
      const marker = PARAMS.tag_marker || "ahands-fence-canary";
      const html = `<html><head><title>${{marker}}</title></head><body data-marker="${{marker}}"><h1 id="st">running</h1><div id="ticks">0</div></body></html>`;
      const targetUrl = `https://example.com/?${{marker}}=1`;
      await page.goto(targetUrl, {{ waitUntil: "commit", timeout: 30000 }});
      await page.evaluate((m) => {{ document.title = m; }}, marker);
      res.tab_url = await page.url();
      res.tag_marker = marker;
      res.ok = true;
      fs.writeFileSync(OUT_JSON, JSON.stringify(res, null, 2), "utf-8");
      // Stay alive sleeping until externally terminated by Win32 Job Object!
      const waitMs = Math.max(15000, PARAMS.simulated_slow_ms || 45000);
      await sleep(waitMs);
      return;
    }}

    const waUrl = PARAMS.phone_digits
      ? `https://web.whatsapp.com/send?phone=${{PARAMS.phone_digits}}`
      : "https://web.whatsapp.com/";
    await page.goto(waUrl, {{ waitUntil: "commit", timeout: 60000 }});
    const rdy = await waitWaReady(page, 30);
    res.ready = rdy;

    if (PARAMS.action === "reconcile_readonly") {{
      await sleep(1500);
      const dom = await inspectDom(page);
      await page.screenshot({{ path: PARAMS.rec_png }});
      const needle = String(PARAMS.expected_bubble_text || "").trim();
      const matched = needle
        ? (dom.outgoing_tail || []).filter((m) => m.text.includes(needle) || m.full_text.includes(needle))
        : [];
      res.dom = dom;
      res.evidence_ref = PARAMS.rec_png;
      res.found_sent_evidence = matched.length > 0;
      res.matched_count = matched.length;
      res.matched_bubbles = matched;
      res.ok = true;
      return;
    }}

    if (PARAMS.draft_text) {{
      await setComposerText(page, PARAMS.draft_text);
    }}

    if (PARAMS.tamper_draft_after_prefill) {{
      await setComposerText(page, PARAMS.tamper_draft_after_prefill);
    }}

    if (PARAMS.switch_recipient_after_prefill) {{
      // Safely navigate away from approved recipient inside the same web.whatsapp.com window
      // without touching or marking read any real buyer or personal chat.
      await page.keyboard.press("Escape");
      await sleep(300);
      await page.keyboard.press("Escape");
      await sleep(600);
      res.switched_away_safely = true;
    }}

    const preDom = await inspectDom(page);
    await page.screenshot({{ path: PARAMS.pre_png }});
    res.pre_dom = preDom;
    res.pre_evidence_ref = PARAMS.pre_png;

    if (PARAMS.action === "verify_only") {{
      res.dispatched_click = false;
      res.ok = true;
      return;
    }}

    if (PARAMS.action === "prefill_and_send") {{
      const clicked = await clickSendButton(page);
      res.dispatched_click = true;
      res.clicked_button = clicked;
      if (PARAMS.skip_post_confirm) {{
        await sleep(500);
        res.simulated_disconnect_after_click = true;
        res.ok = true;
        return;
      }}
      await sleep(3000);
      const postDom = await inspectDom(page);
      await page.screenshot({{ path: PARAMS.post_png }});
      const needle = String(PARAMS.expected_bubble_text || PARAMS.draft_text || "").trim();
      const matched = needle
        ? (postDom.outgoing_tail || []).filter((m) => m.text.includes(needle) || m.full_text.includes(needle))
        : [];
      res.post_dom = postDom;
      res.post_evidence_ref = PARAMS.post_png;
      res.positive_delivery_confirmed = matched.length > 0;
      res.matched_count = matched.length;
      res.matched_bubbles = matched;
      res.ok = true;
      return;
    }}
  }} catch (err) {{
    res.error = String(err && err.stack ? err.stack : err);
  }} finally {{
    if (!PARAMS.keep_tab_open) {{
      for (const p of createdPages) {{
        try {{
          await p.close();
        }} catch {{}}
      }}
    }}
    try {{
      const afterTabs = await task.tabs();
      res.tabs_after_count = (afterTabs || []).length;
    }} catch {{}}
    fs.writeFileSync(OUT_JSON, JSON.stringify(res, null, 2), "utf-8");
  }}
}}
"""
        return self._run_mjs(mjs, session_name=session_name)

    def spawn_slow_fencing_worker(
        self,
        *,
        tag_marker: str,
        session_name: str,
        job_object: WindowsJobObject,
    ) -> tuple[subprocess.Popen[str], Path]:
        """Spawn a live slow Ego worker bound inside a real Win32 WindowsJobObject (for H3 stop-hand fencing test)."""
        self._seq += 1
        out_json = self.evidence_dir / f"slow_worker_{self._seq}.json"
        mjs_path = self.scratch_dir / f"slow_worker_{self._seq}_{uuid.uuid4().hex[:6]}.mjs"
        params = json.dumps({"space_id": self.space_id, "tag_marker": tag_marker}, ensure_ascii=False)
        mjs = f"""import fs from "node:fs";
const PARAMS = {params};
const OUT_JSON = "{out_json.resolve().as_posix()}";
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
export default async function main() {{
  const spaces = await listTaskSpaces();
  const target = spaces.find((s) => Number(s.id) === PARAMS.space_id) || spaces.find((s) => Number(s.id) > 0);
  let task;
  try {{ task = await claimTaskSpace(target.id); }} catch {{ task = await takeOverTaskSpace(target.id); }}
  const page = await task.newPage();
  await page.goto("https://example.com/?" + PARAMS.tag_marker + "=1", {{ waitUntil: "commit", timeout: 30000 }});
  await page.evaluate((m) => {{ document.title = m; }}, PARAMS.tag_marker);
  fs.writeFileSync(OUT_JSON, JSON.stringify({{ ok: true, spawned: true, tag_marker: PARAMS.tag_marker, url: await page.url() }}, null, 2), "utf-8");
  for (let i = 0; i < 60; i++) {{
    await sleep(1000);
    try {{
      await page.evaluate((n) => {{ document.body.setAttribute("data-tick", String(n)); }}, i);
    }} catch {{ break; }}
  }}
}}
"""
        mjs_path.write_text(mjs, encoding="utf-8")
        ego_bin = resolve_ego_browser_bin()
        sess = re.sub(r"[^a-z0-9-]+", "-", session_name.lower()).strip("-")[:60]
        file_url = "file:///" + mjs_path.resolve().as_posix().lstrip("/")
        cmd = [
            ego_bin,
            "nodejs",
            "--session",
            sess,
            "--timeout-ms",
            "120000",
            "-e",
            f"await (await import('{file_url}')).default()",
        ]
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=_CREATE_NO_WINDOW | _CREATE_NEW_PROCESS_GROUP,
        )
        job_object.assign_pid(proc.pid)
        return proc, out_json

    @staticmethod
    def build_triple_verify_result(
        live_dom: dict[str, Any],
        *,
        expected_identity_hint: str,
        target_ref: str,
        expected_content_sha256: str,
        simulate_unlogged_in: bool = False,
    ) -> dict[str, Any]:
        """Evaluate the 3 mandatory unattended write checks against live WhatsApp DOM state."""
        if simulate_unlogged_in or not live_dom.get("logged_in") or live_dom.get("qr_visible"):
            return {
                "ok": False,
                "logged_in_identity_ok": False,
                "recipient_anchor_ok": False,
                "draft_content_hash_ok": False,
                "error_code": "not_logged_in_or_qr_required",
                "observed_identity": live_dom.get("last_wid_md", ""),
            }
        obs_id = normalize_wa_identity(live_dom.get("last_wid_md", ""))
        id_ok = identity_matches_hint(obs_id, expected_identity_hint)
        rcpt_ok = recipient_matches_anchor(
            str(live_dom.get("header_text") or ""),
            list(live_dom.get("header_spans") or []),
            str(live_dom.get("composer_aria") or ""),
            target_ref,
        )
        obs_draft = str(live_dom.get("composer_text") or "").strip()
        obs_hash = _sha256_text(obs_draft) if obs_draft else ""
        draft_ok = bool(obs_hash) and (obs_hash == str(expected_content_sha256 or "").strip().lower())
        return {
            "ok": bool(id_ok and rcpt_ok and draft_ok),
            "logged_in_identity_ok": id_ok,
            "recipient_anchor_ok": rcpt_ok,
            "draft_content_hash_ok": draft_ok,
            "observed_identity": obs_id,
            "expected_identity_hint": expected_identity_hint,
            "observed_header": live_dom.get("header_text", ""),
            "expected_target_ref": target_ref,
            "observed_draft_sha256": obs_hash,
            "expected_content_sha256": expected_content_sha256,
        }
