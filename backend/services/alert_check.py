# backend/services/alert_check.py - 盤後檢查並寫入告警
from datetime import date
from sqlalchemy.orm import Session

from backend.models import AlertLog
from backend.services.screening_engine import screening_high_risk, screening_seven_factors, generate_signal


def run_alert_check(db: Session, as_of: date) -> int:
    """
    檢查高危險出貨股、強勢買進訊號，寫入 alert_log。
    回傳新增筆數。
    """
    count = 0
    high_risk = screening_high_risk(db, as_of, min_volume=1000)
    for r in high_risk[:30]:
        msg = f"高危險出貨 {r.get('stock_id')} {r.get('name')} 漲幅{r.get('rise_pct')}% 主力賣超"
        db.add(AlertLog(alert_type="high_risk", stock_id=r["stock_id"], message=msg, sent="0"))
        count += 1
    seven = screening_seven_factors(db, as_of, min_volume=1000)
    high_risk_ids = {x["stock_id"] for x in high_risk}
    for item in seven:
        if item.get("count_bull", 0) >= 5 and item["stock_id"] not in high_risk_ids:
            sig = generate_signal(db, item["stock_id"], as_of, seven_result=item, high_risk_result=None)
            if sig.get("signal_type") == "strong_buy":
                msg = f"強勢買進 {item['stock_id']} {item.get('name')} 收盤{sig.get('close')} 目標{sig.get('target_price')}"
                db.add(AlertLog(alert_type="strong_buy", stock_id=item["stock_id"], message=msg, sent="0"))
                count += 1
    db.commit()
    return count
