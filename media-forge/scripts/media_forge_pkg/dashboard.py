"""Zero-daemon static HTML snapshot dashboard (`mf dashboard --open`) for Boss review & channel/ECPA visibility."""

from __future__ import annotations

import html
import webbrowser
from pathlib import Path
from typing import Any

from media_forge_pkg.config import ForgeConfig, _atomic_write_text
from media_forge_pkg.db import GlobalLedger, ProjectLedger, utc_now_iso
from media_forge_pkg.evolve import hygiene_audit, recharge_advisor
from media_forge_pkg.providers.governance import governance_scorecard, relay_pending


def _esc(val: Any) -> str:
    return html.escape("" if val is None else str(val), quote=True)


def _money(val: float | None) -> str:
    return "—" if val is None else f"¥{float(val):.2f}"


def _resolve_asset_uri(cfg: ForgeConfig, rel_path: str) -> str:
    p = Path(rel_path)
    if not p.is_absolute():
        base = cfg.project_root if cfg.project_root else cfg.state_dir
        p = (base / rel_path).resolve()
    return p.as_uri() if p.exists() else ""


def _collect_gallery(cfg: ForgeConfig, pl: ProjectLedger, *, limit: int = 24) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for a in pl.list_assets(limit=limit):
        uri = _resolve_asset_uri(cfg, str(a.get("rel_path") or ""))
        if not uri:
            continue
        items.append({
            "title": Path(str(a["rel_path"])).name,
            "uri": uri,
            "media_type": str(a.get("media_type") or "image"),
            "origin": str(a.get("origin_type") or ""),
            "track": str(a.get("track_id") or ""),
            "l1": bool(a.get("l1_passed", 1)),
            "l3": a.get("l3_score"),
            "risk": str(a.get("risk_notes") or ""),
            "created_at": str(a.get("created_at") or "")[:16].replace("T", " "),
        })
    # Also surface recent audit samples / contact sheets from ~/.media-forge/probe_cache
    probe_dir = cfg.home_dir / "probe_cache"
    if probe_dir.is_dir() and len(items) < limit:
        imgs = sorted(
            [p for p in probe_dir.iterdir() if p.is_file() and p.suffix.lower() in (".png", ".jpg", ".jpeg", ".webp") and not p.name.startswith("probe_ref_")],
            key=lambda p: p.stat().st_mtime, reverse=True,
        )
        for p in imgs[: max(0, limit - len(items))]:
            items.append({
                "title": p.name, "uri": p.resolve().as_uri(), "media_type": "image",
                "origin": "audit_sample", "track": "probe_cache", "l1": True, "l3": None, "risk": "",
                "created_at": "",
            })
    return items


def _render_pending_section(pending: dict[str, Any]) -> str:
    by_relay = pending.get("by_relay") or {}
    if not by_relay:
        return ""
    rows: list[str] = []
    audited_cnt = 0
    for rid, items in sorted(by_relay.items()):
        for it in items:
            audited = bool(it.get("audited"))
            if audited:
                audited_cnt += 1
            badge = '<span class="pill ok">AUDITED</span>' if audited else '<span class="pill warn">UNAUDITED</span>'
            cmd = str(it.get("approve_cmd") or "") if audited else f"mf relay audit {it['channel_id']} --max-budget-cny 1.0"
            rows.append(
                f"<tr><td><code>{_esc(rid)}</code></td><td><code>{_esc(it['channel_id'])}</code></td>"
                f"<td><code>{_esc(it['model'])}</code></td><td>{badge}</td>"
                f"<td>{_money(it.get('nominal_cost_cny'))}</td>"
                f'<td><button class="copy-btn" data-cmd="{_esc(cmd)}">复制</button> '
                f'<code class="cmd-preview" title="{_esc(cmd)}">{_esc(cmd)}</code></td></tr>'
            )
    open_attr = " open" if audited_cnt > 0 else ""
    total_cnt = int(pending.get("pending_channels_count") or 0)
    return (
        f'<details class="card"{open_attr}><summary class="sec-head" style="cursor:pointer;list-style:none">'
        f'<h2>待审与隔离渠道（已体检 {audited_cnt} / 总隔离 {total_cnt}）</h2>'
        f'<span class="pill {"ok" if audited_cnt else "warn"}">{"点击收起/展开" if audited_cnt else "点击展开查看隔离列表"}</span></summary>'
        '<div class="tbl-wrap" style="margin-top:10px"><table><thead><tr><th>Relay</th><th>Channel</th><th>Model</th>'
        '<th>Audit</th><th>Est Cost</th><th>Next Command</th></tr></thead>'
        f"<tbody>{''.join(rows)}</tbody></table></div></details>"
    )


