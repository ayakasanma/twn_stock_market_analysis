from __future__ import annotations

import argparse
import hashlib
import html
import json
import re
import sqlite3
from pathlib import Path
from typing import Any


# User-authorized bulk reference import.  These mappings deliberately target the
# existing, maintained taxonomy instead of creating one graph node per external
# topic.  The runtime keeps every row below the verified-signal confidence gate.
TOPIC_SEGMENT_MAP: dict[str, tuple[str, ...]] = {
    "advanced-packaging-automation": ("inspection_metrology_equipment", "semiconductor_equipment"),
    "advanced-packaging-process": ("semiconductor_equipment",),
    "advanced-packaging-test": ("semiconductor_osat",),
    "ai-server-chassis-rails": ("server_chassis",),
    "ai-server-odm": ("server_odm",),
    "analog-power-ic": ("power_management_ic",),
    "ar-vr-xr-optics": ("camera_optics", "consumer_electronics"),
    "asic-ip-design": ("asic_design_service", "semiconductor_ip"),
    "auto-precision-parts": ("automotive_electronics",),
    "automotive-electronics": ("automotive_electronics",),
    "banking-finance": ("financial_services",),
    "battery-cell-module": ("green_energy_environmental",),
    "battery-materials": ("green_energy_environmental", "basic_materials"),
    "bbu": ("power_supply",),
    "biotech-cdmo-api": ("biotech_healthcare",),
    "biotech-generic-biosimilar": ("biotech_healthcare",),
    "biotech-newdrug": ("biotech_healthcare",),
    "circular-economy-ewaste": ("green_energy_environmental",),
    "cloud-msp": ("information_software_services",),
    "cnc-machine-tool": ("industrial_machinery",),
    "connector": ("connector",),
    "connector-automotive": ("connector", "automotive_electronics"),
    "connector-highspeed": ("connector",),
    "container-shipping": ("transportation_logistics",),
    "cowos-advanced-packaging": ("advanced_packaging",),
    "cpu-agentic-ai": ("ai_accelerator",),
    "cxl-technology": ("dram", "memory_ic_design"),
    "cybersecurity": ("information_software_services",),
    "ddic": ("display_driver_ic",),
    "defense_industry": ("industrial_machinery",),
    "display-panel": ("display_panel",),
    "dry-bulk-shipping": ("transportation_logistics",),
    "e-commerce": ("information_software_services",),
    "edge-ai": ("industrial_pc",),
    "electrical_equipment": ("industrial_machinery", "power_supply"),
    "ems-smt": ("server_odm",),
    "enterprise-saas": ("information_software_services",),
    "epc_engineering": ("cleanroom_facility_engineering",),
    "ess-storage": ("green_energy_environmental", "power_supply"),
    "fiberglass-cloth": ("glass_fiber",),
    "fpc": ("pcb",),
    "glass-core-substrate": ("glass_substrate_packaging",),
    "hbm": ("dram",),
    "high-end-testing": ("semiconductor_osat",),
    "high-speed-optics": ("optical_transceiver",),
    "hpc-network-ic": ("networking_ic", "high_speed_interface_ic"),
    "ic-distribution": ("ic_distribution",),
    "ic-substrate": ("abf_substrate", "bt_substrate"),
    "industrial-automation": ("industrial_machinery",),
    "it-si": ("information_software_services",),
    "ivd-diagnostics": ("biotech_healthcare",),
    "leadframe": ("wire_bonding",),
    "leo-satellite": ("networking_equipment",),
    "liquid_cooling_advanced": ("cooling_thermal",),
    "mcu": ("mcu_embedded_ic",),
    "medical-consumables": ("biotech_healthcare",),
    "medical-electronics": ("biotech_healthcare",),
    "memory-modules": ("memory_module",),
    "microled-display": ("display_panel", "led_epitaxy"),
    "mlcc-capacitor": ("mlcc",),
    "mobile": ("consumer_electronics", "smartphone_odm"),
    "networking-equipment": ("networking_equipment",),
    "niche-memory": ("nor_flash", "memory_ic_design"),
    "offshore-wind": ("green_energy_environmental",),
    "optical-lens-camera": ("camera_optics",),
    "optical-sensors": ("sensor_hmi_ic", "camera_optics"),
    "packaging-materials": ("semiconductor_materials",),
    "passive-inductor": ("inductor",),
    "passive-resistor": ("chip_resistor",),
    "pc-nb-tablet": ("consumer_electronics",),
    "pcb-manufacturing": ("pcb", "hdi_pcb"),
    "petrochem-plastics": ("resin_materials", "basic_materials"),
    "power-discrete-tw": ("discrete_power_semiconductor",),
    "precision-metal-casing": ("metal_materials",),
    "psu": ("power_supply",),
    "quartz-components": ("quartz_crystal",),
    "robotics_physical_ai": ("industrial_machinery",),
    "semi-process-materials": ("semiconductor_materials",),
    "sic-gan-power": ("discrete_power_semiconductor", "compound_semiconductor_foundry"),
    "sic-gan-substrate": ("semiconductor_materials",),
    "silicon-photonics": ("cpo_optical", "silicon_photonics_pic", "optical_engine_packaging"),
    "silicon-wafer": ("silicon_wafer",),
    "solar-energy": ("green_energy_environmental",),
    "steel-special": ("metal_materials", "basic_materials"),
    "telecom-media": ("information_software_services", "networking_equipment"),
    "thermal_components_air": ("cooling_thermal",),
    "wafer-fab-equipment": ("semiconductor_equipment",),
    "wafer-foundry": ("semiconductor_foundry",),
    "water-environment": ("green_energy_environmental",),
}

