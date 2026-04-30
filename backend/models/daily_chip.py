# backend/models/daily_chip.py
from sqlalchemy import Column, String, Date, Integer, Float, BigInteger
from backend.database import Base


class DailyChip(Base):
    """每日籌碼：分點買賣（對應 FinMind TaiwanStockTradingDailyReport）"""
    __tablename__ = "daily_chip"

    date = Column(Date, primary_key=True)
    stock_id = Column(String(10), primary_key=True)
    securities_trader_id = Column(String(16), primary_key=True)
    securities_trader = Column(String(64), nullable=True)
    price = Column(Float, nullable=True)
    buy = Column(BigInteger, default=0)
    sell = Column(BigInteger, default=0)
