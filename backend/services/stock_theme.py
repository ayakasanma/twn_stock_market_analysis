from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path
from typing import Any
from sqlalchemy import text
from sqlalchemy.orm import Session


_THEME_FILE = Path(__file__).resolve().parent.parent / "data" / "stock_themes.json"

_GROUP_KEYWORDS: list[tuple[str, str]] = [
    ("積層陶瓷電容", "被動元件-MLCC"),
    ("多層陶瓷電容", "被動元件-MLCC"),
    ("MLCC", "被動元件-MLCC"),
    ("晶片電阻", "被動元件-晶片電阻"),
    ("電阻", "被動元件-晶片電阻"),
    ("電感", "被動元件-電感/磁性元件"),
    ("磁性元件", "被動元件-電感/磁性元件"),
    ("鋁質電容", "被動元件-鋁質/固態電容"),
    ("固態電容", "被動元件-鋁質/固態電容"),
    ("電解電容", "被動元件-鋁質/固態電容"),
    ("銅箔", "PCB上游-銅箔"),
    ("銅箔基板", "PCB上游-銅箔基板(CCL)"),
    ("CCL", "PCB上游-銅箔基板(CCL)"),
    ("玻纖布", "PCB上游-玻纖布"),
    ("ABF", "PCB上游-ABF載板"),
    ("載板", "先進封裝-載板"),
    ("伺服器", "伺服器代工-ODM"),
    ("雲端", "雲端/資料中心"),
    ("液冷", "伺服器散熱-液冷"),
    ("散熱", "伺服器散熱-風冷/液冷"),
    ("DDR4", "記憶體-DRAM"),
    ("DDR5", "記憶體-DRAM"),
    ("DRAM", "記憶體-DRAM"),
    ("NOR", "記憶體-Flash"),
    ("NAND", "記憶體-Flash"),
    ("Flash", "記憶體-Flash"),
    ("通路", "IC通路"),
    ("手機", "IC通路-手機/消費"),
    ("網通", "網通設備"),
    ("交換器", "網通設備"),
    ("光通訊", "光通訊"),
    ("車用", "車用電子"),
]

_TAG_KEYWORDS: list[tuple[str, str]] = [
    ("MLCC", "MLCC"),
    ("積層陶瓷電容", "MLCC"),
    ("多層陶瓷電容", "MLCC"),
    ("晶片電阻", "晶片電阻"),
    ("電感", "電感"),
    ("磁性元件", "磁性元件"),
    ("鋁質電容", "鋁質電容"),
    ("固態電容", "固態電容"),
    ("HBM", "HBM"),
    ("CoWoS", "CoWoS"),
    ("CPO", "CPO"),
    ("矽光", "矽光子"),
    ("光通訊", "光通訊"),
    ("800G", "800G光通訊"),
    ("矽電容", "矽電容"),
    ("SiCap", "矽電容"),
    ("先進封裝", "先進封裝"),
    ("DDR4", "DDR4"),
    ("DDR5", "DDR5"),
    ("DRAM", "DRAM"),
    ("NOR", "NOR Flash"),
    ("NAND", "NAND Flash"),
    ("液冷", "AI Server液冷散熱"),
    ("散熱", "伺服器散熱"),
    ("伺服器", "AI伺服器"),
    ("雲端", "資料中心"),
    ("通路", "通路商"),
    ("三星", "三星通路商"),
    ("CCL", "CCL"),
    ("銅箔", "銅箔"),
    ("ABF", "ABF載板"),
    ("網通", "網通設備"),
]

_HOT_TOPIC_OVERRIDES: dict[str, dict[str, Any]] = {
    # 愛普*：記憶體設計之外，市場也常用矽電容/先進封裝周邊題材觀察。
    "6531": {
        "precise_group": "記憶體-IC設計",
        "theme_tags": ["記憶體設計", "矽電容", "AI/HPC記憶體"],
    },
}