def _render_channels_section(scorecard: dict[str, Any], recharge: dict[str, Any]) -> str:
    rows: list[str] = []
    for c in scorecard.get("active_channels") or []:
        st = str(c.get("status") or "verified")
        rst = str(c.get("relay_status") or "active")
        trust = str(c.get("pricing_trust") or "")
        cls = "ok" if (st == "verified" and rst == "active") else ("bad" if st in ("broken", "depleted", "degraded") or rst == "disabled" else "warn")
        appr = f"{round(float(c['approval_rate']) * 100)}%" if c.get("approval_rate") is not None else "—"
        l3 = f"{float(c['avg_l3_score']):.1f}" if c.get("avg_l3_score") is not None else "—"
        cap = _money(c.get("relay_daily_cap_cny"))
        rows.append(
            f'<tr data-state="{_esc(cls)}"><td><code>{_esc(c["channel"])}</code></td>'
            f'<td><code>{_esc(c["relay_id"])}</code> <span class="pill {cls}">{_esc(rst)}</span></td>'
            f'<td><span class="pill {cls}">{_esc(st)}</span></td><td><code>{_esc(trust)}</code></td>'
            f'<td>{_money(c.get("nominal_cost_cny"))}</td><td>{_money(c.get("ecpa_cny"))}</td>'
            f'<td>{appr}</td><td>{l3}</td><td>{int(c.get("runs") or 0)}</td><td>{cap}</td></tr>'
        )
    recs = recharge.get("recommendations") or []
    rec_html = ""
    if recs:
        li = "".join(
            f"<li><strong>{_esc(r.get('relay_id'))}</strong>: 建议小额充值 <strong>{_money(r.get('suggested_topup_cny'))}</strong>"
            f"（{_esc(r.get('reason'))}）</li>"
            for r in recs
        )
        rec_html = f'<div class="callout"><strong>小额充值建议</strong><ul>{li}</ul></div>'
    return (
        '<section class="card"><div class="sec-head"><h2>渠道健康与 30 天 ECPA 记分卡</h2>'
        '<div class="filters"><button class="flt active" data-flt="all">全部</button>'
        '<button class="flt" data-flt="ok">健康</button><button class="flt" data-flt="bad">异常/停用</button></div></div>'
        f"{rec_html}"
        '<div class="tbl-wrap"><table id="ch-tbl"><thead><tr><th>Channel</th><th>Relay</th><th>Status</th>'
        '<th>Pricing Trust</th><th>Nominal</th><th>ECPA</th><th>Pass%</th><th>L3</th><th>Runs</th><th>Daily Cap</th></tr></thead>'
        f"<tbody>{''.join(rows)}</tbody></table></div></section>"
    )


def _render_gallery_section(items: list[dict[str, Any]]) -> str:
    if not items:
        return '<section class="card"><h2>最近产出与审计样张</h2><p class="muted">当前项目与 probe_cache 暂无可预览样张。</p></section>'
    cards: list[str] = []
    for it in items:
        media_el = (
            f'<video src="{_esc(it["uri"])}" muted loop playsinline preload="metadata"></video>'
            if it["media_type"] == "video"
            else f'<img src="{_esc(it["uri"])}" alt="{_esc(it["title"])}" loading="lazy" class="zoomable">'
        )
        l3_pill = f'<span class="pill ok">L3 {it["l3"]}</span>' if it["l3"] is not None else ""
        l1_pill = '<span class="pill ok">L1</span>' if it["l1"] else '<span class="pill bad">L1 FAIL</span>'
        risk_el = f'<div class="risk">⚠ {_esc(it["risk"])}</div>' if it["risk"] else ""
        cards.append(
            f'<figure class="thumb">{media_el}<figcaption>'
            f'<div class="t-name" title="{_esc(it["title"])}">{_esc(it["title"])}</div>'
            f'<div class="t-meta">{l1_pill}{l3_pill}<span class="pill">{_esc(it["origin"] or it["media_type"])}</span></div>'
            f'{risk_el}</figcaption></figure>'
        )
    return f'<section class="card"><h2>最近产出与审计样张（点击图片放大）</h2><div class="gallery">{"".join(cards)}</div></section>'


