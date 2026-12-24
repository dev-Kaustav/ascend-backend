from sqlalchemy import Column, DateTime, ForeignKey, Integer, Numeric, String
from sqlalchemy.orm import relationship
from sqlalchemy.sql import func

from app.db.base import Base


class ShopCreditEntry(Base):
    """A shop's credit: money it has paid that no bill is using yet.

    Each row moves money between one order and the shop's credit. A positive amount takes cash off
    the order into credit (a short supply left the bill smaller than what was collected); a
    negative amount spends credit on the order (the shop's next bill). An order's balance adds its
    entries (finance.calculate_order_outstanding), and the shop's credit is the sum of its rows.
    The payments themselves are never edited, so cash reports still show where cash was taken.
    """

    __tablename__ = "shop_credit_entries"

    id = Column(Integer, primary_key=True, index=True)
    retailer_id = Column(Integer, ForeignKey("retailers.id"), nullable=False, index=True)
    order_id = Column(Integer, ForeignKey("orders.id"), nullable=False, index=True)
    amount = Column(Numeric(12, 2), nullable=False)
    note = Column(String, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    order = relationship("Order", back_populates="shop_credit_entries")
