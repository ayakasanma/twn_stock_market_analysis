# backend/models/institutional.py
from sqlalchemy import Column, String, Date, Integer, BigInteger
from backend.database import Base


class InstitutionalDaily(Base):
    __tablename__ = "institutional_daily"

    date = Column(Date, primary_key=True)
    stock_id = Column(String(10), primary_key=True)
    name = Column(String(32), primary_key=True)  # Foreign_Investor, Investment_Trust, Dealer_Hedging, Dealer_Self
    buy = Column(BigInteger, default=0)
    sell = Column(BigInteger, default=0)
