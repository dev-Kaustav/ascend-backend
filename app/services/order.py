from datetime import datetime, date, time as dtime, timezone
from decimal import Decimal
from sqlalchemy.orm import Session, selectinload
from sqlalchemy import and_, func

from app.models import (
    Order,
    OrderItem,
    OrderItemBatch,
    OrderItemTax,
    OrderTrail,
    Beat,
    SKUBatch,
    Inventory,
    InventoryTransaction,
    Retailer,
    Account,
    CreditNote,
    Employee,
    SKU,
    ShopCreditEntry,
    Warehouse,
)
from app.models.user import User
from app.schemas.order import OrderCreate, StatusUpdate
from app.models.enums import OrderStatus, TransactionType, PaymentStatus, PaymentMode
from app.services.finance import (
    ZERO,
    calculate_order_item_totals,
    calculate_order_outstanding,
    order_balance,
    calculate_order_totals,
    pack_line,
    _round_money,
)
from app.services.invoice import issue_invoice_for_order
from app.services.outlet_geo import DELIVERY_GPS_ACCURACY_MAX_M, record_delivery_location
from app.services.transactions import transactional_session
from app.core.deps import get_role_value
# Module-qualified import (not a from-import): current_business_date is looked
# up at call time as inventory_service.current_business_date(), which is what
# lets tests monkeypatch the seam (D1).
from app.services import inventory as inventory_service


class InsufficientStockError(Exception):
    pass


class RetailerAccessError(Exception):
    pass


class StatusTransitionForbiddenError(Exception):
    pass


class OrderScopeError(Exception):
    pass


class OrderNotFoundError(ValueError):
    pass


# Single authority for both legality (is this (from, to) pair reachable at all?) and role
# (which non-admin roles may perform it?). A (from, to) pair absent from this table is an
# illegal transition; the mapped frozenset is the set of non-admin roles permitted to make
# it. RETURNED is reserved for a future partial-cancellation feature (D1) and deliberately
# appears on neither side of any row here.
_ALLOWED_TRANSITIONS: dict[tuple[OrderStatus, OrderStatus], frozenset[str]] = {
    # READY_TO_SHIP accepts the order, reserves stock and issues its invoice.
    (OrderStatus.PENDING, OrderStatus.READY_TO_SHIP): frozenset({"WAREHOUSE_MANAGER"}),
    # The office picks the rider and sends the order out in one step. There is no separate
    # rider-accept/pickup step (DRIVER_ASSIGNED is history only;
    # migration 0076 moved the orders that were in it back to READY_TO_SHIP).
    (OrderStatus.READY_TO_SHIP, OrderStatus.OUT_FOR_DELIVERY): frozenset({"WAREHOUSE_MANAGER"}),
    (OrderStatus.OUT_FOR_DELIVERY, OrderStatus.DELIVERED): frozenset({"DRIVER"}),
    # 2026-12-12: among staff only the office cancels; the warehouse manager and the rider
    # ("Refused at shop") no longer can.
    (OrderStatus.PENDING, OrderStatus.CANCELLED): frozenset({"ADMIN", "RETAILER"}),
    # Retailer included per amended D2 (2026-08-16): a retailer may cancel until the goods
    # leave — READY_TO_SHIP is accepted but not yet dispatched, so this is still self-serve.
    (OrderStatus.READY_TO_SHIP, OrderStatus.CANCELLED): frozenset({"ADMIN", "RETAILER"}),
    (OrderStatus.OUT_FOR_DELIVERY, OrderStatus.CANCELLED): frozenset({"ADMIN"}),
    # 2026-12-10: the office can cancel a delivered bill (a wrong or duplicate bill). Admin only.
    # The dispatched stock comes back like any cancel after dispatch; the invoice is kept and any
    # payment is left for metrics.cancelled_money to put right.
    (OrderStatus.DELIVERED, OrderStatus.CANCELLED): frozenset({"ADMIN"}),
}


def allowed_next_statuses(current: OrderStatus) -> frozenset[OrderStatus]:
    return frozenset(to for (frm, to) in _ALLOWED_TRANSITIONS if frm == current)


def roles_for_transition(current: OrderStatus, next_status: OrderStatus) -> frozenset[str]:
    return _ALLOWED_TRANSITIONS.get((current, next_status), frozenset())


def _retailer_scope_id(current_user):
    """The shop a RETAILER user may act on, or None.

    A user is linked to a retailer record on first OTP login, from a mobile-number match alone
    (D-20), before they have confirmed the shop is theirs. Until `shop_confirmed_at` is set the
    link grants no access to that shop's orders, exactly as the /store routes already enforce.
    """
    if getattr(current_user, "shop_confirmed_at", None) is None:
        return None
    return getattr(current_user, "retailer_id", None)


def _check_role_for_transition(current_user, next_status: OrderStatus, order: "Order"):
    role = get_role_value(current_user)
    allowed = roles_for_transition(order.status, next_status)
    # Blanket admin override, preserved pre-existing behaviour (not a D2 row). The table
    # enumerates role-specific grants; it does not withdraw admin's ability to advance an
    # order. See 03-CONTEXT.md judgement call 1.
    if role == "ADMIN":
        return
    if role == "RETAILER":
        retailer_id = _retailer_scope_id(current_user)
        if not retailer_id or retailer_id != order.to_entity_id:
            raise StatusTransitionForbiddenError("Order does not belong to your account")
        # Fall through to the table check below — a retailer is only listed on
        # (PENDING|READY_TO_SHIP, CANCELLED); any other transition is
        # denied by the membership check.
    if role == "DRIVER":
        if (
            not getattr(current_user, "employee_id", None)
            or current_user.employee_id != order.delivery_driver_id
        ):
            raise StatusTransitionForbiddenError("Order is not assigned to this driver")
    if role not in allowed:
        raise StatusTransitionForbiddenError(
            f"Role {role} cannot move order from {order.status.value} to {next_status.value}"
        )

def _is_outgoing_order(order: Order) -> bool:
    return order.from_entity_type == "WAREHOUSE" and order.to_entity_type == "RETAILER"


def _salesman_created_order(order: Order, current_user) -> bool:
    # salesman_id also attributes admin/storefront orders; the creation trail proves authorship.
    return (
        get_role_value(current_user) == "SALESMAN"
        and bool(getattr(current_user, "employee_id", None))
        and _is_outgoing_order(order)
        and any(
            trail.description == "Order created"
            and trail.order_status == OrderStatus.PENDING
            and trail.changed_by_id == current_user.id
            for trail in order.trails
        )
    )