_INDUSTRY_CODE_MAP = {
    "01": "水泥工業",
    "02": "食品工業",
    "03": "塑膠工業",
    "04": "紡織纖維",
    "05": "電機機械",
    "06": "電器電纜",
    "08": "玻璃陶瓷",
    "09": "造紙工業",
    "10": "鋼鐵工業",
    "11": "橡膠工業",
    "12": "汽車工業",
    "14": "建材營造",
    "15": "航運業",
    "16": "觀光餐旅",
    "17": "金融保險",
    "18": "貿易百貨",
    "20": "其他",
    "21": "化學工業",
    "22": "生技醫療",
    "23": "油電燃氣",
    "24": "半導體業",
    "25": "電腦及週邊設備業",
    "26": "光電業",
    "27": "通信網路業",
    "28": "電子零組件業",
    "29": "電子通路業",
    "30": "資訊服務業",
    "31": "其他電子業",
    "32": "文化創意業",
    "33": "農業科技",
    "34": "電子商務",
    "35": "綠能環保",
    "36": "數位雲端",
    "37": "運動休閒",
    "38": "居家生活",
    "80": "管理股票",
    "91": "存託憑證",
}

_COARSE_INDUSTRY_SET = {
    "電子工業",
    "電子零組件業",
    "半導體業",
    "電腦及週邊設備業",
    "通信網路業",
    "光電業",
}

_COARSE_TO_STRICT_GROUP = {
    "電子工業": "電子工業-其他",
    "電子零組件業": "電子零組件-其他",
    "半導體業": "半導體-其他",
    "電腦及週邊設備業": "電腦及週邊-其他",
    "通信網路業": "通信網路-其他",
    "光電業": "光電-其他",
}


