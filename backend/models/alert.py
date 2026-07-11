# backend/models/alert.py
from sqlalchemy import Column, Integer, String, Date, DateTime
from sqlalchemy.sql import func
from backend.database import Base


class AlertLog(Base):
    __tablename__ = "alert_log"

    id = Column(Integer, primary_key=True, autoincrement=True)
    created_at = Column(DateTime, server_default=func.now())
    alert_type = Column(String(32), nullable=False)  # high_risk, strong_buy, ...
    stock_id = Column(String(10), nullable=True)
    message = Column(String(512), nullable=True)
    sent = Column(String(16), default="0")  # 0=未送, 1=已送
