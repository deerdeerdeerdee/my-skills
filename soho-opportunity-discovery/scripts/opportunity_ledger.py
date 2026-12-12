#!/usr/bin/env python3
# /// script
# requires-python = ">=3.12"
# dependencies = []
# ///
"""Portable SOHO Opportunity Discovery ledger, merger, drift-auditor & CSV exporter.

Zero third-party dependencies. Designed to work identically across Windows/macOS/Linux
and across Antigravity, Claude Code, Codex, and DeepSeek Harness.
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import json
import re
import sys
from pathlib import Path
from typing import Any

DEFAULT_SECTORS: list[dict[str, Any]] = [
    {"sector_id": "S01", "name": "3C/商用硬件与办公/直播/机房非电周边", "china_belts": "深圳华强北/宝安/龙华、东莞、慈溪/宁波"},
    {"sector_id": "S02", "name": "精密五金、小批CNC/钣金、工业模切与产线耗材", "china_belts": "东莞长安/松山湖、深圳、昆山/苏州、宁波/温州、常州"},
    {"sector_id": "S03", "name": "功能织带、车缝工装包、EVA/箱包与高端宠物用品", "china_belts": "东莞虎门/石碣/道滘、广州狮岭、平湖、河北白沟、浙江平阳"},
    {"sector_id": "S04", "name": "建材卫浴、适老无障碍五金、商业照明机械件与酒店器具", "china_belts": "佛山顺德/南海、中山古镇/小榄、潮州/揭阳、温州、台州"},
    {"sector_id": "S05", "name": "新能源（光伏/热泵/储能/EV充电桩）非电安装与运维配套", "china_belts": "珠三角、江浙、河北、山东"},
    {"sector_id": "S06", "name": "商用门店高复购专业耗材与工具（美业/纹身/汽美/普拉提/宠美/理发咖啡）", "china_belts": "广州、深圳、阳江、江门、义乌、青岛"},
    {"sector_id": "S07", "name": "活动演出、展会搭建、零售陈列与婚礼策划非电道具/防盗件", "china_belts": "广东、浙江绍兴/义乌、江苏、佛山南海"},
    {"sector_id": "S08", "name": "高溢价兴趣圈层装备配件（房车越野/骑行/马术/垂钓/水上/射箭/高尔夫）", "china_belts": "珠三角、浙江永康/宁波/台州、山东威海、江苏"},
    {"sector_id": "S09", "name": "3D打印、模型手工、木工/汽修/DIY工坊专用耗材、夹具与收纳", "china_belts": "深圳、东莞、永康、台州、丹阳、温州乐清"},
    {"sector_id": "S10", "name": "农业温室、园林园艺、兽医诊所、冷链仓储非医疗专用易损件", "china_belts": "山东寿光、河北邯郸/安平/任县、浙江台州、珠三角"},
    {"sector_id": "S11", "name": "高工艺壁垒特种功能包装与精品结构盒（严禁低价素盒）", "china_belts": "东莞厚街/长安、深圳、温州苍南、义乌、广州"},
    {"sector_id": "S12", "name": "全网跨界发散冷门高溢价黑马（声学/乐器/实验室非电/特种防护等）", "china_belts": "山东临沂、江苏黄桥、河南郑州、珠三角、华东"},
    {"sector_id": "S13", "name": "隐秘/羞耻感/小众亚文化高暴利合规蓝海（隐私护理/宠物殡葬/非电亲密等）", "china_belts": "连云港灌云、山东曹县、福建德化、潮州、东莞、汕头、义乌"},
    {"sector_id": "S14", "name": "全国非珠三角特色垄断产业带黑马（丹阳/许昌/青岛/安平/德化/南通/诸暨/鹿邑等）", "china_belts": "丹阳、许昌、青岛、鹿邑、安平、德化、诸暨、南通、永康"},
    {"sector_id": "S15", "name": "商用保洁物业、商用餐饮设备非电易损件与中小型3PL仓储周转耗材", "china_belts": "安徽潜山源潭、河北清河/大城、广州番禺、浙江台州、东莞"},
    {"sector_id": "S16", "name": "体育俱乐部（匹克球/网球/板球）、运动康复非器械、高端庭院与精品民宿配套", "china_belts": "福建晋江/泉州、广东阳江、山东无棣、浙江临海/永康"},
]

IDENTITY_ANCHOR_REDLINES: dict[str, str] = {
    "role": "个人外贸 SOHO，专供海外大 C 小 B（线下小 B + 海外本土电商卖家与独立站品牌；自己不开电商平台 C 端店铺，但做海外本土电商卖家的供应商）",
    "explicit_non_goals": "绝不开 Amazon/Etsy/Shopee/Ozon/Temu 平台 C 端店铺，不做纯 C 端零售运营，不囤海外仓",
    "data_boundary": "电商/平台差评/海关/宏观数据只作选品与找买家情报，绝不因宏观中国份额高就误杀微观大 C 小 B 机会",
    "standalone_site_boundary": "独立站现阶段作 B2B/大 C 小 B 信任门面；后期自营独立站须单独立项，不与 SOHO 供货混淆",
    "outreach_redlines": "禁新号冷发 IG DM、禁零售客服 WA 群发、禁乱许免费样、发信必核供方角色并回读原始单板块报告",
}

# Positive-drift patterns (must NOT trigger inside explicit prohibition/checklist contexts)
DRIFT_RULES: list[tuple[str, re.Pattern[str], re.Pattern[str]]] = [
    (
        "self_retail_platform",
        re.compile(r"(可走\s*DTC\s*官网公开卖|自己开.{0,6}(亚马逊|Amazon|Ozon|Shopee|Etsy|Temu|店铺)|入驻.{0,6}(Ozon|Wildberries|Shopee|Amazon|Etsy).{0,6}(卖货|开店)|自建.{0,4}DTC.{0,4}零售)", re.I),
        re.compile(r"(绝不|严禁|不做|0\s*处|不走|不建议|非自营|淘汰|禁止)"),
    ),
    (
        "cold_ig_dm",
        re.compile(r"(Instagram.{0,18}(发\s*\d+\s*条|DM|私信)|发\s*\d+\s*条.{0,6}IG\s*DM|冷发\s*IG\s*DM)", re.I),
        re.compile(r"(严禁|禁止|0\s*新号|0\s*处|不私信|剔除|清除|停止|绝不|无冷)"),
    ),
    (
        "reversed_supplier_role",
        re.compile(r"(we['’]?re\s+looking\s+for\s+a\s+supplier|looking\s+for\s+a\s+supplier\s+for)", re.I),
        re.compile(r"(严禁|写反|反例|不要写|禁止)"),
    ),
    (
        "free_sample_violation",
        re.compile(r"(happy\s+to\s+send\s+you\s+a\s+free\s+sample|send\s+you\s+a\s+sample\s+to\s+test\.?\s*no\s+commitment|免费寄样给客户)", re.I),
        re.compile(r"(严禁|禁止|0\s*主动|不乱许|0\s*免费|绝不|不承诺)"),
    ),
    (
        "macro_share_kill",
        re.compile(r"(因.{0,8}中国份额.{0,8}(已高|饱和).{0,8}(枪毙|放弃|不能做))", re.I),
        re.compile(r"(严禁|绝不|不因|0\s*处|并非|非宏观)"),
    ),
]


def load_ledger(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def save_ledger(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    data["updated_at"] = dt.date.today().isoformat()
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def cmd_init(args: argparse.Namespace) -> int:
    path = Path(args.ledger)
    if path.exists():
        data = load_ledger(path)
    else:
        data = {
            "schema_version": 2,
            "owner": args.owner or "SOHO Operator",
            "updated_at": dt.date.today().isoformat(),
            "identity_anchor_redlines": dict(IDENTITY_ANCHOR_REDLINES),
            "sectors": [],
        }

    data.setdefault("schema_version", 2)
    data.setdefault("identity_anchor_redlines", dict(IDENTITY_ANCHOR_REDLINES))
    existing = {s["sector_id"] for s in data.get("sectors", []) if isinstance(s, dict) and "sector_id" in s}
    added = 0
    for sec in DEFAULT_SECTORS:
        if sec["sector_id"] not in existing:
            data["sectors"].append(
                {
                    "sector_id": sec["sector_id"],
                    "name": sec["name"],
                    "china_belts": sec["china_belts"],
                    "status": "unexplored",
                    "already_explored_skus": [],
                    "opportunities": [],
                }
            )
            added += 1
    save_ledger(path, data)
    out = {"ok": True, "ledger": str(path), "sectors": len(data["sectors"]), "added": added}
    print(json.dumps(out, ensure_ascii=False))
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    data = load_ledger(Path(args.ledger))
    sectors = data.get("sectors", [])
    rows = []
    tot_opp = 0
    tier_counts = {"S": 0, "A": 0, "B": 0, "other": 0}
    for s in sectors:
        opps = s.get("opportunities", [])
        tot_opp += len(opps)
        stiers = {"S": 0, "A": 0, "B": 0}
        for o in opps:
            t = str(o.get("tier") or "").strip().upper()[:1]
            if t in stiers:
                stiers[t] += 1
                tier_counts[t] += 1
            else:
                tier_counts["other"] += 1
        rows.append(
            {
                "sector_id": s.get("sector_id"),
                "name": s.get("name"),
                "status": s.get("status"),
                "opportunities": len(opps),
                "S": stiers["S"],
                "A": stiers["A"],
                "B": stiers["B"],
            }
        )
    summary = {
        "updated_at": data.get("updated_at"),
        "sector_count": len(sectors),
        "total_opportunities": tot_opp,
        "tiers": tier_counts,
        "sectors": rows,
    }
    if args.json:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    else:
        print(f"Ledger updated={summary['updated_at']} | sectors={len(sectors)} | opportunities={tot_opp} | tiers={tier_counts}")
        for r in rows:
            print(f"  {r['sector_id']:4s} | {str(r['status']):26s} | opps={r['opportunities']:2d} (S={r['S']} A={r['A']} B={r['B']}) | {r['name']}")
    return 0


def _extract_opportunities_from_file(input_path: Path) -> list[dict[str, Any]]:
    raw = input_path.read_text(encoding="utf-8")
    if input_path.suffix.lower() == ".json":
        parsed = json.loads(raw)
        if isinstance(parsed, list):
            return [x for x in parsed if isinstance(x, dict)]
        if isinstance(parsed, dict) and isinstance(parsed.get("opportunities"), list):
            return [x for x in parsed["opportunities"] if isinstance(x, dict)]
        raise ValueError("JSON input must be a list of opportunity dicts or {'opportunities': [...]}")

    # Extract fenced ```json ... ``` blocks from Markdown
    blocks = re.findall(r"```json\s*(.*?)\s*```", raw, re.S | re.I)
    out: list[dict[str, Any]] = []
    for blk in blocks:
        try:
            parsed = json.loads(blk)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, list):
            out.extend(x for x in parsed if isinstance(x, dict))
        elif isinstance(parsed, dict) and isinstance(parsed.get("opportunities"), list):
            out.extend(x for x in parsed["opportunities"] if isinstance(x, dict))
    return out


def cmd_merge(args: argparse.Namespace) -> int:
    ledger_path = Path(args.ledger)
    data = load_ledger(ledger_path)
    incoming = _extract_opportunities_from_file(Path(args.input))
    smap = {s["sector_id"]: s for s in data.get("sectors", [])}

    inserted = 0
    updated = 0
    skipped = 0
    for item in incoming:
        sid = str(item.get("sector_id") or args.sector or "").strip()
        sku_id = str(item.get("sku_id") or "").strip()
        name = str(item.get("name") or "").strip()
        if not sid or sid not in smap or not (sku_id or name):
            skipped += 1
            continue
        sec = smap[sid]
        opps = sec.setdefault("opportunities", [])
        match_idx = None
        for idx, cur in enumerate(opps):
            if sku_id and str(cur.get("sku_id") or "").strip() == sku_id:
                match_idx = idx
                break
            if name and str(cur.get("name") or "").strip() == name:
                match_idx = idx
                break
        if match_idx is not None:
            opps[match_idx].update(item)
            updated += 1
        else:
            opps.append(item)
            inserted += 1
        if args.sector_status:
            sec["status"] = args.sector_status

    save_ledger(ledger_path, data)
    res = {"ok": True, "inserted": inserted, "updated": updated, "skipped": skipped}
    print(json.dumps(res, ensure_ascii=False))
    return 0


def audit_markdown_text(text: str, filename: str = "") -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    lines = text.splitlines()
    for lineno, line in enumerate(lines, start=1):
        for rule_id, pat, neg_pat in DRIFT_RULES:
            for m in pat.finditer(line):
                ctx_start = max(0, m.start() - 30)
                ctx_end = min(len(line), m.end() + 30)
                ctx = line[ctx_start:ctx_end]
                if neg_pat.search(ctx):
                    continue
                findings.append(
                    {
                        "file": filename,
                        "line": lineno,
                        "rule": rule_id,
                        "match": m.group(0),
                        "context": ctx.strip(),
                    }
                )
    # Check mechanical copy-paste of "¥8k" / "¥8,000" across >= 8 table rows
    mech_8k = [
        i + 1
        for i, ln in enumerate(lines)
        if ln.strip().startswith("|") and re.search(r"¥\s*8[,，]?000|¥\s*8k", ln, re.I)
    ]
    if len(mech_8k) >= 8:
        findings.append(
            {
                "file": filename,
                "line": mech_8k[0],
                "rule": "mechanical_8k_budget",
                "match": f"{len(mech_8k)} table rows repeat ¥8k/¥8,000",
                "context": "Suspicious uniform ¥8k budget across many rows; verify per-item real trial cost.",
            }
        )
    return findings


def cmd_audit_drift(args: argparse.Namespace) -> int:
    target = Path(args.path)
    files = sorted(target.rglob("*.md")) if target.is_dir() else [target]
    all_findings: list[dict[str, Any]] = []
    for fp in files:
        if not fp.is_file():
            continue
        txt = fp.read_text(encoding="utf-8", errors="ignore")
        all_findings.extend(audit_markdown_text(txt, str(fp)))
    report = {"files_checked": len(files), "finding_count": len(all_findings), "findings": all_findings}
    print(json.dumps(report, ensure_ascii=False, indent=2))
    if args.strict and all_findings:
        return 1
    return 0


def cmd_export_csv(args: argparse.Namespace) -> int:
    data = load_ledger(Path(args.ledger))
    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    fields = [
        "sector_id",
        "sector_name",
        "sku_id",
        "name",
        "tier",
        "status",
        "china_belt",
        "target_markets",
        "buyer_type",
        "real_trial_cost_rmb",
        "est_order_usd",
        "est_net_profit_rmb",
        "cycle_weeks",
        "source_report",
    ]
    tier_filter = {t.strip().upper() for t in (args.tiers or "").split(",") if t.strip()}
    count = 0
    with out_path.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        for sec in data.get("sectors", []):
            for opp in sec.get("opportunities", []):
                t = str(opp.get("tier") or "").strip().upper()[:1]
                if tier_filter and t not in tier_filter:
                    continue
                row = {k: opp.get(k, "") for k in fields}
                row["sector_id"] = sec.get("sector_id", "")
                row["sector_name"] = sec.get("name", "")
                w.writerow(row)
                count += 1
    print(json.dumps({"ok": True, "out": str(out_path), "rows": count}, ensure_ascii=False))
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Portable SOHO Opportunity Discovery ledger & anti-drift CLI.")
    sub = p.add_subparsers(dest="cmd", required=True)

    p_init = sub.add_parser("init", help="Initialize or upgrade a 16-sector MECE exploration ledger.")
    p_init.add_argument("--ledger", required=True, help="Path to exploration-ledger.json")
    p_init.add_argument("--owner", default="", help="Optional owner name")
    p_init.set_defaults(func=cmd_init)

    p_st = sub.add_parser("status", help="Show sector coverage and opportunity tier stats.")
    p_st.add_argument("--ledger", required=True, help="Path to exploration-ledger.json")
    p_st.add_argument("--json", action="store_true", help="Output JSON")
    p_st.set_defaults(func=cmd_status)

    p_m = sub.add_parser("merge", help="Safely merge deduplicated opportunities from JSON or Markdown ```json blocks.")
    p_m.add_argument("--ledger", required=True, help="Path to exploration-ledger.json")
    p_m.add_argument("--input", required=True, help="JSON or Markdown file containing opportunities")
    p_m.add_argument("--sector", default="", help="Default sector_id if omitted in entries")
    p_m.add_argument("--sector-status", default="", help="Optional status to set on touched sectors")
    p_m.set_defaults(func=cmd_merge)

    p_ad = sub.add_parser("audit-drift", help="0-Token deterministic anti-drift scanner for Markdown reports.")
    p_ad.add_argument("--path", required=True, help="Markdown file or directory to scan")
    p_ad.add_argument("--strict", action="store_true", help="Exit 1 if any drift findings are detected")
    p_ad.set_defaults(func=cmd_audit_drift)

    p_ex = sub.add_parser("export-csv", help="Export opportunities from ledger to UTF-8-SIG CSV.")
    p_ex.add_argument("--ledger", required=True, help="Path to exploration-ledger.json")
    p_ex.add_argument("--out", required=True, help="Destination CSV path")
    p_ex.add_argument("--tiers", default="", help="Optional comma-separated tier filter, e.g. S,A")
    p_ex.set_defaults(func=cmd_export_csv)
    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