_CSS = """
:root{--bg:#f6f7f9;--card:#fff;--ink:#14181f;--muted:#5c6675;--line:#e3e7ee;--ok:#127a46;--okbg:#e8f7ef;--warn:#9a5b00;--warnbg:#fff5e0;--bad:#b42318;--badbg:#feece9;--acc:#1d4ed8}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font:14px/1.55 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif}
main{max-width:1280px;margin:0 auto;padding:24px 20px 56px}
header{display:flex;justify-content:space-between;align-items:baseline;flex-wrap:wrap;gap:12px;margin-bottom:20px}
h1{margin:0;font-size:20px;font-weight:700;letter-spacing:-.01em}h2{margin:0 0 12px;font-size:15px;font-weight:650}
.muted{color:var(--muted);font-size:13px}.kpis{display:grid;grid-template-columns:repeat(auto-fit,minmax(210px,1fr));gap:12px;margin-bottom:18px}
.kpi,.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:16px}
.card{margin-bottom:16px}.kpi-v{font-size:22px;font-weight:700;margin:4px 0}.bar{height:6px;background:var(--line);border-radius:99px;overflow:hidden;margin-top:8px}.bar>i{display:block;height:100%;background:var(--acc)}
.sec-head{display:flex;justify-content:space-between;align-items:center;gap:12px;flex-wrap:wrap;margin-bottom:10px}.sec-head h2{margin:0}
.tbl-wrap{overflow-x:auto}table{width:100%;border-collapse:collapse;font-size:13px}
th,td{text-align:left;padding:8px 10px;border-bottom:1px solid var(--line);white-space:nowrap}th{color:var(--muted);font-weight:600;font-size:12px}
code{font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;font-size:12px}.cmd-preview{color:var(--muted);max-width:220px;display:inline-block;overflow:hidden;text-overflow:ellipsis;vertical-align:middle}
.pill{display:inline-block;padding:2px 7px;border-radius:99px;font-size:11px;font-weight:600;background:#eef1f6;color:var(--muted);margin-right:4px}
.pill.ok{background:var(--okbg);color:var(--ok)}.pill.warn{background:var(--warnbg);color:var(--warn)}.pill.bad{background:var(--badbg);color:var(--bad)}
.alerts{background:var(--badbg);border:1px solid #f6c2bc;color:var(--bad);border-radius:10px;padding:12px 16px;margin-bottom:16px;font-size:13px}.alerts ul{margin:6px 0 0;padding-left:18px}
.callout{background:var(--warnbg);border:1px solid #f4d898;color:var(--warn);border-radius:8px;padding:10px 14px;margin-bottom:12px;font-size:13px}.callout ul{margin:4px 0 0;padding-left:18px}
.filters{display:flex;gap:6px}.flt,.copy-btn{border:1px solid var(--line);background:#fff;border-radius:6px;padding:4px 10px;font-size:12px;cursor:pointer;color:var(--ink)}
.flt.active{background:var(--ink);color:#fff;border-color:var(--ink)}.copy-btn:hover{border-color:var(--acc);color:var(--acc)}
.gallery{display:grid;grid-template-columns:repeat(auto-fill,minmax(210px,1fr));gap:12px}
.thumb{margin:0;border:1px solid var(--line);border-radius:8px;overflow:hidden;background:#fafbfc}
.thumb img,.thumb video{width:100%;height:160px;object-fit:cover;display:block;cursor:pointer;background:#e9edf3}
.thumb figcaption{padding:8px 10px}.t-name{font-size:12px;font-weight:600;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;margin-bottom:4px}
.risk{margin-top:4px;font-size:11px;color:var(--warn)}
dialog#lb{border:none;border-radius:10px;padding:8px;max-width:92vw;max-height:92vh;background:#111}dialog#lb::backdrop{background:rgba(0,0,0,.72)}dialog#lb img{max-width:88vw;max-height:86vh;display:block}
"""

_JS = """
document.querySelectorAll('.copy-btn').forEach(b=>b.addEventListener('click',()=>{navigator.clipboard.writeText(b.dataset.cmd).then(()=>{const t=b.textContent;b.textContent='已复制';setTimeout(()=>b.textContent=t,1200)})}));
document.querySelectorAll('.flt').forEach(b=>b.addEventListener('click',()=>{document.querySelectorAll('.flt').forEach(x=>x.classList.remove('active'));b.classList.add('active');const f=b.dataset.flt;document.querySelectorAll('#ch-tbl tbody tr').forEach(r=>{r.style.display=(f==='all'||r.dataset.state===f)?'':'none'})}));
const lb=document.getElementById('lb'),lbi=document.getElementById('lbi');
document.querySelectorAll('.zoomable').forEach(im=>im.addEventListener('click',()=>{lbi.src=im.src;lb.showModal()}));
lb.addEventListener('click',()=>lb.close());
"""


