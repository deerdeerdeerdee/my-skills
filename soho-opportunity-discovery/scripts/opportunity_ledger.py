#!/usr/bin/env python3
# /// script
# requires-python = ">=3.12"
# dependencies = []
# ///
"""Portable SOHO Opportunity Discovery ledger, physical-sanity auditor, salvage filter & anti-drift CLI (v3).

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
    "engineering_sanity_boundary": "严禁为凑低关税把刚性/承重/精密定位/耐磨金属功能件降级成塑料；必须核算实重体积、中国同行海外直发地板价与零开模公模起步方案",
    "standalone_site_boundary": "独立站现阶段作 B2B/大 C 小 B 信任门面；后期自营独立站须单独立项，不与 SOHO 供货混淆",
    "outreach_redlines": "实名邮箱/商业WA/Telegram/LinkedIn/表单平级直达KP；禁新号冷发 IG DM、禁零售客服 WA 群发、禁乱许免费样、发信必核供方角色并回读原始单板块报告",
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
        re.compile(r"(严禁|禁止|0\s*主动|0\s*处|不乱许|0\s*免费|绝不|不承诺)"),
    ),
    (
        "macro_share_kill",
        re.compile(r"(因.{0,8}中国份额.{0,8}(已高|饱和).{0,8}(枪毙|放弃|不能做))", re.I),
        re.compile(r"(严禁|绝不|不因|0\s*处|并非|非宏观)"),
    ),
    (
        "plastic_downgrade_for_tariff",
        re.compile(
            r"((改用|换成|改为|替换为).{0,14}(PA66|工程塑料|塑料|尼龙|ABS|PP).{0,22}(避开?|规避|绕开|免除|降低).{0,12}(232|关税|反倾销|铝税|钢铝税)"
            r"|(PA66|工程塑料|塑料).{0,8}(定位销|bench\s*dog|精密夹具).{0,20}(避开?|规避|套用?).{0,12}(税|HS))",
            re.I,
        ),
        re.compile(r"(严禁|禁止|绝不|不可|错误|反例|淘汰|废品|切忌)"),
    ),
]

AIR_SHIPPING_RE = re.compile(r"(\bair\b|\bexpress\b|\bdhl\b|\bups\b|\bfedex\b|空派|空运|国际快递|小包直发)", re.I)
PLASTIC_TARIFF_DOWNGRADE_RE = re.compile(
    r"((改用|换成|改为|替换为|采用).{0,14}(PA66|工程塑料|塑料|尼龙|ABS|PP).{0,24}(避开?|规避|绕开|免除|降低|套用?).{0,14}(232|301|关税|反倾销|铝|钢)"
    r"|(PA66|塑料|尼龙).{0,10}(木工定位销|精密定位销|bench\s*dog|CNC\s*夹具))",
    re.I,
)
NEGATION_RE = re.compile(r"(严禁|禁止|绝不|不可|不得|淘汰|废品|反例)")
RECURRING_HINT_RE = re.compile(r"(耗材|替换|易损|补货|consumable|refill|blade|nozzle|lens|cloth|strip|wipe|pad|月复购|季复购)", re.I)


def _to_float(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        return float(val)
    s = str(val).strip()
    if not s or s.lower() in {"null", "none", "n/a", "待查", "未知"}:
        return None
    cleaned = re.sub(r"[¥$£€,，\s]", "", s)
    m = re.search(r"-?\d+(?:\.\d+)?", cleaned)
    return float(m.group(0)) if m else None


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
            "schema_version": 3,
            "owner": args.owner or "SOHO Operator",
            "updated_at": dt.date.today().isoformat(),
            "identity_anchor_redlines": dict(IDENTITY_ANCHOR_REDLINES),
            "sectors": [],
        }

    data["schema_version"] = max(int(data.get("schema_version") or 2), 3)
    redlines = data.setdefault("identity_anchor_redlines", {})
    for k, v in IDENTITY_ANCHOR_REDLINES.items():
        redlines.setdefault(k, v)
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
        if isinstance(parsed, dict):
            if isinstance(parsed.get("opportunities"), list):
                return [x for x in parsed["opportunities"] if isinstance(x, dict)]
            if isinstance(parsed.get("sectors"), list):
                out_ledger: list[dict[str, Any]] = []
                for sec in parsed["sectors"]:
                    if not isinstance(sec, dict):
                        continue
                    sid = sec.get("sector_id", "")
                    for opp in sec.get("opportunities", []) or []:
                        if isinstance(opp, dict):
                            item = dict(opp)
                            item.setdefault("sector_id", sid)
                            out_ledger.append(item)
                return out_ledger
        raise ValueError("JSON input must be a list of opportunity dicts, {'opportunities': [...]}, or an exploration ledger")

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


def evaluate_opportunity_sanity(
    item: dict[str, Any],
    *,
    max_small_b_shipment_kg: float = 1500.0,
    warn_shipment_kg: float = 800.0,
    min_air_value_density_rmb_cbm: float = 15000.0,
    max_air_volumetric_ratio: float = 2.5,
    max_air_dim_cm: float = 90.0,
    max_first_order_mold_rmb: float = 2000.0,
    require_competitor_floor: bool = False,
) -> dict[str, Any]:
    """Deterministic 0-Token physical & commercial sanity gate for a single SKU candidate."""
    sku_id = str(item.get("sku_id") or item.get("track_id") or item.get("id") or "UNKNOWN").strip()
    name = str(item.get("name") or item.get("title") or "").strip()
    tier = str(item.get("tier") or "").strip().upper()[:1]

    hard_fails: list[dict[str, str]] = []
    warnings: list[dict[str, str]] = []

    unit_weight_kg = _to_float(item.get("unit_weight_kg"))
    unit_cbm = _to_float(item.get("unit_cbm"))
    max_dim_cm = _to_float(item.get("max_dim_cm") or item.get("max_length_cm"))
    trial_qty = _to_float(item.get("trial_qty") or item.get("moq_sets"))
    repeat_qty = _to_float(item.get("repeat_qty") or item.get("reorder_qty"))
    factory_cost_rmb = _to_float(item.get("factory_cost_rmb") or item.get("unit_cost_rmb") or item.get("exw_rmb"))
    est_net_profit_rmb = _to_float(item.get("est_net_profit_rmb") or item.get("trial_net_profit_rmb"))
    mold_rmb = _to_float(item.get("first_order_mold_rmb") or item.get("mold_cost_rmb"))
    shipping_mode = str(item.get("shipping_mode") or item.get("logistics_mode") or "").strip()
    bulk_container_ok = bool(item.get("bulk_container_ok", False))

    # 1. Shipment tonnage sanity (catches 1,000 sets x 15 kg = 15 metric tons raw-material illusion)
    max_qty = max(q for q in [trial_qty, repeat_qty] if q is not None) if any(q is not None for q in [trial_qty, repeat_qty]) else None
    total_shipment_kg = round(unit_weight_kg * max_qty, 2) if (unit_weight_kg is not None and max_qty is not None) else _to_float(item.get("total_shipment_kg"))
    if total_shipment_kg is not None and not bulk_container_ok:
        if total_shipment_kg > max_small_b_shipment_kg:
            hard_fails.append(
                {
                    "rule": "tonnage_illusion",
                    "detail": f"单批总重 {total_shipment_kg} kg (> {max_small_b_shipment_kg} kg)，已跨入整柜大宗原料盘，海外买家通常直接采母卷/原料而非小 B 预裁套件",
                }
            )
        elif total_shipment_kg > warn_shipment_kg:
            warnings.append(
                {
                    "rule": "high_shipment_weight",
                    "detail": f"单批总重 {total_shipment_kg} kg (> {warn_shipment_kg} kg)，须核实目标小 B 真实单次吞吐量与海运拼箱卸货条件",
                }
            )

    # 2. Air-freight volumetric / oversize / value-density trap (catches 96cm long squeegee air-freight loss)
    volumetric_ratio = None
    value_density = None
    if unit_cbm is not None and unit_cbm > 0:
        vol_kg = unit_cbm * 167.0
        if unit_weight_kg is not None and unit_weight_kg > 0:
            volumetric_ratio = round(vol_kg / unit_weight_kg, 2)
        if factory_cost_rmb is not None and factory_cost_rmb > 0:
            value_density = round(factory_cost_rmb / unit_cbm, 1)

    if AIR_SHIPPING_RE.search(shipping_mode):
        if max_dim_cm is not None and max_dim_cm > max_air_dim_cm:
            hard_fails.append(
                {
                    "rule": "air_freight_oversize_assassin",
                    "detail": f"拟走空运/快递但单边长 {max_dim_cm} cm (> {max_air_dim_cm} cm)，触发超长附加费与高泡重，须改海派或可折叠/分段结构",
                }
            )
        if volumetric_ratio is not None and volumetric_ratio > max_air_volumetric_ratio:
            hard_fails.append(
                {
                    "rule": "air_freight_volumetric_assassin",
                    "detail": f"拟走空运/快递但泡重比 {volumetric_ratio}x (> {max_air_volumetric_ratio}x)，空运计费重将严重侵蚀毛利，须锁死海派或压缩包装体积",
                }
            )
        if value_density is not None and value_density < min_air_value_density_rmb_cbm:
            hard_fails.append(
                {
                    "rule": "air_freight_low_value_density",
                    "detail": f"拟走空运/快递但货值密度仅 ¥{value_density}/CBM (< ¥{min_air_value_density_rmb_cbm}/CBM)，空运费占比过高",
                }
            )

    # 3. Plastic / material downgrade solely to game tariff HS codes (catches PA66 plastic bench dog)
    combined_prose = " | ".join(
        str(item.get(k) or "")
        for k in ("name", "material", "tariff_strategy", "moat", "notes", "pitch_hook", "spec_summary")
    )
    if bool(item.get("plastic_for_tariff")) or (
        PLASTIC_TARIFF_DOWNGRADE_RE.search(combined_prose) and not NEGATION_RE.search(combined_prose)
    ):
        hard_fails.append(
            {
                "rule": "material_downgrade_for_tariff",
                "detail": "检测到为规避钢铝关税把刚性/精密定位件降级为塑料；违背专业买家工程常识，应换低税目标国（英/澳/中东）或同级金属",
            }
        )

    # 4. Heavy first-order custom mold without Zero-Mold MVP fallback (catches S14-01 custom dual-cavity mold)
    zero_mold_mvp = str(item.get("zero_mold_mvp") or "").strip()
    has_zero_mold_mvp = bool(zero_mold_mvp and zero_mold_mvp.lower() not in {"false", "none", "no", "无", "0"})
    if mold_rmb is not None and mold_rmb > 0 and not has_zero_mold_mvp:
        profit_ratio = (mold_rmb / est_net_profit_rmb) if (est_net_profit_rmb and est_net_profit_rmb > 0) else None
        if mold_rmb > max_first_order_mold_rmb or (profit_ratio is not None and profit_ratio > 0.25):
            entry = {
                "rule": "heavy_first_order_mold",
                "detail": f"首单模具/治具费 ¥{mold_rmb:.0f} 偏重且未提供 0 开模公模起步方案（zero_mold_mvp），违背轻资产快单原则",
            }
            if tier == "S":
                hard_fails.append(entry)
            else:
                warnings.append(entry)

    # 5. Missing China direct-ship overseas competitor floor price check (catches Veiko/Vevor/Foshio blind spot)
    china_floor = str(item.get("china_direct_competitor_price") or item.get("china_peer_overseas_price") or "").strip()
    has_china_floor = bool(china_floor and china_floor.lower() not in {"null", "none", "n/a", "待查", "未知", "unverified"})
    if tier in {"S", "A"} and not has_china_floor:
        msg = {
            "rule": "missing_china_direct_floor",
            "detail": "S/A 级候选缺少中国跨境同行海外现网包邮地板价（如 Amazon当地站 / AliExpress / Veiko / Vevor / Foshio），严禁只对标欧美高价老牌算虚高毛利",
        }
        if require_competitor_floor:
            hard_fails.append(msg)
        else:
            warnings.append(msg)

    return {
        "sku_id": sku_id,
        "name": name,
        "tier": tier,
        "pass": len(hard_fails) == 0,
        "metrics": {
            "unit_weight_kg": unit_weight_kg,
            "unit_cbm": unit_cbm,
            "total_shipment_kg": total_shipment_kg,
            "volumetric_ratio": volumetric_ratio,
            "value_density_rmb_per_cbm": value_density,
            "first_order_mold_rmb": mold_rmb,
            "has_china_direct_floor": has_china_floor,
        },
        "hard_fails": hard_fails,
        "warnings": warnings,
    }


def cmd_merge(args: argparse.Namespace) -> int:
    ledger_path = Path(args.ledger)
    data = load_ledger(ledger_path)
    incoming = _extract_opportunities_from_file(Path(args.input))
    smap = {s["sector_id"]: s for s in data.get("sectors", [])}

    inserted = 0
    updated = 0
    skipped = 0
    sanity_flagged = 0
    for item in incoming:
        sid = str(item.get("sector_id") or args.sector or "").strip()
        sku_id = str(item.get("sku_id") or "").strip()
        name = str(item.get("name") or "").strip()
        if not sid or sid not in smap or not (sku_id or name):
            skipped += 1
            continue
        sanity = evaluate_opportunity_sanity(item)
        item["sanity_pass"] = sanity["pass"]
        if sanity["hard_fails"]:
            sanity_flagged += 1
            item["sanity_hard_fails"] = [f["rule"] for f in sanity["hard_fails"]]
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
    res = {"ok": True, "inserted": inserted, "updated": updated, "skipped": skipped, "sanity_flagged": sanity_flagged}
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


def cmd_audit_sanity(args: argparse.Namespace) -> int:
    target = Path(args.path)
    if target.is_dir():
        files = sorted([*target.rglob("*.json"), *target.rglob("*.md")])
    else:
        files = [target]

    items: list[dict[str, Any]] = []
    for fp in files:
        if not fp.is_file():
            continue
        try:
            items.extend(_extract_opportunities_from_file(fp))
        except (ValueError, json.JSONDecodeError):
            continue

    evaluations = [
        evaluate_opportunity_sanity(it, require_competitor_floor=bool(args.require_floor))
        for it in items
    ]
    hard_fail_items = [ev for ev in evaluations if not ev["pass"]]
    warn_items = [ev for ev in evaluations if ev["warnings"]]
    report = {
        "files_checked": len(files),
        "opportunities_checked": len(evaluations),
        "pass_count": len(evaluations) - len(hard_fail_items),
        "hard_fail_count": len(hard_fail_items),
        "warning_count": len(warn_items),
        "evaluations": evaluations,
    }
    print(json.dumps(report, ensure_ascii=False, indent=2))
    if args.strict and hard_fail_items:
        return 1
    return 0


def salvage_opportunities(
    data: dict[str, Any],
    *,
    max_weight_kg: float = 2.5,
    min_value_density: float = 25000.0,
    exclude_statuses: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Second-look filter surfacing lightweight, zero-mold, high-density recurring kits hidden by big-number tables."""
    skip_st = exclude_statuses or {"killed", "rejected", "active_batch1", "launched"}
    candidates: list[dict[str, Any]] = []
    for sec in data.get("sectors", []):
        sid = str(sec.get("sector_id") or "")
        for opp in sec.get("opportunities", []) or []:
            if not isinstance(opp, dict):
                continue
            st = str(opp.get("status") or "").strip().lower()
            if st in skip_st:
                continue
            sanity = evaluate_opportunity_sanity(opp)
            if not sanity["pass"]:
                continue
            w = sanity["metrics"]["unit_weight_kg"]
            vd = sanity["metrics"]["value_density_rmb_per_cbm"]
            mold = sanity["metrics"]["first_order_mold_rmb"] or 0.0
            has_zero_mold = mold <= 500.0 or bool(str(opp.get("zero_mold_mvp") or "").strip())
            if not has_zero_mold:
                continue
            is_compact = (w is not None and w <= max_weight_kg) or (vd is not None and vd >= min_value_density)
            if not is_compact and w is not None:
                continue

            prose = " ".join(str(opp.get(k) or "") for k in ("name", "notes", "moat", "buyer_type", "recommended_channels"))
            repurchase_days = _to_float(opp.get("repurchase_days"))
            is_recurring = (repurchase_days is not None and repurchase_days <= 120) or bool(RECURRING_HINT_RE.search(prose))

            score = 50.0
            if w is not None and w <= 1.2:
                score += 20.0
            elif w is not None and w <= max_weight_kg:
                score += 12.0
            if vd is not None and vd >= min_value_density:
                score += 15.0
            if mold == 0:
                score += 10.0
            if is_recurring:
                score += 15.0
            if str(opp.get("tier") or "").upper().startswith("S"):
                score += 5.0
            elif str(opp.get("tier") or "").upper().startswith("A"):
                score += 8.0  # Bonus for overlooked A-tier gems

            candidates.append(
                {
                    "sector_id": sid,
                    "sku_id": opp.get("sku_id", ""),
                    "name": opp.get("name", ""),
                    "tier": opp.get("tier", ""),
                    "status": opp.get("status", ""),
                    "salvage_score": round(score, 1),
                    "unit_weight_kg": w,
                    "value_density_rmb_per_cbm": vd,
                    "first_order_mold_rmb": mold,
                    "is_recurring_consumable": is_recurring,
                    "target_markets": opp.get("target_markets", ""),
                }
            )
    candidates.sort(key=lambda x: (-float(x["salvage_score"]), float(x["unit_weight_kg"] or 99.0)))
    return candidates


