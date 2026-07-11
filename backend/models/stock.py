# backend/models/stock.py
from sqlalchemy import Column, String, Date, Integer, Float
from backend.database import Base


class StockBasic(Base):
    __tablename__ = "stock_basic"

    stock_id = Column(String(10), primary_key=True)
    name = Column(String(64), nullable=True)
    industry = Column(String(64), nullable=True)
    list_date = Column(Date, nullable=True)
    type = Column(String(16), nullable=True)  # twse / tpex
    updated_at = Column(String(24), nullable=True)