def _assert_order_in_scope(current_user, order: Order, db: Session):
    role = get_role_value(current_user)
    if role in {"ADMIN", "ACCOUNTANT", "WAREHOUSE_MANAGER"}:
        return
    if role == "SALESMAN":
        employee_id = getattr(current_user, "employee_id", None)
        if not employee_id:
            raise OrderScopeError("Salesman missing employee record")
        if _salesman_created_order(order, current_user):
            return
        retailer = db.query(Retailer).filter(Retailer.id == order.to_entity_id).first()
        if not retailer or retailer.assigned_salesman_id != employee_id:
            raise OrderScopeError("Order retailer is not assigned to this salesman")
        return
    if role == "DRIVER":
        employee_id = getattr(current_user, "employee_id", None)
        if not employee_id or order.delivery_driver_id != employee_id:
            raise OrderScopeError("Order is not assigned to this driver")
        return
    if role == "RETAILER":
        retailer_id = _retailer_scope_id(current_user)
        if not retailer_id or order.to_entity_id != retailer_id:
            raise OrderScopeError("Order does not belong to your account")
        return
    raise OrderScopeError("Order access is not permitted for this role")


def scoped_orders_query(db: Session, current_user):
    query = db.query(Order).filter(
        Order.from_entity_type == "WAREHOUSE",
        Order.to_entity_type == "RETAILER",
    )
    role = get_role_value(current_user)
    if role in {"ADMIN", "ACCOUNTANT", "WAREHOUSE_MANAGER"}:
        return query
    if role == "SALESMAN":
        employee_id = getattr(current_user, "employee_id", None)
        if not employee_id:
            raise OrderScopeError("Salesman missing employee record")
        return query.join(Retailer, Retailer.id == Order.to_entity_id).filter(
            (Retailer.assigned_salesman_id == employee_id)
            | Order.trails.any(and_(
                OrderTrail.description == "Order created",
                OrderTrail.order_status == OrderStatus.PENDING,
                OrderTrail.changed_by_id == current_user.id,
            ))
        )
    if role == "DRIVER":
        employee_id = getattr(current_user, "employee_id", None)
        if not employee_id:
            raise OrderScopeError("Driver missing employee record")
        return query.filter(Order.delivery_driver_id == employee_id)
    if role == "RETAILER":
        retailer_id = _retailer_scope_id(current_user)
        if not retailer_id:
            raise OrderScopeError("Retailer missing retailer record")
        return query.filter(Order.to_entity_id == retailer_id)
    raise OrderScopeError("Order access is not permitted for this role")

def order_form_lookups(db: Session, current_user):
    """Lookups for the order-creation form, scoped the same way create_outgoing_order
    scopes its write. A salesman sees only the retailers assigned to them, so the form
    cannot offer a retailer the POST would reject with RetailerAccessError.

    Deliberately narrower than /admin/lookups: no salesmen, warehouse managers, drivers
    or beats. Those are admin-console lookups; an order form needs retailers, SKUs,
    warehouses and brands, and nothing on this endpoint should widen a salesman's read
    surface beyond what they already have.
    """
    from app.services.admin import list_brands, list_retailers, list_skus, list_warehouses

    role = get_role_value(current_user)
    if role in {"ADMIN", "ACCOUNTANT"}:
        retailers = list_retailers(db)
    elif role == "SALESMAN":
        employee_id = getattr(current_user, "employee_id", None)
        if not employee_id:
            raise OrderScopeError("Salesman missing employee record")
        retailers = (
            db.query(Retailer)
            .filter(Retailer.assigned_salesman_id == employee_id)
            .order_by(Retailer.name.asc())
            .all()
        )
    else:
        raise OrderScopeError("Order creation is not permitted for this role")

    return {
        "retailers": retailers,
        "skus": list_skus(db),
        "warehouses": list_warehouses(db),
        "brands": list_brands(db),
    }


def _registered_shop_state(retailer: Retailer | None) -> str | None:
    """The one place GST state is chosen (D-35): the retailer's registered shop state, never the
    state of a chosen delivery address. Order tax rows and Invoice.place_of_supply/is_inter_state
    both go through here; a delivery address in another state only changes the printed Ship To."""
    return getattr(retailer, "state", None)


def _is_inter_state(warehouse: Warehouse | None, retailer: Retailer | None) -> bool:
    warehouse_state = getattr(warehouse, "state", None)
    retailer_state = _registered_shop_state(retailer)
    return bool(warehouse_state and retailer_state and warehouse_state != retailer_state)

def _fallback_tax_rate(item) -> Decimal:
    # tax.rate arrives as a float here: the caller passes the request item, whose taxes are
    # OrderItemTaxCreate (rate: float), not the persisted OrderItemTax (rate: Numeric). Summing
    # those onto a Decimal start value raises TypeError, which no caller catches, so every order
    # carrying a tax line 500s. Normalise through str() so 2.5 stays 2.5 rather than picking up
    # the binary-float tail Decimal(2.5) would.
    return sum(
        (Decimal(str(tax.rate)) for tax in getattr(item, "taxes", []) or [] if tax.rate),
        Decimal("0"),
    )

def _tax_rows_for_item(sku: SKU | None, item, inter_state: bool) -> list[dict]:
    sgst = getattr(sku, "sgst_percent", None) or Decimal("0")
    cgst = getattr(sku, "cgst_percent", None) or Decimal("0")
    igst = getattr(sku, "igst_percent", None) or Decimal("0")
    fallback = _fallback_tax_rate(item)
    if inter_state:
        rate = igst or (sgst + cgst) or fallback
        return [{"tax_type": "IGST", "rate": _round_money(rate)}] if rate > 0 else []
    if sgst or cgst:
        rows = []
        if cgst:
            rows.append({"tax_type": "CGST", "rate": _round_money(cgst)})
        if sgst:
            rows.append({"tax_type": "SGST", "rate": _round_money(sgst)})
        return rows
    fallback_same_state = fallback or igst
    if fallback_same_state:
        half = _round_money(fallback_same_state / 2)
        return [{"tax_type": "CGST", "rate": half}, {"tax_type": "SGST", "rate": _round_money(fallback_same_state - half)}]
    return []

