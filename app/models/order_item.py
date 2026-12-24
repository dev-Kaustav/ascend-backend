from sqlalchemy import Column, Integer, Numeric, ForeignKey
from sqlalchemy.orm import relationship

from app.db.base import Base

class OrderItem(Base):
    __tablename__ = "order_items"

    id = Column(Integer, primary_key=True, index=True)
    order_id = Column(Integer, ForeignKey("orders.id"), nullable=False)
    sku_id = Column(Integer, ForeignKey("skus.id"), nullable=False)
    # `quantity` is what is supplied and billed. `ordered_quantity` is what the shop asked for,
    # kept when acceptance supplies less (partial fulfilment); NULL on lines from before it existed.
    quantity = Column(Integer, nullable=False)
    ordered_quantity = Column(Integer, nullable=True)
    unit_price = Column(Numeric(12, 2), nullable=False)
    discount_amount = Column(Numeric(12, 2), default=0, nullable=False)

    order = relationship("Order", back_populates="items")
    taxes = relationship("OrderItemTax", back_populates="order_item", cascade="all, delete-orphan", lazy="selectin")
    order_item_batches = relationship("OrderItemBatch", back_populates="order_item", cascade="all, delete-orphan")
