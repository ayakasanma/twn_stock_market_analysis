# backend/models/custodian.py
from sqlalchemy import Column, String, Date, Integer, Float
from backend.database import Base


class CustodianShareholders(Base):
    """集保戶數／股權分級（可彙總得到集保戶數）"""
    __tablename__ = "custodian_shareholders"

    date = Column(Date, primary_key=True)
    stock_id = Column(String(10), primary_key=True)
    holding_shares_level = Column(String(32), primary_key=True)  # 1-999, 1000-5000, ...
    people = Column(Integer, default=0)
    percent = Column(Float, default=0)
    unit = Column(Integer, default=0)