EXPOSURE_RANK = {"高": 0, "high": 0, "中": 1, "medium": 1, "低": 2, "low": 2}
NAME_CONFLICT_QUARANTINE = {
    "4953": {"reference_name": "緯軟", "current_name": "緯致"},
    "7823": {"reference_name": "奧義智慧", "current_name": "奧義賽博-KY創"},
    "8472": {"reference_name": "夠麻吉", "current_name": "納維康"},
}
_DYNAMIC_SENTENCE = re.compile(
    r"(?:目標價|合理價|股價|本益比|EPS|ASP|FactSet|法人|法說|管理層|"
    r"市場共識|市場點名|受惠|長線需求|訂單能見度|上看|下看|買進|賣出|"
    r"預估|預測|預期|預計|營收|獲利|淨利|稅前|稅後|每股|單季|"
    r"毛利率|成長率|殖利率|市[占佔]率|年[增減]|季[增減]|YoY|MoM|"
    r"(?:19|20)\d{2}|(?:20)?\d{2}[Qq][1-4]|[1-4][Qq](?:\d{2,4})?|"
    r"(?<![A-Za-z0-9])[Qq][1-4](?!\d)|第[一二三四1-4]季|上半年|下半年|"
    r"\d+(?:\.\d+)?\s*[%％倍]|"
    r"\d[\d,.\-–~～ ]{0,20}(?:億|萬)?\s*(?:美元|美金|元)|NT\$|US\$|USD|TWD)",
    re.IGNORECASE,
)


def _clean_text(value: Any, *, limit: int = 900) -> str:
    return " ".join(str(value or "").split())[:limit]