def _insufficient_stock_message(db: Session, sku_id: int, warehouse_id: int, requested: int, available: int, as_of: date) -> str:
    """Name the SKU, the warehouse, and both numbers in an out-of-stock refusal (INVT-07).

    Called only from the two raise sites below, never on the happy path: an order that
    succeeds pays nothing for this. A bare "Insufficient stock" cannot distinguish stock
    that is absent from stock that is present but expired, or from stock that is sitting
    in a different warehouse than the one the order was placed against — and an operator
    looking at a full warehouse reads it as a system fault.
    """
    sku = db.query(SKU).filter(SKU.id == sku_id).first()
    if sku is None:
        sku_label = f"SKU {sku_id}"
    elif sku.code:
        sku_label = f"{sku.name} ({sku.code})"
    else:
        sku_label = sku.name or f"SKU {sku_id}"
    warehouse = db.query(Warehouse).filter(Warehouse.id == warehouse_id).first()
    warehouse_label = warehouse.name if warehouse else f"warehouse {warehouse_id}"
    # Same predicate the allocator refuses on (D1) — re-deriving the date test here would
    # let the explanation drift from the decision it explains.
    expired_units = db.query(
        func.sum(SKUBatch.remaining_quantity - SKUBatch.reserved_quantity)
    ).filter(
        SKUBatch.sku_id == sku_id,
        SKUBatch.warehouse_id == warehouse_id,
        inventory_service.expired_batch_criterion(as_of),
    ).scalar() or 0

    message = (
        f"Insufficient stock for {sku_label} at {warehouse_label}: "
        f"requested {requested}, available {available}."
    )
    if expired_units <= 0:
        return message
    if available <= 0:
        return (
            f"Insufficient stock for {sku_label} at {warehouse_label}: requested {requested}, "
            f"available 0 — all {expired_units} unit(s) at this warehouse are expired and "
            "cannot be allocated."
        )
    return f"{message} {expired_units} expired unit(s) are excluded from the available figure."


