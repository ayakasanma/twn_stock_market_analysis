# backend/models/branch_point.py
from sqlalchemy import Column, String, Float, Integer
from backend.database import Base


class BranchPointNature(Base):
    """分點性質標註：隔日沖、散戶、公司派、囤貨主力、波段主力、外資/投信/自營"""
    __tablename__ = "branch_point_nature"

    securities_trader_id = Column(String(16), primary_key=True)
    securities_trader = Column(String(64), nullable=True)
    nature = Column(String(32), nullable=True)  # next_day, retail, company, accumulate, swing, foreign, trust, dealer
    win_rate = Column(Float, nullable=True)
    avg_hold_days = Column(Float, nullable=True)
    note = Column(String(256), nullable=True)
