# backend/models/kline.py
from sqlalchemy import Column, String, Date, Float, BigInteger
from backend.database import Base


class KLineTechnical(Base):
    __tablename__ = "kline_technical"

    date = Column(Date, primary_key=True)
    stock_id = Column(String(10), primary_key=True)
    open = Column(Float, nullable=True)
    high = Column(Float, nullable=True)
    low = Column(Float, nullable=True)
    close = Column(Float, nullable=True)
    volume = Column(BigInteger, default=0)
    # 衍生
    kd_k = Column(Float, nullable=True)
    kd_d = Column(Float, nullable=True)
    boll_upper = Column(Float, nullable=True)
    boll_mid = Column(Float, nullable=True)
    boll_lower = Column(Float, nullable=True)
    ma20 = Column(Float, nullable=True)  # 月線
    ma20_slope_pct = Column(Float, nullable=True)  # 月線斜率 %