def generate_dashboard(
    cfg: ForgeConfig,
    gl: GlobalLedger,
    pl: ProjectLedger,
    *,
    out_path: Path | None = None,
    days: int = 30,
    gallery_limit: int = 24,
    open_browser: bool = False,
) -> dict[str, Any]:
    """Render an offline, zero-daemon HTML visual dashboard for channels, ECPA, pending relays, and recent gallery."""
    hyg = hygiene_audit(cfg, gl, pl)
    scorecard = governance_scorecard(cfg, gl, days=days)
    pending = relay_pending(cfg, gl)
    recharge = recharge_advisor(cfg, gl, days=days)
    gallery = _collect_gallery(cfg, pl, limit=gallery_limit)

    budgets = cfg.budgets_cny
    daily_pct = min(100.0, (float(hyg["daily_spend_cny"]) / max(0.01, budgets["daily_hard"])) * 100.0)
    monthly_pct = min(100.0, (float(hyg["monthly_spend_cny"]) / max(0.01, budgets["monthly_soft"])) * 100.0)
    alerts = list(hyg.get("alerts") or []) + list(hyg.get("issues") or [])
    alerts_html = (
        '<div class="alerts"><strong>当前运行告警</strong><ul>' + "".join(f"<li>{_esc(a)}</li>" for a in alerts) + "</ul></div>"
        if alerts else ""
    )

    body = (
        f"<header><h1>Media Forge · 视觉与渠道快照看板</h1>"
        f'<div class="muted">项目: <code>{_esc(cfg.project_name)}</code> · 窗口: {days}d · 生成于 {_esc(utc_now_iso()[:19].replace("T", " "))} UTC</div></header>'
        f"{alerts_html}"
        '<section class="kpis">'
        f'<div class="kpi"><div class="muted">今日已花 / 硬顶</div><div class="kpi-v">{_money(hyg["daily_spend_cny"])} / {_money(budgets["daily_hard"])}</div><div class="bar"><i style="width:{daily_pct:.1f}%"></i></div></div>'
        f'<div class="kpi"><div class="muted">本月已花 / 软提醒</div><div class="kpi-v">{_money(hyg["monthly_spend_cny"])} / {_money(budgets["monthly_soft"])}</div><div class="bar"><i style="width:{monthly_pct:.1f}%"></i></div></div>'
        f'<div class="kpi"><div class="muted">活跃渠道 / 隔离待审</div><div class="kpi-v">{scorecard["active_channels_count"]} / {scorecard["quarantined_count"]}</div><div class="muted">退化 {len(scorecard["quality_degraded"])} · 低效 {len(scorecard["cost_inefficient"])}</div></div>'
        f'<div class="kpi"><div class="muted">在途视频任务 / 告警</div><div class="kpi-v">{hyg["pending_async_jobs"]} / {len(alerts)}</div><div class="muted">{"系统健康" if hyg["healthy"] else "需排查"}</div></div>'
        "</section>"
        f"{_render_pending_section(pending)}"
        f"{_render_gallery_section(gallery)}"
        f"{_render_channels_section(scorecard, recharge)}"
        '<dialog id="lb"><img id="lbi" alt="preview"></dialog>'
    )
    html_doc = (
        '<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        f"<title>Media Forge Dashboard · {_esc(cfg.project_name)}</title>"
        f"<style>{_CSS}</style></head><body><main>{body}</main><script>{_JS}</script></body></html>"
    )

    target = cfg.enforce_write_fence(out_path) if out_path else (cfg.state_dir / "dashboard.html")
    _atomic_write_text(target, html_doc)
    opened = bool(webbrowser.open(target.resolve().as_uri())) if open_browser else False
    return {
        "dashboard_path": str(target.resolve()),
        "opened": opened,
        "summary": {
            "active_channels": scorecard["active_channels_count"],
            "quarantined_channels": scorecard["quarantined_count"],
            "gallery_items": len(gallery),
            "alerts": len(alerts),
        },
    }
