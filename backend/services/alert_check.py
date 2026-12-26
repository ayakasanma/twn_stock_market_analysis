# backend/services/alert_check.py - 盤後檢查並寫入告警
from __future__ import annotations

from datetime import date, datetime
from sqlalchemy import text
from sqlalchemy.orm import Session

from backend.models import AlertLog
from backend.services.screening_engine import screening_high_risk, screening_seven_factors, generate_signal


def _to_date(value: date | datetime | str) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value)[:10])


def run_alert_check(db: Session, as_of: date) -> int:
    """
    檢查高危險出貨股、強勢買進訊號，寫入 alert_log（同日同類型同股自動去重）。
    回傳新增筆數。
    """
    as_of_d = _to_date(as_of)
    as_of_iso = as_of_d.isoformat()
    existing_rows = db.execute(
        text(
            """
            SELECT alert_type, stock_id FROM alert_log
            WHERE message LIKE :tag
               OR substr(COALESCE(created_at, ''), 1, 10) = :as_of
            """
        ),
        {"tag": f"[{as_of_iso}]%", "as_of": as_of_iso},
    ).fetchall()
    existing = {(str(r[0]), str(r[1])) for r in existing_rows if r and r[0] and r[1]}

    count = 0
    high_risk = screening_high_risk(db, as_of_d, min_volume=1000)
    for r in high_risk[:30]:
        sid = str(r["stock_id"])
        if ("high_risk", sid) in existing:
            continue
        rise = r.get("rise_pct")
        rise_text = f" 漲幅{float(rise):.1f}%" if rise is not None else ""
        msg = f"[{as_of_iso}] 高危險出貨 {sid} {r.get('name', '')}{rise_text} 主力賣超"
        db.add(AlertLog(alert_type="high_risk", stock_id=sid, message=msg, sent="0"))
        existing.add(("high_risk", sid))
        count += 1
    seven = screening_seven_factors(db, as_of_d, min_volume=1000)
    high_risk_ids = {str(x["stock_id"]) for x in high_risk}
    for item in seven:
        sid = str(item["stock_id"])
        if ("strong_buy", sid) in existing:
            continue
        if item.get("count_bull", 0) >= 5 and sid not in high_risk_ids:
            sig = generate_signal(db, sid, as_of_d, seven_result=item, high_risk_result=None)
            if sig.get("signal_type") == "strong_buy":
                msg = (
                    f"[{as_of_iso}] 強勢買進 {sid} {item.get('name', '')} "
                    f"收盤{sig.get('close')} 目標{sig.get('target_price')}"
                )
                db.add(AlertLog(alert_type="strong_buy", stock_id=sid, message=msg, sent="0"))
                existing.add(("strong_buy", sid))
                count += 1
    db.commit()
    return count
