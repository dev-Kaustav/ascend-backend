"""Set a SKU's stock at a warehouse to a physical count, recorded in the ledger as an adjustment.

Keeps invariants I1-I4 (docs/inventory-invariants.md): every unit moved changes a batch, the
inventory row and an inventory_transactions row together. Stock held for open orders is never
taken, so a count below the reserved quantity is refused rather than half-applied.
"""

from sqlalchemy.orm import Session

from app.models import Inventory, InventoryTransaction, SKUBatch
from app.models.enums import TransactionType


class StockCountError(ValueError):
    pass


def adjust_to_count(db: Session, sku_id: int, warehouse_id: int, counted: int) -> int:
    """Moves stock at (sku, warehouse) to `counted` and returns the change (0 when the books
    already match). Does not commit: the caller decides whether the adjustment stands.

    A surplus becomes a new batch with no dates, which FEFO allocation already sorts last.
    A shortfall comes out of the unreserved stock of the earliest-expiring batches first,
    the same order allocation uses."""
    if counted < 0:
        raise StockCountError("A count cannot be negative.")
    inventory = (
        db.query(Inventory)
        .filter(Inventory.sku_id == sku_id, Inventory.warehouse_id == warehouse_id)
        .with_for_update()
        .first()
    )
    if inventory is None:
        inventory = Inventory(sku_id=sku_id, warehouse_id=warehouse_id, total_quantity=0, reserved_quantity=0)
        db.add(inventory)
    if counted < inventory.reserved_quantity:
        raise StockCountError(
            f"Counted {counted}, but {inventory.reserved_quantity} are held for open orders."
        )

    change = counted - inventory.total_quantity
    if change > 0:
        batch = SKUBatch(
            sku_id=sku_id, warehouse_id=warehouse_id,
            quantity_received=change, remaining_quantity=change, reserved_quantity=0,
        )
        db.add(batch)
        db.flush()
        db.add(InventoryTransaction(
            sku_id=sku_id, warehouse_id=warehouse_id, batch_id=batch.id,
            transaction_type=TransactionType.ADJUST_IN, quantity=change,
        ))
    elif change < 0:
        short = -change
        batches = (
            db.query(SKUBatch)
            .filter(
                SKUBatch.sku_id == sku_id,
                SKUBatch.warehouse_id == warehouse_id,
                SKUBatch.remaining_quantity > SKUBatch.reserved_quantity,
            )
            .order_by(SKUBatch.expiry_date.is_(None), SKUBatch.expiry_date.asc(), SKUBatch.id.asc())
            .with_for_update()
            .all()
        )
        for batch in batches:
            if short == 0:
                break
            take = min(short, batch.remaining_quantity - batch.reserved_quantity)
            batch.remaining_quantity -= take
            db.add(InventoryTransaction(
                sku_id=sku_id, warehouse_id=warehouse_id, batch_id=batch.id,
                transaction_type=TransactionType.ADJUST_OUT, quantity=take,
            ))
            short -= take
        if short:
            # Only possible when the batches already disagree with the inventory row (I3).
            raise StockCountError(
                f"The batches hold {short} fewer unreserved units than the inventory row says."
            )
    inventory.total_quantity = counted
    return change
