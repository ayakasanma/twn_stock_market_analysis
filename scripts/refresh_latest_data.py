from datetime import date

import pandas as pd
from sqlalchemy import text

from backend.database import SessionLocal
from backend.services.data_loader import get_finmind_api, load_kline, _safe_int
from backend.services.sql_compat import FOUR_DIGIT_STOCK_SQL
from backend.models import InstitutionalDaily


def main() -> None:
    db = SessionLocal()
    try:
        start = date(2024, 1, 1)
        end = date(2024, 4, 1)
        # 先抓數值型 4 碼股票，按代號前段優先，快速讓篩選頁可用
        stock_ids = [
            sid
            for (sid,) in db.execute(
                text(
                    f"""
                    SELECT stock_id
                    FROM stock_basic
                    WHERE {FOUR_DIGIT_STOCK_SQL}
                    ORDER BY stock_id
                    LIMIT 250
                    """
                )
            ).fetchall()
        ]
        print(f"targets: {len(stock_ids)} stocks, range {start}~{end}")

        api = get_finmind_api()
        total_inst = 0
        total_k = 0
        inst_ok = 0
        k_ok = 0

        for i, sid in enumerate(stock_ids, 1):
            # institutional
            try:
                df = api.taiwan_stock_institutional_investors(
                    stock_id=str(sid),
                    start_date=start.strftime("%Y-%m-%d"),
                    end_date=end.strftime("%Y-%m-%d"),
                )
                if df is not None and not df.empty:
                    df["date"] = pd.to_datetime(df["date"], errors="coerce").dt.date
                    for _, row in df.iterrows():
                        db.merge(
                            InstitutionalDaily(
                                date=row["date"],
                                stock_id=str(row["stock_id"]),
                                name=str(row.get("name", "")),
                                buy=_safe_int(row.get("buy", 0), 0),
                                sell=_safe_int(row.get("sell", 0), 0),
                            )
                        )
                        total_inst += 1
                    db.commit()
                    inst_ok += 1
            except Exception:
                pass

            # kline
            try:
                c = load_kline(db, sid, start, end)
                total_k += c
                if c > 0:
                    k_ok += 1
            except Exception:
                pass

            if i % 25 == 0:
                print(
                    f"processed {i}/{len(stock_ids)} | inst_ok={inst_ok} inst_rows={total_inst} "
                    f"| k_ok={k_ok} k_rows={total_k}"
                )
        print(f"done | inst_ok={inst_ok}/{len(stock_ids)} inst_rows={total_inst} | k_ok={k_ok}/{len(stock_ids)} k_rows={total_k}")
    finally:
        db.close()


if __name__ == "__main__":
    main()