def cmd_salvage(args: argparse.Namespace) -> int:
    data = load_ledger(Path(args.ledger))
    gems = salvage_opportunities(
        data,
        max_weight_kg=float(args.max_weight_kg),
        min_value_density=float(args.min_value_density),
    )
    limit = max(1, int(args.limit))
    out = {"total_salvaged": len(gems), "top_candidates": gems[:limit]}
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


def cmd_update_fact(args: argparse.Namespace) -> int:
    ledger_path = Path(args.ledger)
    data = load_ledger(ledger_path)
    target_sku = str(args.sku_id).strip()
    extra_fields: dict[str, Any] = {}
    if args.fields_json:
        parsed = json.loads(args.fields_json)
        if not isinstance(parsed, dict):
            raise ValueError("--fields-json must decode to a JSON object")
        extra_fields = parsed

    matched: dict[str, Any] | None = None
    matched_sector = ""
    for sec in data.get("sectors", []):
        for opp in sec.get("opportunities", []) or []:
            if str(opp.get("sku_id") or "").strip() == target_sku:
                matched = opp
                matched_sector = str(sec.get("sector_id") or "")
                break
        if matched is not None:
            break

    if matched is None:
        print(json.dumps({"ok": False, "error": f"SKU not found in ledger: {target_sku}"}, ensure_ascii=False), file=sys.stderr)
        return 1

    changed: list[str] = []
    if args.tier:
        matched["tier"] = args.tier.strip().upper()
        changed.append("tier")
    if args.status:
        matched["status"] = args.status.strip()
        changed.append("status")
    for k, v in extra_fields.items():
        matched[k] = v
        changed.append(k)

    updates = matched.setdefault("fact_updates", [])
    updates.append(
        {
            "updated_at": dt.date.today().isoformat(),
            "source": args.source or "live_verification",
            "note": args.fact_note,
            "changed_fields": changed,
        }
    )
    sanity = evaluate_opportunity_sanity(matched)
    matched["sanity_pass"] = sanity["pass"]
    matched["sanity_hard_fails"] = [f["rule"] for f in sanity["hard_fails"]]

    save_ledger(ledger_path, data)
    print(
        json.dumps(
            {
                "ok": True,
                "sector_id": matched_sector,
                "sku_id": target_sku,
                "tier": matched.get("tier"),
                "status": matched.get("status"),
                "sanity_pass": sanity["pass"],
                "changed_fields": changed,
            },
            ensure_ascii=False,
        )
    )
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
        "unit_weight_kg",
        "first_order_mold_rmb",
        "china_direct_competitor_price",
        "real_trial_cost_rmb",
        "est_order_usd",
        "est_net_profit_rmb",
        "cycle_weeks",
        "sanity_pass",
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
    p = argparse.ArgumentParser(description="Portable SOHO Opportunity Discovery ledger, physical-sanity & anti-drift CLI (v3).")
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

    p_as = sub.add_parser("audit-sanity", help="0-Token deterministic physical & commercial sanity auditor.")
    p_as.add_argument("--path", required=True, help="Ledger JSON, opportunity JSON, Markdown file, or directory")
    p_as.add_argument("--require-floor", action="store_true", help="Treat missing China direct-ship competitor floor on S/A tiers as hard fail")
    p_as.add_argument("--strict", action="store_true", help="Exit 1 if any hard sanity failures are detected")
    p_as.set_defaults(func=cmd_audit_sanity)

    p_sv = sub.add_parser("salvage", help="Second-look filter for lightweight, zero-mold, recurring high-margin gems.")
    p_sv.add_argument("--ledger", required=True, help="Path to exploration-ledger.json")
    p_sv.add_argument("--max-weight-kg", type=float, default=2.5, help="Max unit weight kg for compact air-friendly kits")
    p_sv.add_argument("--min-value-density", type=float, default=25000.0, help="Min RMB/CBM value density")
    p_sv.add_argument("--limit", type=int, default=12, help="Max candidates to display")
    p_sv.set_defaults(func=cmd_salvage)

    p_uf = sub.add_parser("update-fact", help="Back-propagate verified 1688 or buyer facts into exploration-ledger.json.")
    p_uf.add_argument("--ledger", required=True, help="Path to exploration-ledger.json")
    p_uf.add_argument("--sku-id", required=True, help="Target sku_id in ledger")
    p_uf.add_argument("--fact-note", required=True, help="Verified fact summary (e.g. 1688 floor check or buyer feedback)")
    p_uf.add_argument("--source", default="live_1688_or_buyer", help="Fact source tag")
    p_uf.add_argument("--tier", default="", help="Optional updated tier (S/A/B/REJECT)")
    p_uf.add_argument("--status", default="", help="Optional updated status")
    p_uf.add_argument("--fields-json", default="", help="Optional JSON object of updated numeric/string fields")
    p_uf.set_defaults(func=cmd_update_fact)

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