@lru_cache(maxsize=1)
def load_theme_map() -> dict[str, dict[str, Any]]:
    if not _THEME_FILE.exists():
        return {}
    try:
        return json.loads(_THEME_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _keyword_group_from_text(text: str) -> str | None:
    up = text.upper()
    for kw, grp in _GROUP_KEYWORDS:
        if kw.upper() in up:
            return grp
    return None


def _keyword_tags_from_text(text: str) -> list[str]:
    out: list[str] = []
    up = text.upper()
    for kw, tag in _TAG_KEYWORDS:
        if kw.upper() in up and tag not in out:
            out.append(tag)
    return out


def normalize_industry(industry: str | None) -> str:
    raw = str(industry or "").strip()
    return _INDUSTRY_CODE_MAP.get(raw.zfill(2) if raw.isdigit() and len(raw) <= 2 else raw, raw)


def infer_precise_group(stock_id: str, industry: str, stock_name: str = "") -> str:
    override = _HOT_TOPIC_OVERRIDES.get(str(stock_id), {})
    override_group = str(override.get("precise_group") or "").strip()
    if override_group:
        return override_group
    m = load_theme_map().get(str(stock_id), {})
    g = str(m.get("precise_group") or "").strip()
    if g:
        return g
    by_name = _keyword_group_from_text(str(stock_name or ""))
    if by_name:
        return by_name
    ind = normalize_industry(industry)
    by_ind = _keyword_group_from_text(ind)
    if by_ind:
        return by_ind
    # 基礎 fallback：先比原本 industry 更細一層
    if "半導體" in ind:
        return "半導體-綜合"
    if "電腦及週邊設備" in ind:
        return "伺服器/PC-綜合"
    if "電子零組件" in ind:
        return "電子零組件-綜合"
    if "通信網路" in ind:
        return "網通-綜合"
    if "光電" in ind:
        return "光電-綜合"
    if ind:
        if ind in _COARSE_TO_STRICT_GROUP:
            return _COARSE_TO_STRICT_GROUP[ind]
        if ind in _COARSE_INDUSTRY_SET:
            return f"{ind}-其他"
        return ind
    return "未知"


def compose_hot_tags(
    stock_id: str,
    stock_name: str = "",
    industry: str = "",
    precise_group: str = "",
    volume_ratio: float | None = None,
    trust_recent3_net: float | None = None,
    breadth: float | None = None,
    yoy: float | None = None,
    eps: float | None = None,
    tech_breakout_ok: bool = False,
) -> list[str]:
    tags: list[str] = []
    override = _HOT_TOPIC_OVERRIDES.get(str(stock_id), {})
    for t in (override.get("theme_tags") or []):
        s = str(t).strip()
        if s and s not in tags:
            tags.append(s)
    m = load_theme_map().get(str(stock_id), {})
    for t in (m.get("theme_tags") or []):
        s = str(t).strip()
        if s and s not in tags:
            tags.append(s)
    for t in _keyword_tags_from_text(f"{stock_name} {industry} {precise_group}"):
        if t not in tags:
            tags.append(t)

    if tech_breakout_ok:
        tags.append("技術突破")
    if volume_ratio is not None and volume_ratio >= 1.8:
        tags.append("爆量放大")
    if trust_recent3_net is not None and trust_recent3_net > 0:
        tags.append("投信布局")
    if breadth is not None and breadth >= 0.7:
        tags.append("族群共振")
    if yoy is not None and yoy >= 20:
        tags.append("營收高成長")
    if eps is not None and eps > 0:
        tags.append("獲利為正")
    if not tags and precise_group:
        tags.append(f"{precise_group}概念")
    # 去重保序
    uniq: list[str] = []
    for t in tags:
        if t not in uniq:
            uniq.append(t)
    return uniq[:8]


def rebuild_stock_theme_cache(db: Session) -> dict[str, Any]:
    db.execute(
        text(
            """
            CREATE TABLE IF NOT EXISTS stock_theme_cache (
                stock_id TEXT PRIMARY KEY,
                name TEXT,
                industry TEXT,
                precise_group TEXT,
                hot_tags TEXT,
                updated_at TEXT
            )
            """
        )
    )
    rows = db.execute(text("SELECT stock_id, name, industry FROM stock_basic")).fetchall()
    import datetime as _dt
    now = _dt.datetime.now().isoformat(timespec="seconds")
    upserted = 0
    for sid, name, industry in rows:
        sid_s = str(sid or "").strip()
        if not sid_s:
            continue
        nm = str(name or "")
        ind = normalize_industry(str(industry or "未知"))
        grp = infer_precise_group(sid_s, ind, nm)
        tags = compose_hot_tags(stock_id=sid_s, stock_name=nm, industry=ind, precise_group=grp)
        db.execute(
            text(
                """
                INSERT INTO stock_theme_cache(stock_id, name, industry, precise_group, hot_tags, updated_at)
                VALUES (:sid, :name, :industry, :grp, :tags, :ts)
                ON CONFLICT(stock_id) DO UPDATE SET
                  name=excluded.name,
                  industry=excluded.industry,
                  precise_group=excluded.precise_group,
                  hot_tags=excluded.hot_tags,
                  updated_at=CASE
                    WHEN COALESCE(stock_theme_cache.name, '') <> COALESCE(excluded.name, '')
                      OR COALESCE(stock_theme_cache.industry, '') <> COALESCE(excluded.industry, '')
                      OR COALESCE(stock_theme_cache.precise_group, '') <> COALESCE(excluded.precise_group, '')
                      OR COALESCE(stock_theme_cache.hot_tags, '') <> COALESCE(excluded.hot_tags, '')
                    THEN excluded.updated_at
                    ELSE stock_theme_cache.updated_at
                  END
                """
            ),
            {
                "sid": sid_s,
                "name": nm,
                "industry": ind,
                "grp": grp,
                "tags": json.dumps(tags, ensure_ascii=False),
                "ts": now,
            },
        )
        upserted += 1
    db.commit()
    return {"ok": True, "count": upserted, "updated_at": now}


def list_stock_themes(
    db: Session,
    q: str = "",
    limit: int = 200,
    offset: int = 0,
) -> dict[str, Any]:
    db.execute(
        text(
            """
            CREATE TABLE IF NOT EXISTS stock_theme_cache (
                stock_id TEXT PRIMARY KEY,
                name TEXT,
                industry TEXT,
                precise_group TEXT,
                hot_tags TEXT,
                updated_at TEXT
            )
            """
        )
    )
    kw = f"%{(q or '').strip()}%"
    where_sql = ""
    params: dict[str, Any] = {"limit": limit, "offset": offset}
    if kw != "%%":
        where_sql = """
        WHERE sb.stock_id LIKE :kw
           OR COALESCE(sb.name,'') LIKE :kw
           OR COALESCE(stc.precise_group,'') LIKE :kw
           OR COALESCE(stc.hot_tags,'') LIKE :kw
        """
        params["kw"] = kw
    total = db.execute(
        text(
            f"""
            SELECT COUNT(1)
            FROM stock_basic sb
            LEFT JOIN stock_theme_cache stc ON stc.stock_id = sb.stock_id
            {where_sql}
            """
        ),
        params,
    ).fetchone()
    rows = db.execute(
        text(
            f"""
            SELECT
              sb.stock_id,
              COALESCE(stc.name, sb.name, '') AS name,
              COALESCE(stc.industry, sb.industry, '未知') AS industry,
              COALESCE(stc.precise_group, '') AS precise_group,
              COALESCE(stc.hot_tags, '[]') AS hot_tags,
              stc.updated_at
            FROM stock_basic sb
            LEFT JOIN stock_theme_cache stc ON stc.stock_id = sb.stock_id
            {where_sql}
            ORDER BY sb.stock_id
            LIMIT :limit OFFSET :offset
            """
        ),
        params,
    ).fetchall()
    items: list[dict[str, Any]] = []
    for r in rows:
        try:
            tags = json.loads(str(r[4] or "[]"))
            if not isinstance(tags, list):
                tags = []
        except Exception:
            tags = []
        items.append(
            {
                "stock_id": str(r[0]),
                "name": str(r[1] or ""),
                "industry": str(r[2] or "未知"),
                "precise_group": str(r[3] or ""),
                "hot_tags": [str(x).strip() for x in tags if str(x).strip()],
                "updated_at": str(r[5] or ""),
            }
        )
    return {"count": int(total[0] if total else 0), "items": items}


def upsert_stock_theme(
    db: Session,
    stock_id: str,
    precise_group: str,
    hot_tags: list[str],
) -> dict[str, Any]:
    sid = str(stock_id or "").strip()
    if not sid:
        raise ValueError("stock_id 不可為空")
    row = db.execute(
        text("SELECT name, industry FROM stock_basic WHERE stock_id=:sid LIMIT 1"),
        {"sid": sid},
    ).fetchone()
    if not row:
        raise ValueError(f"找不到股票代號：{sid}")
    name = str(row[0] or "")
    industry = normalize_industry(str(row[1] or "未知"))
    grp = str(precise_group or "").strip() or infer_precise_group(sid, industry, name)
    tags = [str(x).strip() for x in (hot_tags or []) if str(x).strip()]
    if not tags:
        tags = compose_hot_tags(stock_id=sid, stock_name=name, industry=industry, precise_group=grp)
    import datetime as _dt
    now = _dt.datetime.now().isoformat(timespec="seconds")
    db.execute(
        text(
            """
            INSERT INTO stock_theme_cache(stock_id, name, industry, precise_group, hot_tags, updated_at)
            VALUES (:sid, :name, :industry, :grp, :tags, :ts)
            ON CONFLICT(stock_id) DO UPDATE SET
              name=excluded.name,
              industry=excluded.industry,
              precise_group=excluded.precise_group,
              hot_tags=excluded.hot_tags,
              updated_at=excluded.updated_at
            """
        ),
        {
            "sid": sid,
            "name": name,
            "industry": industry,
            "grp": grp,
            "tags": json.dumps(tags, ensure_ascii=False),
            "ts": now,
        },
    )
    db.commit()
    return {
        "ok": True,
        "stock_id": sid,
        "name": name,
        "industry": industry,
        "precise_group": grp,
        "hot_tags": tags,
        "updated_at": now,
    }


def preload_stock_themes(db: Session) -> dict[str, dict[str, Any]]:
    """Load stock themes in one read-only query for static exports."""
    try:
        rows = db.execute(
            text(
                """
                SELECT sb.stock_id,
                       COALESCE(stc.name, sb.name, '') AS name,
                       COALESCE(stc.industry, sb.industry, '未知') AS industry,
                       COALESCE(stc.precise_group, '') AS precise_group,
                       COALESCE(stc.hot_tags, '[]') AS hot_tags,
                       stc.updated_at
                FROM stock_basic sb
                LEFT JOIN stock_theme_cache stc ON stc.stock_id = sb.stock_id
                """
            )
        ).fetchall()
    except Exception:
        db.rollback()
        rows = db.execute(
            text("SELECT stock_id, COALESCE(name, ''), COALESCE(industry, '未知'), '', '[]', '' FROM stock_basic")
        ).fetchall()
    out: dict[str, dict[str, Any]] = {}
    for row in rows:
        sid = str(row[0] or "").strip()
        if not sid:
            continue
        name = str(row[1] or "")
        industry = normalize_industry(str(row[2] or "未知"))
        grp = str(row[3] or "").strip() or infer_precise_group(sid, industry, name)
        try:
            tags = json.loads(str(row[4] or "[]"))
            if not isinstance(tags, list):
                tags = []
        except Exception:
            tags = []
        tags = [str(x).strip() for x in tags if str(x).strip()]
        if not tags:
            tags = compose_hot_tags(stock_id=sid, stock_name=name, industry=industry, precise_group=grp)
        out[sid] = {
            "stock_id": sid,
            "name": name,
            "industry": industry,
            "precise_group": grp,
            "hot_tags": tags,
            "updated_at": str(row[5] or ""),
        }
    return out


def get_stock_theme(db: Session, stock_id: str) -> dict[str, Any]:
    sid = str(stock_id or "").strip()
    if not sid:
        raise ValueError("stock_id 不可為空")
    try:
        row = db.execute(
            text(
                """
                SELECT sb.stock_id,
                       COALESCE(stc.name, sb.name, '') AS name,
                       COALESCE(stc.industry, sb.industry, '未知') AS industry,
                       COALESCE(stc.precise_group, '') AS precise_group,
                       COALESCE(stc.hot_tags, '[]') AS hot_tags,
                       stc.updated_at
                FROM stock_basic sb
                LEFT JOIN stock_theme_cache stc ON stc.stock_id = sb.stock_id
                WHERE sb.stock_id = :sid
                LIMIT 1
                """
            ),
            {"sid": sid},
        ).fetchone()
    except Exception:
        db.rollback()
        row = db.execute(
            text(
                """
                SELECT stock_id, COALESCE(name, ''), COALESCE(industry, '未知'), '', '[]', ''
                FROM stock_basic
                WHERE stock_id = :sid
                LIMIT 1
                """
            ),
            {"sid": sid},
        ).fetchone()
    if not row:
        raise ValueError(f"找不到股票代號：{sid}")
    name = str(row[1] or "")
    industry = normalize_industry(str(row[2] or "未知"))
    grp = str(row[3] or "").strip() or infer_precise_group(sid, industry, name)
    try:
        tags = json.loads(str(row[4] or "[]"))
        if not isinstance(tags, list):
            tags = []
    except Exception:
        tags = []
    tags = [str(x).strip() for x in tags if str(x).strip()]
    if not tags:
        tags = compose_hot_tags(stock_id=sid, stock_name=name, industry=industry, precise_group=grp)
    return {
        "stock_id": sid,
        "name": name,
        "industry": industry,
        "precise_group": grp,
        "hot_tags": tags,
        "updated_at": str(row[5] or ""),
    }


_SECONDARY_REFINE_RULES: list[tuple[list[str], str]] = [
    (["mlcc", "積層陶瓷電容", "多層陶瓷電容"], "被動元件-MLCC"),
    (["晶片電阻", "電阻器", "resistor"], "被動元件-晶片電阻"),
    (["電感", "磁性元件", "inductor", "transformer"], "被動元件-電感/磁性元件"),
    (["鋁質電容", "固態電容", "電解電容", "capacitor"], "被動元件-鋁質/固態電容"),
    (["液冷", "散熱", "cooler", "thermal"], "伺服器散熱-液冷/風冷"),
    (["伺服器", "server", "資料中心", "data center", "雲端"], "伺服器代工-ODM/OEM"),
    (["ddr5", "ddr4", "dram"], "記憶體-DRAM"),
    (["nor", "nand", "flash"], "記憶體-Flash"),
    (["ccl", "銅箔基板", "銅箔", "玻纖"], "PCB上游-材料"),
    (["abf", "載板"], "先進封裝-載板"),
    (["網通", "交換器", "switch", "router"], "網通設備"),
    (
        [
            "光通訊",
            "光纖通訊",
            "矽光",
            "800g",
            "400g",
            "optical transceiver",
            "optical communication",
            "fiber optic",
            "silicon photonics",
        ],
        "光通訊",
    ),
    (["車用", "車電", "ev"], "車用電子"),
    (["電源", "電池", "bms", "充電"], "電源與儲能"),
    (["ai", "gpu", "nvidia"], "AI伺服器供應鏈"),
    (["通路", "代理", "distribution"], "IC通路"),
]

_TERTIARY_IND_CROSS_RULES: list[tuple[list[str], str, str]] = [
    # (keywords, industry_contains, target_group)
    (["晶圓", "wafer", "foundry", "fab"], "半導體", "半導體-晶圓代工/製造"),
    (["封測", "封裝", "測試", "packaging"], "半導體", "半導體-封測"),
    (["ic設計", "asic", "soc", "design"], "半導體", "半導體-IC設計"),
    (["記憶體", "dram", "flash", "ddr"], "半導體", "記憶體-DRAM/Flash"),
    (["伺服器", "server", "機殼", "主機板"], "電腦", "伺服器-硬體/代工"),
    (["筆電", "notebook", "pc"], "電腦", "PC/筆電-代工"),
    (["電源", "adapter", "psu"], "電子零組件", "電源供應-模組"),
    (["mlcc", "積層陶瓷電容", "多層陶瓷電容"], "電子零組件", "被動元件-MLCC"),
    (["晶片電阻", "電阻", "resistor"], "電子零組件", "被動元件-晶片電阻"),
    (["電感", "磁性", "inductor"], "電子零組件", "被動元件-電感/磁性元件"),
    (["鋁質電容", "固態電容", "電解電容"], "電子零組件", "被動元件-鋁質/固態電容"),
    (["連接器", "connector", "端子"], "電子零組件", "連接器"),
    (["散熱", "液冷", "風扇", "thermal"], "電子零組件", "散熱-液冷/風冷"),
    (["ccl", "銅箔", "載板", "玻纖", "abf"], "電子零組件", "PCB上游-材料/載板"),
    (["網通", "router", "switch", "wifi"], "通信", "網通設備"),
    (["光通訊", "光纖", "800g", "400g", "optical"], "通信", "光通訊"),
    (["面板", "顯示", "lcd", "oled", "micro led"], "光電", "顯示/面板"),
    (["鏡頭", "光學", "camera", "lense"], "光電", "光學鏡頭/模組"),
]

_COARSE_EXT_GROUP_SET = {
    "電子工業",
    "電子零組件業",
    "半導體業",
    "電腦及週邊設備業",
    "通信網路業",
    "光電業",
}

_NAME_REFINE_RULES: list[tuple[list[str], str]] = [
    (["國巨", "華新科", "禾伸堂", "信昌電"], "被動元件-MLCC"),
    (["大毅"], "被動元件-晶片電阻"),
    (["鈞寶"], "被動元件-電感/磁性元件"),
    (["鈺邦", "金山電", "凱美"], "被動元件-鋁質/固態電容"),
    (["台積電", "聯電", "力積電", "嘉晶", "台勝科", "昇陽半導體"], "半導體-晶圓製造/材料"),
    (["日月光", "京元電子", "超豐", "華東", "福懋科", "南茂"], "半導體-封測"),
    (["瑞昱", "聯詠", "義隆", "智原", "創意", "敦泰", "矽創", "威鋒", "芯鼎", "來頡", "力智", "奕力", "揚智", "迅杰", "盛群", "凌陽", "偉詮電"], "半導體-IC設計"),
    (["華邦電", "晶豪科", "創見", "宇瞻", "十銓"], "記憶體-DRAM/Flash"),
    (["友達", "群創", "凌巨", "明基材", "洋華", "TPK", "GIS"], "顯示/面板/觸控"),
    (["建漢", "明泰", "啟碁", "中磊", "智易", "海華", "居易", "正文", "瑞祺電通", "達運光電", "佳世達"], "網通設備/模組"),
    (["光聖", "全新", "耀登"], "光通訊/射頻"),
    (["金像電", "臻鼎", "嘉聯益", "競國"], "PCB-板廠"),
    (["立隆電", "佳必琪", "宏致", "一詮", "旺詮"], "電子零組件-被動/連接"),
    (["和碩", "英華達", "神腦", "瑞軒", "英群"], "電子代工/品牌"),
    (["川湖", "鑫禾", "富世達"], "伺服器/筆電機構件"),
    (["中環", "鈺德"], "儲存媒體/光碟"),
    (["華泰", "京鼎", "辛耘", "同欣電", "捷敏"], "半導體設備/封測供應鏈"),
    (["光罩"], "半導體-光罩"),
    (["茂矽", "璨圓", "鼎元", "光鋐", "宏齊", "佰鴻", "榮創"], "LED/化合物半導體"),
    (["順德"], "導線架/功率元件材料"),
    (["矽統", "聯陽", "瑞鼎", "立錡"], "半導體-IC設計"),
    (["佳能", "華晶科", "揚明光"], "光學模組/影像"),
    (["正崴", "台通", "鎰勝", "金橋", "全智科", "嘉基"], "連接器/線材/高速傳輸"),
    (["國碩", "元晶", "達能"], "太陽能/能源材料"),
    (["翔耀", "州巧", "達運", "瑞儀"], "面板零組件"),
    (["美律"], "聲學元件"),
    (["晶技"], "石英元件/時脈"),
    (["力特", "誠致"], "光電材料/偏光片"),
    (["融程電"], "工業電腦"),
    (["聯鈞", "統新"], "光通訊元件"),
    (["世芯", "矽力"], "半導體-ASIC/電源IC"),
    (["圓展"], "視訊會議設備"),
    (["遠傳"], "電信服務"),
    (["康控"], "聲學/精密機構"),
    (["榮科"], "PCB/電子材料"),
    (["科嘉", "乙盛"], "機構件/模組"),
    (["弘凱"], "LED元件"),
    (["創控"], "工控/自動化"),
    (["建興電"], "儲存裝置"),
    (["華寶", "華冠", "閎暉"], "手機ODM/終端"),
    (["谷崧", "綠點"], "機殼/機構件"),
    (["崇貿", "冠西電", "力信"], "電源管理/功率元件"),
    (["其樂達", "元砷", "遠茂", "凌航"], "電子零組件-利基"),
    (["F-IML", "科嘉-KY", "乙盛-KY", "康控-KY", "世芯-KY", "矽力*-KY", "三集瑞-KY"], "電子零組件-KY"),
]


def _second_refine_group(name: str, industry: str, cur_group: str, tags: list[str]) -> str:
    text = f"{name} {industry} {cur_group} {' '.join(tags)}".lower()
    for kws, grp in _SECONDARY_REFINE_RULES:
        for kw in kws:
            if kw.lower() in text:
                return grp
    return cur_group


def _third_refine_group(name: str, industry: str, cur_group: str, tags: list[str]) -> str:
    if not cur_group.endswith("-其他"):
        return cur_group
    text = f"{name} {industry} {' '.join(tags)} {cur_group}".lower()
    ind = str(industry or "")
    for kws, ind_kw, target in _TERTIARY_IND_CROSS_RULES:
        if ind_kw not in ind:
            continue
        hit = 0
        for kw in kws:
            if kw.lower() in text:
                hit += 1
        if hit >= 1:
            return target
    # 交叉兜底：若 tags 有 AI/伺服器/記憶體等高辨識度詞，直接覆蓋
    tags_l = " ".join(tags).lower()
    if "ai" in tags_l and ("伺服器" in ind or "電腦" in ind or "電子" in ind):
        return "AI伺服器供應鏈"
    if any(k in tags_l for k in ["ddr4", "ddr5", "dram", "nor flash", "nand flash"]):
        return "記憶體-DRAM/Flash"
    if any(k in tags_l for k in ["ccl", "銅箔", "abf載板"]):
        return "PCB上游-材料/載板"
    return cur_group


def _name_refine_group(name: str, cur_group: str) -> str:
    if not cur_group.endswith("-其他"):
        return cur_group
    nm = str(name or "")
    for kws, grp in _NAME_REFINE_RULES:
        for kw in kws:
            if kw in nm:
                return grp
    return cur_group


def secondary_refine_theme_cache(db: Session) -> dict[str, Any]:
    try:
        prof_rows = db.execute(
            text("SELECT stock_id, summary FROM stock_profile")
        ).fetchall()
    except Exception:
        prof_rows = []
    profile_map = {str(r[0]): str(r[1] or "") for r in prof_rows if r and r[0]}
    try:
        web_rows = db.execute(
            # Full-page keywords include navigation/footer text and previously
            # caused an unrelated mention of generic "optical" to classify
            # machinery, chemicals, eyewear and camera-lens companies as
            # optical-transceiver vendors. Only first-party page metadata is
            # suitable for this low-confidence refinement step.
            text("SELECT stock_id, meta_desc FROM stock_profile_web")
        ).fetchall()
    except Exception:
        web_rows = []
    web_map = {str(r[0]): str(r[1] or "") for r in web_rows if r and r[0]}
    try:
        ext_rows = db.execute(
            text("SELECT stock_id, ext_group FROM stock_external_class")
        ).fetchall()
    except Exception:
        ext_rows = []
    ext_map = {str(r[0]): str(r[1] or "") for r in ext_rows if r and r[0]}
    rows = db.execute(
        text(
            """
            SELECT stock_id, name, industry, precise_group, hot_tags
            FROM stock_theme_cache
            """
        )
    ).fetchall()
    import datetime as _dt
    now = _dt.datetime.now().isoformat(timespec="seconds")
    changed = 0
    still_other = 0
    for sid, name, industry, grp, hot_tags in rows:
        sid_s = str(sid or "").strip()
        if not sid_s:
            continue
        cur_group = str(grp or "").strip()
        if not cur_group:
            cur_group = infer_precise_group(sid_s, str(industry or "未知"), str(name or ""))
        try:
            tags = json.loads(str(hot_tags or "[]"))
            if not isinstance(tags, list):
                tags = []
        except Exception:
            tags = []
        tags = [str(x).strip() for x in tags if str(x).strip()]
        nm = str(name or "")
        ind = str(industry or "")
        summary = profile_map.get(sid_s, "")
        web_kw = web_map.get(sid_s, "")
        ext_tags = tags[:]
        if summary:
            ext_tags.append(summary)
        if web_kw:
            ext_tags.append(web_kw)
        new_group = _second_refine_group(f"{nm} {summary} {web_kw}", ind, cur_group, ext_tags)
        new_group = _third_refine_group(f"{nm} {summary} {web_kw}", ind, new_group, ext_tags)
        new_group = _name_refine_group(nm, new_group)
        ext_group = ext_map.get(sid_s, "").strip()
        if new_group.endswith("-其他") and ext_group and ext_group not in _COARSE_EXT_GROUP_SET:
            new_group = ext_group
        override_group = str(_HOT_TOPIC_OVERRIDES.get(sid_s, {}).get("precise_group") or "").strip()
        if override_group:
            new_group = override_group
        recomputed_tags = compose_hot_tags(
            stock_id=sid_s,
            stock_name=nm,
            industry=ind,
            precise_group=new_group,
        )
        merged_tags: list[str] = []
        for tag in [*tags, *recomputed_tags]:
            s = str(tag or "").strip()
            if s and s not in merged_tags:
                merged_tags.append(s)
        if new_group != cur_group or merged_tags != tags:
            db.execute(
                text(
                    """
                    UPDATE stock_theme_cache
                    SET precise_group=:g, hot_tags=:tags, updated_at=:ts
                    WHERE stock_id=:sid
                    """
                ),
                {
                    "g": new_group,
                    "tags": json.dumps(merged_tags[:8], ensure_ascii=False),
                    "ts": now,
                    "sid": sid_s,
                },
            )
            changed += 1
            cur_group = new_group
        if cur_group.endswith("-其他"):
            still_other += 1
    db.commit()
    total = db.execute(text("SELECT COUNT(1) FROM stock_theme_cache")).fetchone()
    return {
        "ok": True,
        "changed": changed,
        "still_other": still_other,
        "total": int(total[0] if total else 0),
        "updated_at": now,
    }
