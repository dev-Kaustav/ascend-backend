"""Single definition of "expired" for inventory, shared by allocation
(app/services/order.py) and the inventory read path (app/services/admin.py).

D1: a batch is expired when it has an expiry_date and that date is strictly
before the current business date. A batch expiring today is still good today
and remains allocatable. A batch with no expiry_date is not expired and
remains allocatable (existing FEFO ordering already sorts it last).

expired_batch_criterion and allocatable_batch_criterion are exact complements
over every SKUBatch row, including expiry_date IS NULL. A gap between them
would produce stock that is neither allocatable nor reported as expired —
invisible stock, which is precisely what D1 exists to prevent.

This is a leaf module: it imports from app.models and sqlalchemy only, never
from another service.
"""
from datetime import date

from sqlalchemy import and_, func, or_

from app.models import Order, OrderItem, SKUBatch
from app.models.enums import OrderStatus


def current_business_date() -> date:
    # Named seam so tests can substitute a fixed date. Every caller MUST reach
    # this as an attribute of this module (e.g. `inventory_service.current_business_date()`)
    # rather than binding it via `from app.services.inventory import current_business_date`
    # at import time — a from-import binds the original function object, so
    # monkeypatching this attribute later silently does nothing and the test
    # becomes a wall-clock test.
    return date.today()


def expired_batch_criterion(as_of: date):
    """A batch is expired when it has an expiry_date strictly before as_of."""
    return and_(SKUBatch.expiry_date.isnot(None), SKUBatch.expiry_date < as_of)


def allocatable_batch_criterion(as_of: date):
    """Exact complement of expired_batch_criterion over every row, including
    expiry_date IS NULL (not expired) and expiry_date == as_of (still good today)."""
    return or_(SKUBatch.expiry_date.is_(None), SKUBatch.expiry_date >= as_of)


def available_quantities(db, warehouse_id: int, sku_ids) -> dict[int, int]:
    """Units the allocator could reserve right now, per sku, at one warehouse (INVT-07).

    Same grain and same expression as the batch loop in app/services/order.py: the sum of
    (remaining_quantity - reserved_quantity) over allocatable batches. Deliberately NOT
    Inventory.total_quantity - Inventory.reserved_quantity, which counts expired units and
    so over-reports. SKUs with no allocatable batch are absent from the mapping; callers
    read a missing key as zero.
    """
    sku_ids = list(sku_ids)
    if not sku_ids:
        return {}
    as_of = current_business_date()
    rows = (
        db.query(
            SKUBatch.sku_id,
            func.sum(SKUBatch.remaining_quantity - SKUBatch.reserved_quantity),
        )
        .filter(
            SKUBatch.sku_id.in_(sku_ids),
            SKUBatch.warehouse_id == warehouse_id,
            SKUBatch.remaining_quantity > SKUBatch.reserved_quantity,
            allocatable_batch_criterion(as_of),
        )
        .group_by(SKUBatch.sku_id)
        .all()
    )
    return {sku_id: int(total or 0) for sku_id, total in rows}


def promisable_quantities(db, warehouse_id: int, sku_ids=None) -> dict[int, int]:
    """Available to promise, per sku, at one warehouse: what the allocator could reserve now, less
    what pending orders (booked, not yet accepted) already ask for. It is what a salesman can still
    book without the order coming up short at acceptance. Never below 0. `sku_ids` None means every
    SKU that has allocatable stock or pending demand here.

    Advisory: nothing is held at booking. Acceptance allocates under row locks and is the authority.
    """
    ids = None if sku_ids is None else list(sku_ids)
    if ids is not None and not ids:
        return {}
    as_of = current_business_date()
    stock = db.query(SKUBatch.sku_id, func.sum(SKUBatch.remaining_quantity - SKUBatch.reserved_quantity)).filter(
        SKUBatch.warehouse_id == warehouse_id,
        SKUBatch.remaining_quantity > SKUBatch.reserved_quantity,
        allocatable_batch_criterion(as_of),
    )
    demand = db.query(OrderItem.sku_id, func.sum(OrderItem.quantity)).join(Order, Order.id == OrderItem.order_id).filter(
        Order.status == OrderStatus.PENDING,
        Order.from_entity_type == "WAREHOUSE",
        Order.from_entity_id == warehouse_id,
        Order.to_entity_type == "RETAILER",
    )
    if ids is not None:
        stock = stock.filter(SKUBatch.sku_id.in_(ids))
        demand = demand.filter(OrderItem.sku_id.in_(ids))
    available = {sku_id: int(total or 0) for sku_id, total in stock.group_by(SKUBatch.sku_id).all()}
    booked = {sku_id: int(total or 0) for sku_id, total in demand.group_by(OrderItem.sku_id).all()}
    return {sku_id: max(available.get(sku_id, 0) - booked.get(sku_id, 0), 0) for sku_id in (ids if ids is not None else set(available) | set(booked))}