def _stable_company_summary(value: Any, *, limit: int = 700) -> str:
    """Remove stale investment/forecast sentences from the reference prose."""

    raw = html.unescape(str(value or ""))
    raw = re.sub(r"<[^>]+>", " ", raw)
    raw = re.sub(r"https?://\S+|www\.\S+", " ", raw, flags=re.IGNORECASE)
    raw = re.sub(r"[\x00-\x1f\x7f]", " ", raw)
    raw = " ".join(raw.split()).strip()
    if not raw or "�" in raw or re.search(r"(?:Ã.|Â.)", raw):
        return ""
    # Do not split decimal numbers on their period; otherwise a financial
    # sentence such as ``29.07 元`` can leave an orphaned numeric fragment.
    sentences = re.split(r"(?<=[!?。！？])|(?<!\d)\.(?=\s|$)|[\r\n]+", raw)
    kept: list[str] = []
    seen: set[str] = set()
    for sentence in sentences:
        cleaned = " ".join(sentence.split()).strip()
        if not cleaned or _DYNAMIC_SENTENCE.search(cleaned):
            continue
        key = cleaned.casefold()
        if key in seen:
            continue
        seen.add(key)
        kept.append(cleaned)
    summary = " ".join(kept).strip()
    if re.match(r"^[）)\]】,，;；:：]", summary):
        return ""
    for opening, closing in (("(", ")"), ("（", "）"), ("[", "]"), ("【", "】")):
        if summary.count(opening) != summary.count(closing):
            return ""
    return summary[:limit] if len(summary) >= 24 else ""


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _role_labels(structure: dict[str, Any]) -> dict[str, str]:
    labels: dict[str, str] = {}

    def visit(value: Any) -> None:
        if isinstance(value, dict):
            role_id = _clean_text(value.get("id"), limit=120)
            role_name = _clean_text(value.get("name"), limit=160)
            if role_id and role_name:
                labels[role_id] = role_name
            for child in value.values():
                visit(child)
        elif isinstance(value, list):
            for child in value:
                visit(child)

    visit(structure.get("supplyChain") or {})
    return labels


def _split_roles(value: Any) -> list[str]:
    return [part.strip() for part in re.split(r"[,;/|]+", str(value or "")) if part.strip()]