def _whole_packs(sku: SKU | None, pieces: int) -> int:
    """`pieces` rounded down to whole packs: a short line supplies full ladis only."""
    size = getattr(sku, "units_per_pack", None) or 1
    return (max(pieces, 0) // size) * size


def _allocatable_batches(db: Session, sku_id: int, warehouse_id: int, as_of: date):
    """The SKU's batches the allocator may draw on, earliest expiry first, locked."""
    return (
        db.query(SKUBatch)
        .filter(
            and_(
                SKUBatch.sku_id == sku_id,
                SKUBatch.warehouse_id == warehouse_id,
                SKUBatch.remaining_quantity > SKUBatch.reserved_quantity,
                inventory_service.allocatable_batch_criterion(as_of),
            )
        )
        .order_by(SKUBatch.expiry_date.is_(None), SKUBatch.expiry_date.asc())
        .with_for_update()
        .all()
    )


def _supply_less(item: OrderItem, supplied: int):
    """Cut a line to what can be supplied. The discount was agreed for the whole line, so it shrinks
    in proportion: a third of the pieces carries a third of the discount."""
    if item.ordered_quantity is None:
        item.ordered_quantity = item.quantity
    if item.quantity:
        item.discount_amount = _round_money(Decimal(item.discount_amount or 0) * supplied / item.quantity)
    item.quantity = supplied


def _reserve_inventory_for_order(db: Session, order: Order, allow_partial: bool = False) -> list[dict]:
    """Reserve stock for every line, from the earliest-expiring allocatable batches.

    Without `allow_partial` a line that cannot be covered refuses the whole order, naming the SKU,
    warehouse and allocatable count. With it, each short line is cut to what is in stock in whole
    packs (the rest is not supplied) and its discount scales with it; an order with nothing in stock
    is still refused. Returns the lines that were cut, for the trail.

    Inventory and batch rows are locked (FOR UPDATE) before they are read, so two acceptances
    competing for the same stock run one after the other and the second sees what the first took.
    """
    warehouse_id = order.from_entity_id
    # Resolved once per call, not once per batch, so a call that straddles
    # midnight cannot allocate against two different definitions of "today"
    # within a single order (D1).
    as_of = inventory_service.current_business_date()
    skus = {sku.id: sku for sku in db.query(SKU).filter(SKU.id.in_([i.sku_id for i in order.items])).all()} if order.items else {}
    shortages = []
    for item in sorted(order.items, key=lambda i: i.id):
        allocated_qty = sum(batch.quantity for batch in item.order_item_batches)
        if allocated_qty >= item.quantity:
            continue
        inventory = db.query(Inventory).filter(
            Inventory.sku_id == item.sku_id,
            Inventory.warehouse_id == warehouse_id
        ).with_for_update().first()
        batches = _allocatable_batches(db, item.sku_id, warehouse_id, as_of) if inventory else []
        # The batch sum, not Inventory.total - reserved: that counts expired units (D5).
        allocatable = sum((b.remaining_quantity or 0) - (b.reserved_quantity or 0) for b in batches)
        needed = item.quantity - allocated_qty
        if allocatable < needed:
            if not allow_partial:
                raise InsufficientStockError(_insufficient_stock_message(
                    db, item.sku_id, warehouse_id, item.quantity, allocated_qty + allocatable, as_of,
                ))
            supplied = _whole_packs(skus.get(item.sku_id), allocated_qty + allocatable)
            shortages.append({"sku_id": item.sku_id, "ordered": item.quantity, "supplied": supplied})
            _supply_less(item, supplied)
            needed = supplied - allocated_qty
        for batch in batches:
            if needed <= 0:
                break
            allocate_qty = min(needed, (batch.remaining_quantity or 0) - (batch.reserved_quantity or 0))
            if allocate_qty <= 0:
                continue
            db.add(OrderItemBatch(order_item_id=item.id, batch_id=batch.id, quantity=allocate_qty))
            batch.reserved_quantity = (batch.reserved_quantity or 0) + allocate_qty
            inventory.reserved_quantity = (inventory.reserved_quantity or 0) + allocate_qty
            needed -= allocate_qty
    if allow_partial and order.items and not any(item.quantity for item in order.items):
        raise InsufficientStockError("Nothing on this order is in stock at this warehouse. Cancel it or receive stock first.")
    return shortages


def fulfilment_preview(db: Session, order: Order) -> dict:
    """What accepting the order would supply right now, line by line, without locking or changing
    anything. Acceptance recomputes under locks, so this is a forecast: stock taken in between is
    reflected when the order is actually accepted."""
    warehouse_id = order.from_entity_id
    sku_ids = [item.sku_id for item in order.items]
    skus = {sku.id: sku for sku in db.query(SKU).filter(SKU.id.in_(sku_ids)).all()} if sku_ids else {}
    available = inventory_service.available_quantities(db, warehouse_id, sku_ids)
    lines = []
    for item in sorted(order.items, key=lambda i: i.id):
        sku = skus.get(item.sku_id)
        allocated = sum(batch.quantity for batch in item.order_item_batches)
        can_supply = item.quantity if allocated + available.get(item.sku_id, 0) >= item.quantity else _whole_packs(sku, allocated + available.get(item.sku_id, 0))
        lines.append({
            "order_item_id": item.id,
            "sku_id": item.sku_id,
            "sku_name": sku.name if sku else None,
            "pack_type": sku.pack_type if sku else None,
            "units_per_pack": sku.units_per_pack if sku else None,
            "ordered": item.quantity,
            "can_supply": can_supply,
        })
    supplied_total = ZERO
    for item, line in zip(sorted(order.items, key=lambda i: i.id), lines):
        if item.quantity:
            line_total = calculate_order_item_totals(item)["line_total"]
            supplied_total += _round_money(line_total * line["can_supply"] / item.quantity)
    return {
        "order_id": order.id,
        "complete": all(line["can_supply"] >= line["ordered"] for line in lines),
        "nothing_in_stock": bool(lines) and not any(line["can_supply"] for line in lines),
        "lines": lines,
        "order_total": float(calculate_order_totals(order)["grand_total"]),
        "supplied_total": float(_round_money(supplied_total + _round_money(order.delivery_charge or 0))),
    }


def _dispatch_reserved_inventory(db: Session, order: Order):
    if not _is_outgoing_order(order):
        return
    _reserve_inventory_for_order(db, order)
    # Resolved once per call (same reasoning as _reserve_inventory_for_order):
    # a batch reserved earlier may have expired since reservation, and this is
    # the last check before physical stock leaves the building (D1).
    as_of = inventory_service.current_business_date()
    warehouse_id = order.from_entity_id
    for item in order.items:
        inventory = db.query(Inventory).filter(
            Inventory.sku_id == item.sku_id,
            Inventory.warehouse_id == warehouse_id
        ).with_for_update().first()
        if not inventory:
            raise InsufficientStockError("Insufficient stock")
        for reserved in item.order_item_batches:
            batch = db.query(SKUBatch).filter(SKUBatch.id == reserved.batch_id).with_for_update().first()
            if not batch or (batch.reserved_quantity or 0) < reserved.quantity or (batch.remaining_quantity or 0) < reserved.quantity:
                raise InsufficientStockError("Insufficient stock")
            if batch.expiry_date is not None and batch.expiry_date < as_of:
                # Distinct message (R1): the batch was fine when reserved but
                # has since expired. "Insufficient stock" would send the
                # operator hunting a phantom stock problem when the warehouse
                # may be full. No automatic re-allocation path (D5) — the
                # order must be cancelled and re-placed.
                raise InsufficientStockError(
                    "Expired stock cannot be dispatched. Cancel and re-place this order to "
                    "reserve fresh, non-expired stock."
                )
            batch.reserved_quantity -= reserved.quantity
            batch.remaining_quantity -= reserved.quantity
            inventory.reserved_quantity = max((inventory.reserved_quantity or 0) - reserved.quantity, 0)
            inventory.total_quantity -= reserved.quantity
            db.add(InventoryTransaction(
                sku_id=item.sku_id,
                warehouse_id=warehouse_id,
                batch_id=batch.id,
                transaction_type=TransactionType.OUT,
                quantity=reserved.quantity,
                order_id=order.id
            ))

def _release_reserved_inventory(db: Session, order: Order):
    if not _is_outgoing_order(order):
        return
    warehouse_id = order.from_entity_id
    for item in order.items:
        inventory = db.query(Inventory).filter(
            Inventory.sku_id == item.sku_id,
            Inventory.warehouse_id == warehouse_id
        ).with_for_update().first()
        for reserved in list(item.order_item_batches):
            batch = db.query(SKUBatch).filter(SKUBatch.id == reserved.batch_id).with_for_update().first()
            if batch:
                batch.reserved_quantity = max((batch.reserved_quantity or 0) - reserved.quantity, 0)
            if inventory:
                inventory.reserved_quantity = max((inventory.reserved_quantity or 0) - reserved.quantity, 0)
            db.delete(reserved)

def _restore_dispatched_inventory(db: Session, order: Order):
    if not _is_outgoing_order(order):
        return
    warehouse_id = order.from_entity_id
    for item in order.items:
        for batch_link in item.order_item_batches:
            # Locked, explicit query — same shape _release_reserved_inventory already uses
            # (:241) — instead of the lazy `batch_link.batch` relationship. Two things fixed
            # by this one change:
            # - The lock. Every other read-modify-write on sku_batches in this module takes
            #   with_for_update() first (reserve, dispatch, release). Reading through the
            #   relationship and writing back an absolute value derived from that read meant
            #   a concurrent writer committing between the two was silently overwritten —
            #   this was the only unserialised one of the four.
            # - The guard. batch_id is NOT NULL with a foreign key and no ON DELETE, so the
            #   row cannot actually vanish — but the sibling function guards its read and
            #   this one did not, which made the two impossible to tell apart by inspection.
            #   Now both read the same way.
            # populate_existing() is required, not decorative: if this session already holds
            # this SKUBatch in its identity map (e.g. something upstream walked
            # batch_link.batch before reaching cancel), a bare with_for_update() still takes
            # the row lock at the SQL level but SQLAlchemy will *not* overwrite the
            # already-loaded Python attributes with the freshly locked row's values — it
            # silently keeps serving the stale in-memory copy. That is precisely the
            # instance-vs-current-row gap this task closes, and it is the same pattern
            # update_order_status already uses at :398 (populate_existing().with_for_update()).
            batch = (
                db.query(SKUBatch)
                .filter(SKUBatch.id == batch_link.batch_id)
                .populate_existing()
                .with_for_update()
                .first()
            )
            if batch:
                batch.remaining_quantity += batch_link.quantity
            inventory = db.query(Inventory).filter(
                Inventory.sku_id == item.sku_id,
                Inventory.warehouse_id == warehouse_id
            ).with_for_update().first()
            if inventory:
                inventory.total_quantity += batch_link.quantity
            transaction = InventoryTransaction(
                sku_id=item.sku_id,
                warehouse_id=warehouse_id,
                batch_id=batch_link.batch_id,
                transaction_type=TransactionType.RETURN,
                quantity=batch_link.quantity,
                order_id=order.id
            )
            db.add(transaction)

def _record_payment(db: Session, order: Order, payment_mode: str | None, payment_amount: float | None):
    mode = (payment_mode or "").strip().upper()
    if mode == "CREDIT" or not mode:
        if not order.payments:
            order.payment_status = PaymentStatus.CREDIT
        return
    if mode not in {"CASH", "UPI", "CHEQUE"}:
        raise ValueError("Invalid payment mode")
    totals = calculate_order_totals(order)
    outstanding_before = calculate_order_outstanding(order)
    amount = outstanding_before if payment_amount is None else _round_money(payment_amount)
    if amount <= 0:
        raise ValueError("Payment amount must be greater than zero")
    if amount > outstanding_before:
        raise ValueError("Payment amount exceeds order total")
    payment_mode_enum = None
    if mode in {m.value for m in PaymentMode}:
        payment_mode_enum = PaymentMode(mode)
    db_payment = Account(
        order_id=order.id,
        amount=amount,
        transaction_reference=f"{mode}-{order.id}-{len(order.payments) + 1}-{int(datetime.utcnow().timestamp())}",
        payment_mode=payment_mode_enum,
    )
    db.add(db_payment)
    order.payments.append(db_payment)
    outstanding_after = calculate_order_outstanding(order)
    if outstanding_after <= 0:
        order.payment_status = PaymentStatus.PAID
    elif outstanding_after < totals["grand_total"]:
        order.payment_status = PaymentStatus.PARTIAL
    else:
        order.payment_status = PaymentStatus.CREDIT

def record_salesman_cash(db: Session, order_id: int, collection, current_user):
    with transactional_session(db):
        order = db.query(Order).filter(Order.id == order_id).with_for_update().first()
        if not order:
            raise OrderNotFoundError("Order not found")
        if not _salesman_created_order(order, current_user):
            raise OrderScopeError("You can collect cash only for orders you created")
        reference = f"SALESMAN-CASH-{collection.collection_id}"
        existing = db.query(Account).filter(Account.transaction_reference == reference).first()
        if existing:
            if (
                existing.order_id != order_id
                or existing.collected_by_id != current_user.employee_id
                or existing.amount != collection.amount
            ):
                raise ValueError("This collection reference has already been used")
            return existing
        if order.status == OrderStatus.CANCELLED:
            raise ValueError("Cannot collect cash for a cancelled order")
        _record_payment(db, order, collection.payment_mode, collection.amount)
        payment = order.payments[-1]
        payment.transaction_reference = reference
        payment.collected_by_id = current_user.employee_id
        payment.collection_date = datetime.now(timezone.utc)
        db.add(OrderTrail(
            order_id=order.id,
            order_status=order.status,
            description=(
                f"Cash collected: INR {collection.amount:.2f}"
                if collection.payment_mode == "CASH"
                else f"{collection.payment_mode.title()} payment received: INR {collection.amount:.2f}"
            ),
            changed_by_id=current_user.id,
        ))
    return payment


def shop_credit_available(db: Session, retailer_id: int) -> Decimal:
    """The shop's unspent credit: the sum of its ledger rows."""
    total = db.query(func.coalesce(func.sum(ShopCreditEntry.amount), 0)).filter(ShopCreditEntry.retailer_id == retailer_id).scalar()
    return _round_money(total or 0)


def _credit_entry(order: Order, amount: Decimal, note: str):
    entry = ShopCreditEntry(retailer_id=order.to_entity_id, order_id=order.id, amount=_round_money(amount), note=note)
    order.shop_credit_entries.append(entry)


def _refresh_payment_status(order: Order):
    if order_balance(order) <= 0:
        order.payment_status = PaymentStatus.PAID
    elif order.payments or any(entry.amount < 0 for entry in order.shop_credit_entries):
        order.payment_status = PaymentStatus.PARTIAL
    else:
        order.payment_status = PaymentStatus.CREDIT


def _settle_shop_credit(db: Session, order: Order):
    """At acceptance, once the bill is final: cash beyond the bill (a short supply after cash was
    collected) goes to the shop's credit, and credit the shop already has pays toward this bill.

    The shop row is locked first, so two of its orders accepted at once cannot spend the same
    credit twice."""
    if order.to_entity_type != "RETAILER":
        return
    db.query(Retailer).filter(Retailer.id == order.to_entity_id).with_for_update().first()
    balance = order_balance(order)
    if balance < 0:
        _credit_entry(order, -balance, "Paid beyond the bill after a short supply; kept as shop credit")
    elif balance > 0:
        use = min(shop_credit_available(db, order.to_entity_id), balance)
        if use > 0:
            _credit_entry(order, -use, "Shop credit used on this bill")
    _refresh_payment_status(order)


def _return_spent_credit(db: Session, order: Order):
    """A cancelled bill gives back the shop credit spent on it."""
    spent = -sum((entry.amount for entry in order.shop_credit_entries if entry.amount < 0), ZERO)
    if spent > 0:
        db.query(Retailer).filter(Retailer.id == order.to_entity_id).with_for_update().first()
        _credit_entry(order, spent, "Shop credit returned when the bill was cancelled")


def _short_supply_description(db: Session, shortages: list[dict]) -> str:
    names = dict(db.query(SKU.id, SKU.name).filter(SKU.id.in_([s["sku_id"] for s in shortages])).all())
    parts = [f"{names.get(s['sku_id'], s['sku_id'])} {s['supplied']} of {s['ordered']} pcs" for s in shortages]
    return "Order accepted, part supplied: " + "; ".join(parts)


def _build_trail_description(
    order: Order,
    next_status: OrderStatus,
    previous_status: OrderStatus | None = None,
    driver_name: str | None = None,
) -> str:
    if next_status == OrderStatus.READY_TO_SHIP:
        return "Order accepted"
    if next_status == OrderStatus.OUT_FOR_DELIVERY:
        return f"Sent out with {driver_name}" if driver_name else "Out for delivery"
    if next_status == OrderStatus.DELIVERED:
        return "Delivered"
    if next_status == OrderStatus.RETURNED:
        return "Returned"
    if next_status == OrderStatus.CANCELLED:
        return "Cancelled"
    return f"Status changed to {next_status.value}"


_SHIP_TO_FIELDS = (
    "delivery_address_id",
    "ship_to_label",
    "ship_to_line1",
    "ship_to_line2",
    "ship_to_landmark",
    "ship_to_city",
    "ship_to_state",
    "ship_to_pincode",
    "ship_to_latitude",
    "ship_to_longitude",
)


def create_outgoing_order(
    db: Session,
    order: OrderCreate,
    current_user,
    *,
    ship_to: dict | None = None,
    delivery_charge=None,
):
    """`ship_to` is the storefront's delivery-address snapshot (D-29): a dict keyed by the Order
    ship-to column names (delivery_address_id, ship_to_label, ...). `delivery_charge` is the
    server-computed storefront delivery charge (STORE-11); it is taxed at the highest per-item GST
    rate among this order's lines (D-33). Callers that pass nothing (every ops/salesman path) get an
    order with no snapshot and no charge, as before."""
    role_value = get_role_value(current_user)
    salesman_id = None
    channel = "ONLINE" if role_value == "RETAILER" else "OFFLINE"
    if role_value == "SALESMAN":
        if not current_user.employee_id:
            raise RetailerAccessError("Salesman missing employee record")
        retailer = db.query(Retailer).filter(Retailer.id == order.retailer_id).first()
        if not retailer or retailer.assigned_salesman_id != current_user.employee_id:
            raise RetailerAccessError("Retailer not assigned to salesman")
        salesman_id = current_user.employee_id
    elif role_value == "RETAILER":
        # A storefront retailer orders only for their own shop (T-08-28). Attribution follows the
        # shop's assigned salesman (D-25), NULL for a self-signup, so PORT-05 coverage counts it.
        own_retailer_id = _retailer_scope_id(current_user)
        if not own_retailer_id or order.retailer_id != own_retailer_id:
            raise RetailerAccessError("Order must be for your own shop")
        own_retailer = db.query(Retailer).filter(Retailer.id == own_retailer_id).first()
        salesman_id = own_retailer.assigned_salesman_id if own_retailer else None
    elif order.salesman_id:
        salesman_id = order.salesman_id

    # INVT-07: no silent default. Falling back to warehouse 1 booked the order against a
    # warehouse nobody chose, so stock received into any other warehouse read back as an
    # out-of-stock condition — the failure this error path exists to describe, reported
    # against the wrong warehouse.
    if not order.warehouse_id:
        raise ValueError("Select a warehouse for this order.")
    warehouse_id = order.warehouse_id
    warehouse = db.query(Warehouse).filter(Warehouse.id == warehouse_id).first()
    if not warehouse:
        raise ValueError("Warehouse not found.")
    retailer = db.query(Retailer).filter(Retailer.id == order.retailer_id).first()
    inter_state = _is_inter_state(warehouse, retailer)
    payment_mode = (order.payment_mode or "").strip().upper()
    payment_amount = order.payment_amount
    # Booking on credit is the salesman's default; an unfilled receipt is never a payment.
    if role_value == "SALESMAN" and (payment_amount is None or payment_amount == 0):
        payment_mode = "CREDIT"

    with transactional_session(db):
        db_order = Order(
            from_entity_type="WAREHOUSE",
            from_entity_id=warehouse_id,
            to_entity_type="RETAILER",
            to_entity_id=order.retailer_id,
            salesman_id=salesman_id,
            channel=channel,
            status=OrderStatus.PENDING,
            payment_status=PaymentStatus.CREDIT,
        )
        for field in _SHIP_TO_FIELDS:
            if ship_to and field in ship_to:
                setattr(db_order, field, ship_to[field])
        db.add(db_order)
        db.flush()

        highest_item_rate = Decimal("0")
        for item in order.items:
            sku = db.query(SKU).filter(SKU.id == item.sku_id).first()
            db_item = OrderItem(
                order_id=db_order.id,
                sku_id=item.sku_id,
                quantity=item.quantity,
                ordered_quantity=item.quantity,
                unit_price=_round_money(item.unit_price),
                discount_amount=_round_money(item.discount_amount)
            )
            db.add(db_item)
            db.flush()

            item_rate = Decimal("0")
            for tax in _tax_rows_for_item(sku, item, inter_state):
                db_tax = OrderItemTax(
                    order_item_id=db_item.id,
                    tax_type=tax["tax_type"],
                    rate=tax["rate"]
                )
                db.add(db_tax)
                item_rate += tax["rate"]
            highest_item_rate = max(highest_item_rate, item_rate)

        if delivery_charge is not None and _round_money(delivery_charge) > 0:
            db_order.delivery_charge = _round_money(delivery_charge)
            db_order.delivery_charge_gst_rate = _round_money(highest_item_rate)

        db.add(OrderTrail(
            order_id=db_order.id,
            order_status=OrderStatus.PENDING,
            description="Order created",
            changed_by_id=getattr(current_user, "id", None),
        ))

        # Stock is NOT reserved here any more: an order can be booked whatever the stock, and
        # the admin resolves shortages when they mark it Ready to Ship, which is where the
        # reservation now happens (see update_order_status).
        _record_payment(db, db_order, payment_mode, payment_amount)
    return db_order

def _record_delivery_position(db: Session, order, status: StatusUpdate, current_user):
    """Stamp where the driver was when they closed this order out.

    Silent no-op when the phone gave us nothing, or gave us a fix too fuzzy to tell one shop
    from its neighbour. The status transition is the business fact and must never fail because
    of a weak GPS signal — the outlet-finder can afford to push back and ask the driver to step
    outside, because there the location *is* the point. Here it is evidence alongside the real
    event, so a missing fix costs us a row we never had rather than a delivery we cannot close.

    Shares `record_delivery_location` with the outlet-finder so both flows apply one drift rule.
    `outer_limit_overridden` is False because nothing here asked the driver to confirm a distant
    reading: past the outer limit the retailer's pin is left exactly as it was.
    """
    if status.latitude is None or status.longitude is None:
        return
    if status.accuracy_m is not None and status.accuracy_m > DELIVERY_GPS_ACCURACY_MAX_M:
        return
    retailer = db.query(Retailer).filter(Retailer.id == order.to_entity_id).first()
    if not retailer:
        return
    record_delivery_location(
        db,
        retailer,
        user_id=current_user.id,
        latitude=status.latitude,
        longitude=status.longitude,
        accuracy_m=status.accuracy_m,
        # A storefront order may go to a saved address that is not the registered shop (D-29), so
        # the driver standing there says nothing about where the shop is: keep the evidence row,
        # never drag the registered pin (T-08-30).
        move_pin=order.ship_to_latitude is None,
    )


def update_order_status(db: Session, order_id: int, status: StatusUpdate, current_user):
    # ORD-03: lock this row before reading order.status. Two concurrent callers must not
    # both pass the legality check below against the same stale status — the loser has to
    # block here, then see the winner's committed status once unblocked.
    order = db.query(Order).filter(Order.id == order_id).populate_existing().with_for_update().first()
    if not order:
        raise OrderNotFoundError("Order not found")
    _assert_order_in_scope(current_user, order, db)
    next_status = status.status
    if isinstance(next_status, str):
        try:
            next_status = OrderStatus(next_status)
        except ValueError:
            raise ValueError("Invalid status transition")

    if next_status not in allowed_next_statuses(order.status):
        raise ValueError("Invalid status transition")

    _check_role_for_transition(current_user, next_status, order)

    # The rider is chosen only when the order is sent out; on every other transition the field is
    # ignored, so a stale value from a form cannot quietly swap riders.
    if next_status == OrderStatus.OUT_FOR_DELIVERY:
        if not status.delivery_driver_id:
            raise ValueError("Select a rider before sending the order out")
        driver = db.query(Employee).filter(Employee.id == status.delivery_driver_id).first()
        if not driver or get_role_value(driver) != "DRIVER":
            raise ValueError("Invalid delivery driver")
        order.delivery_driver_id = status.delivery_driver_id

    if status.delivery_date:
        try:
            order.delivery_date = datetime.fromisoformat(status.delivery_date)
        except ValueError:
            try:
                order.delivery_date = datetime.combine(date.fromisoformat(status.delivery_date), dtime.min)
            except ValueError:
                pass
    if status.panel_status is not None:
        order.panel_status = status.panel_status
    if status.issue_category is not None:
        from app.models.enums import IssueCategory
        try:
            order.issue_category = IssueCategory(status.issue_category)
        except ValueError:
            pass
    if status.description is not None:
        order.description = status.description

    previous_status = order.status
    shortages = []
    # Named in the trail: the rider the order went out with.
    trail_driver = None
    if order.delivery_driver_id and next_status == OrderStatus.OUT_FOR_DELIVERY:
        trail_driver = db.query(Employee).filter(Employee.id == order.delivery_driver_id).first()

    if next_status == OrderStatus.READY_TO_SHIP:
        order.status = OrderStatus.READY_TO_SHIP
        if _is_outgoing_order(order):
            # Stock is blocked at this accept step, not at order creation. A shortage refuses the
            # transition with the SKU, warehouse and allocatable count, so the admin can fix it
            # (receive stock, edit or cancel the order) before it ships.
            # With allow_partial, short lines are cut to what is in stock before the invoice is
            # issued, so the invoice bills only what is supplied.
            shortages = _reserve_inventory_for_order(db, order, allow_partial=status.allow_partial)
            # Issue only after the reservation succeeds: an order refused for insufficient
            # stock has not been accepted and must not consume an invoice number.
            issue_invoice_for_order(db, order)
            _settle_shop_credit(db, order)
    elif next_status == OrderStatus.OUT_FOR_DELIVERY:
        order.status = OrderStatus.OUT_FOR_DELIVERY
        _dispatch_reserved_inventory(db, order)
        # Compatibility for orders accepted before invoices moved to acceptance. Issuance is
        # idempotent, so newly accepted orders retain their existing invoice and number.
        issue_invoice_for_order(db, order)
    elif next_status == OrderStatus.DELIVERED:
        order.status = OrderStatus.DELIVERED
        _record_delivery_position(db, order, status, current_user)
        if status.payment_status:
            try:
                requested_payment_status = PaymentStatus(status.payment_status)
            except ValueError:
                raise ValueError("Invalid payment status")
            if requested_payment_status == PaymentStatus.CREDIT:
                order.payment_status = PaymentStatus.CREDIT if not order.payments else order.payment_status
            elif requested_payment_status in {PaymentStatus.PAID, PaymentStatus.PARTIAL}:
                # Already settled before delivery (e.g. salesman cash collection): "Paid" with no
                # amount means nothing left to collect, not a zero-rupee payment to refuse.
                if calculate_order_outstanding(order) <= 0:
                    if status.payment_amount:
                        raise ValueError("Order is already fully paid")
                    order.payment_status = PaymentStatus.PAID
                else:
                    _record_payment(db, order, status.payment_mode or "CASH", status.payment_amount)
        elif status.payment_amount is not None:
            _record_payment(db, order, status.payment_mode or "CASH", status.payment_amount)
    elif next_status == OrderStatus.CANCELLED:
        order.status = next_status
        if previous_status in {OrderStatus.PENDING, OrderStatus.READY_TO_SHIP}:
            _release_reserved_inventory(db, order)
        else:
            _restore_dispatched_inventory(db, order)
        _return_spent_credit(db, order)

    if next_status == OrderStatus.READY_TO_SHIP and shortages and not status.description:
        status.description = _short_supply_description(db, shortages)
    trail_description = status.description or _build_trail_description(
        order,
        next_status,
        previous_status=previous_status,
        driver_name=trail_driver.name if trail_driver else None,
    )
    db.add(OrderTrail(
        order_id=order.id,
        order_status=next_status,
        description=trail_description,
        changed_by_id=getattr(current_user, "id", None),
    ))

    db.commit()
    return order

def _order_detail_query(db: Session):
    """Eager-load the relationship graph one order's serialization walks, in a fixed
    number of statements regardless of how many items/payments/credit notes/trails the
    order has (ORD-04). Uses selectin-style batched loading — these are all
    one-to-many collections, and a join-based eager load would fan the result set out
    into a cartesian product across four collections."""
    return db.query(Order).options(
        selectinload(Order.items).selectinload(OrderItem.taxes),
        selectinload(Order.payments),
        selectinload(Order.credit_notes).selectinload(CreditNote.items),
        selectinload(Order.trails),
    )

def _serialize_order(db: Session, order: Order) -> dict:
    warehouse = db.query(Warehouse).filter(Warehouse.id == order.from_entity_id).first()
    retailer = db.query(Retailer).filter(Retailer.id == order.to_entity_id).first()
    beat = db.query(Beat).filter(Beat.id == order.beat_id).first() if order.beat_id else None
    employee_ids = {eid for eid in (order.salesman_id, order.delivery_driver_id) if eid}
    employee_map = {}
    if employee_ids:
        employee_map = {e.id: e for e in db.query(Employee).filter(Employee.id.in_(employee_ids)).all()}
    salesman = employee_map.get(order.salesman_id) if order.salesman_id else None
    driver = employee_map.get(order.delivery_driver_id) if order.delivery_driver_id else None
    sku_ids = [item.sku_id for item in order.items]
    sku_map = {sku.id: sku for sku in db.query(SKU).filter(SKU.id.in_(sku_ids)).all()} if sku_ids else {}
    totals = calculate_order_totals(order)
    items = []
    for item in order.items:
        sku = sku_map.get(item.sku_id)
        item_totals = calculate_order_item_totals(item)
        items.append({
            "id": item.id,
            "sku_id": item.sku_id,
            "sku_name": sku.name if sku else None,
            "sku_code": sku.code if sku else None,
            "hsn_code": sku.hsn_code if sku else None,
            "pack_type": sku.pack_type if sku else None,
            "units_per_pack": sku.units_per_pack if sku else None,
            **pack_line(item, sku.units_per_pack if sku else None),
            "quantity": _round_money(item.quantity),
            "ordered_quantity": item.ordered_quantity if item.ordered_quantity is not None else item.quantity,
            "unit_price": _round_money(item.unit_price),
            "discount_amount": _round_money(item.discount_amount),
            "taxable_value": item_totals["taxable_value"],
            "gst_amount": item_totals["gst_amount"],
            "line_total": item_totals["line_total"],
            "taxes": [
                {
                    "id": tax.id,
                    "tax_type": tax.tax_type,
                    "rate": _round_money(tax.rate),
                }
                for tax in item.taxes
            ],
        })
    payments = [
        {
            "id": payment.id,
            "amount": _round_money(payment.amount),
            "transaction_reference": payment.transaction_reference,
            "payment_mode": payment.payment_mode.value if hasattr(payment.payment_mode, "value") else payment.payment_mode,
            "created_at": payment.created_at,
        }
        for payment in order.payments
    ]
    credit_notes = [
        {
            "id": note.id,
            "credit_note_number": note.credit_note_number,
            "applies_to_outstanding": note.applies_to_outstanding,
            "created_at": note.created_at,
            "invoice_id": note.invoice_id,
            "original_invoice_number": note.original_invoice_number,
            "original_invoice_date": note.original_invoice_date,
            "items": [
                {
                    "id": item.id,
                    "sku_id": item.sku_id,
                    "quantity": _round_money(item.quantity),
                    "unit_price": _round_money(item.unit_price),
                }
                for item in note.items
            ],
        }
        for note in order.credit_notes
    ]
    trail_user_ids = {t.changed_by_id for t in order.trails if t.changed_by_id}
    trail_user_map = {}
    if trail_user_ids:
        # outerjoin, not join: a user with no employee_id, or one pointing at a deleted
        # row, must still resolve to their email — an inner join would silently drop
        # those authors and their trail entries would render changed_by_name: null.
        rows = (
            db.query(User.id, User.email, Employee.name)
            .outerjoin(Employee, Employee.id == User.employee_id)
            .filter(User.id.in_(trail_user_ids))
            .all()
        )
        for user_id, email, employee_name in rows:
            trail_user_map[user_id] = employee_name or email
    trails = [
        {
            "id": t.id,
            "order_status": t.order_status.value if hasattr(t.order_status, "value") else t.order_status,
            "description": t.description,
            "changed_by_name": trail_user_map.get(t.changed_by_id),
            "created_at": t.created_at,
        }
        for t in order.trails
    ]
    return {
        "id": order.id,
        "from_entity_type": order.from_entity_type,
        "from_entity_id": order.from_entity_id,
        "to_entity_type": order.to_entity_type,
        "to_entity_id": order.to_entity_id,
        "status": order.status.value if hasattr(order.status, "value") else order.status,
        "invoice_number": order.invoice_number,
        "channel": order.channel,
        "beat_id": order.beat_id,
        "beat_name": beat.name if beat else None,
        "salesman_id": order.salesman_id,
        "delivery_driver_id": order.delivery_driver_id,
        "delivery_date": order.delivery_date,
        "panel_status": order.panel_status,
        "issue_category": order.issue_category.value if hasattr(order.issue_category, "value") and order.issue_category else order.issue_category,
        "description": order.description,
        "payment_status": order.payment_status.value if hasattr(order.payment_status, "value") else order.payment_status,
        "items": items,
        "warehouse_name": warehouse.name if warehouse else None,
        "warehouse_state": warehouse.state if warehouse else None,
        "retailer_name": retailer.name if retailer else None,
        "retailer_address_line1": retailer.address_line1 if retailer else None,
        "retailer_city": retailer.city if retailer else None,
        "retailer_state": retailer.state if retailer else None,
        "retailer_pincode": retailer.pincode if retailer else None,
        "retailer_gst_number": retailer.gst_number if retailer else None,
        "salesman_name": salesman.name if salesman else None,
        "salesman_phone": salesman.phone_number if salesman else None,
        "delivery_driver_name": driver.name if driver else None,
        "total_amount": totals["grand_total"],
        "pending_amount": calculate_order_outstanding(order),
        # Positive: cash left over after a short supply, moved to the shop's credit. Negative: the
        # shop's credit spent on this bill.
        "shop_credit_amount": _round_money(sum((entry.amount for entry in order.shop_credit_entries), ZERO)),
        "amount_paid": _round_money(sum((_round_money(p.amount) for p in order.payments), _round_money(0))),
        "taxable_value": totals["taxable_value"],
        "gst_amount": totals["gst_amount"],
        "subtotal": totals["subtotal"],
        "grand_total": totals["grand_total"],
        "mrp_total": totals["mrp_total"],
        "discount_total": totals["discount_total"],
        "delivery_charge": _round_money(order.delivery_charge),
        "payments": payments,
        "credit_notes": credit_notes,
        "trails": trails,
        "created_at": order.created_at,
        **{field: getattr(order, field) for field in _SHIP_TO_FIELDS},
    }

def get_fulfilment_preview(db: Session, order_id: int, current_user):
    order = db.query(Order).filter(Order.id == order_id).first()
    if not order:
        raise OrderNotFoundError("Order not found")
    _assert_order_in_scope(current_user, order, db)
    return fulfilment_preview(db, order)


def get_order_detail(db: Session, order_id: int, current_user):
    order = _order_detail_query(db).filter(Order.id == order_id).first()
    if not order:
        raise OrderNotFoundError("Order not found")
    _assert_order_in_scope(current_user, order, db)
    result = _serialize_order(db, order)
    result["can_collect_cash"] = bool(
        _salesman_created_order(order, current_user)
        and order.status != OrderStatus.CANCELLED
        and result["pending_amount"] > 0
    )
    return result

def get_order_invoice_view(db: Session, order_id: int, current_user):
    order = _order_detail_query(db).filter(Order.id == order_id).first()
    if not order:
        raise OrderNotFoundError("Order not found")
    _assert_order_in_scope(current_user, order, db)
    totals = calculate_order_totals(order)
    return {"order": _serialize_order(db, order), **totals}


def get_order_for_invoice_pdf(db: Session, order_id: int, current_user):
    order = db.query(Order).filter(Order.id == order_id).first()
    if not order:
        raise OrderNotFoundError("Order not found")
    _assert_order_in_scope(current_user, order, db)
    return order


def issue_missing_order_invoice(db: Session, order_id: int, current_user):
    """Repair an older accepted order when staff request its missing invoice."""
    with transactional_session(db):
        order = db.query(Order).filter(Order.id == order_id).populate_existing().with_for_update().first()
        if not order:
            raise OrderNotFoundError("Order not found")
        _assert_order_in_scope(current_user, order, db)
        if order.invoice is None and (
            not _is_outgoing_order(order)
            or order.status not in {OrderStatus.READY_TO_SHIP, OrderStatus.OUT_FOR_DELIVERY, OrderStatus.DELIVERED}
        ):
            raise ValueError("An invoice can only be issued after the order is accepted")
        invoice = issue_invoice_for_order(db, order)
    return invoice