def build_reference_payload(source_db: Path, structures_path: Path) -> dict[str, Any]:
    structures = json.loads(structures_path.read_text(encoding="utf-8"))
    if not isinstance(structures, dict):
        raise ValueError("structures JSON must be an object keyed by topic id")

    from urllib.parse import quote

    quoted_db = quote(source_db.resolve().as_posix(), safe="/:")
    connection = sqlite3.connect(f"file:{quoted_db}?mode=ro", uri=True)
    connection.execute("PRAGMA query_only=ON")
    connection.row_factory = sqlite3.Row
    try:
        topics = {
            str(row["id"]): dict(row)
            for row in connection.execute(
                "SELECT id, name, shortname, group_name, last_updated FROM topics ORDER BY id"
            )
        }
        missing_mappings = sorted(set(topics) - set(TOPIC_SEGMENT_MAP))
        stale_mappings = sorted(set(TOPIC_SEGMENT_MAP) - set(topics))
        if missing_mappings or stale_mappings:
            raise ValueError(
                f"topic mapping mismatch; missing={missing_mappings}, stale={stale_mappings}"
            )
        companies = {
            str(row["code"]): _clean_text(row["name"], limit=120)
            for row in connection.execute(
                "SELECT code, name FROM companies WHERE market='tw' ORDER BY code"
            )
        }
        detail_rows = connection.execute(
            """
            SELECT topic_id, company_code, market, role, exposure, description,
                   ai_summary, market_position_level
            FROM topic_companies_detail
            WHERE market='tw'
            ORDER BY company_code, topic_id
            """
        ).fetchall()
    finally:
        connection.close()

    topic_output: dict[str, Any] = {}
    role_names_by_topic: dict[str, dict[str, str]] = {}
    for topic_id in sorted(topics):
        topic = topics[topic_id]
        role_names_by_topic[topic_id] = _role_labels(structures.get(topic_id) or {})
        topic_output[topic_id] = {
            "name": _clean_text(topic.get("name"), limit=200),
            "short_name": _clean_text(topic.get("shortname"), limit=120),
            "group": _clean_text(topic.get("group_name"), limit=120),
            "last_updated": _clean_text(topic.get("last_updated"), limit=32),
            "segment_ids": list(TOPIC_SEGMENT_MAP[topic_id]),
        }

    stocks: dict[str, dict[str, Any]] = {}
    for row in detail_rows:
        stock_id = str(row["company_code"] or "").strip()
        topic_id = str(row["topic_id"] or "").strip()
        if not stock_id or topic_id not in topics:
            continue
        role_codes = _split_roles(row["role"])
        labels = role_names_by_topic.get(topic_id) or {}
        role_labels = [labels.get(role, role.replace("_", " ").title()) for role in role_codes]
        membership = {
            "topic_id": topic_id,
            "topic_name": topic_output[topic_id]["name"],
            "exposure": _clean_text(row["exposure"], limit=20),
            "role_codes": role_codes,
            "role_labels": role_labels,
            "summary": _stable_company_summary(row["description"] or row["ai_summary"]),
            "segment_ids": list(TOPIC_SEGMENT_MAP[topic_id]),
        }
        stock = stocks.setdefault(
            stock_id,
            {
                "name": companies.get(stock_id, ""),
                "summary": "",
                "positioning": "",
                "market_position_level": "",
                "memberships": [],
            },
        )
        stock["memberships"].append(membership)
        # Kept only as a coarse source label; the rationale frequently contains
        # time-sensitive estimates and is intentionally not copied.
        if not stock["market_position_level"]:
            stock["market_position_level"] = _clean_text(row["market_position_level"], limit=80)

    for stock_id, stock in stocks.items():
        memberships = sorted(
            stock["memberships"],
            key=lambda item: (
                EXPOSURE_RANK.get(str(item.get("exposure") or "").lower(), 9),
                str(item.get("topic_id") or ""),
            ),
        )
        stock["memberships"] = memberships
        preferred = next((item for item in memberships if item.get("summary")), {})
        stock["summary"] = str(preferred.get("summary") or "")
        # The selected stock-level summary is sufficient for runtime display.
        # Removing per-membership duplicates keeps the market-wide static asset compact.
        for item in memberships:
            item.pop("summary", None)
        positioning: list[str] = []
        for item in memberships:
            for label in item.get("role_labels") or []:
                if label and label not in positioning:
                    positioning.append(label)
        stock["positioning"] = "／".join(positioning[:4])
        conflict = NAME_CONFLICT_QUARANTINE.get(stock_id)
        if conflict:
            stock["quarantine"] = {
                "reason": "stock_name_conflict",
                **conflict,
            }
            stock["summary"] = ""

    snapshot_dates = [str(item.get("last_updated") or "") for item in topics.values()]
    return {
        "version": 1,
        "source": {
            "name": "AI Stock Map offline snapshot",
            "kind": "user_supplied_offline_snapshot",
            "snapshot_date": max(snapshot_dates, default=""),
            "database_sha256": _sha256(source_db),
            "structures_sha256": _sha256(structures_path),
        },
        "policy": {
            "verification": "external_reference_unverified",
            "precedence": "curated_and_official_profiles_win",
            "signal_eligible": False,
            "notice": "使用者提供的離線外部參考資料，未逐檔覆核；不代表已量產、已獲訂單或已形成營收。",
        },
        "topics": topic_output,
        "stocks": {stock_id: stocks[stock_id] for stock_id in sorted(stocks)},
        "counts": {
            "topics": len(topic_output),
            "stocks": len(stocks),
            "memberships": sum(len(stock["memberships"]) for stock in stocks.values()),
            "summaries": sum(1 for stock in stocks.values() if stock.get("summary")),
            "quarantined_name_conflicts": sum(1 for stock in stocks.values() if stock.get("quarantine")),
        },
    }


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Build the user-authorized, explicitly unverified AI Stock Map reference snapshot."
    )
    parser.add_argument("--source-db", required=True, type=Path)
    parser.add_argument("--structures", required=True, type=Path)
    parser.add_argument(
        "--output",
        type=Path,
        default=Path(__file__).resolve().parents[1] / "backend" / "data" / "aistockmap_reference.json",
    )
    args = parser.parse_args()
    payload = build_reference_payload(args.source_db, args.structures)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=False) + "\n",
        encoding="utf-8",
    )
    print(json.dumps({"output": str(args.output), **payload["counts"]}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
