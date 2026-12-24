from typing import Literal
from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session
from app.db.session import get_db
from app.services.order import create_outgoing_order, order_form_lookups, update_order_status, get_order_detail, get_order_invoice_view, get_order_for_invoice_pdf, InsufficientStockError, RetailerAccessError, StatusTransitionForbiddenError, OrderNotFoundError, OrderScopeError
from app.services.invoice_pdf import regenerate_invoice_pdf
from app.services.order import get_fulfilment_preview, issue_missing_order_invoice
from app.services.admin import get_orders_page
from app.schemas.order import OrderCreate, OrderResponse, StatusUpdate, InvoiceView, OrderListPage
from app.core.deps import require_roles
from app.services import inventory as inventory_service
from app.models import User
from app.schemas.order import CashCollectionCreate
from app.schemas.accounting import PaymentResponse
from app.services.order import record_salesman_cash

router = APIRouter()

@router.get("", response_model=OrderListPage)
def list_orders(
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles("ADMIN", "ACCOUNTANT", "WAREHOUSE_MANAGER", "SALESMAN", "DRIVER", "RETAILER")),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    status: str | None = Query(None),
    from_date: str | None = Query(None),
    to_date: str | None = Query(None),
    channel: Literal["ONLINE", "OFFLINE"] | None = Query(None),
    search: str | None = Query(None, max_length=100),
    retailer_id: int | None = Query(None, ge=1),
):
    try:
        items, total = get_orders_page(
            db,
            current_user,
            limit=limit,
            offset=offset,
            status=status,
            from_date=from_date,
            to_date=to_date,
            channel=channel,
            search=search,
            retailer_id=retailer_id,
        )
    except OrderScopeError as e:
        raise HTTPException(status_code=403, detail=str(e))
    return {"items": items, "total": total}


@router.post("", response_model=OrderResponse)
def create_order(
    order: OrderCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles("ADMIN", "SALESMAN", "ACCOUNTANT")),
):
    try:
        return create_outgoing_order(db, order, current_user)
    except InsufficientStockError as e:
        raise HTTPException(status_code=409, detail=str(e))
    except RetailerAccessError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

# Declared before /{order_id}: FastAPI matches routes in declaration order, so a
# literal path that could also parse as an order id has to come first.
@router.get("/lookups")
def order_form_lookups_endpoint(
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles("ADMIN", "ACCOUNTANT", "SALESMAN")),
):
    try:
        return order_form_lookups(db, current_user)
    except OrderScopeError as e:
        raise HTTPException(status_code=403, detail=str(e))


@router.get("/availability")
def order_stock_availability(
    warehouse_id: int = Query(..., ge=1),
    sku_ids: str | None = Query(None),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles("ADMIN", "ACCOUNTANT", "SALESMAN", "WAREHOUSE_MANAGER")),
):
    """What the order form shows beside each product while booking: available to promise, i.e.
    stock less what other pending orders already ask for (inventory.promisable_quantities).
    `sku_ids` left out returns every SKU with stock or demand here; a SKU absent reads as 0.

    Read-only and never cached by the client. Advisory: nothing is held at booking, and
    acceptance allocates under row locks and remains the authority.
    """
    try:
        ids = None if sku_ids is None else [int(value) for value in sku_ids.split(",") if value.strip()]
    except ValueError:
        raise HTTPException(status_code=400, detail="sku_ids must be a comma-separated list of ids")
    available = inventory_service.promisable_quantities(db, warehouse_id, ids)
    return {"warehouse_id": warehouse_id, "available": {str(sku_id): available.get(sku_id, 0) for sku_id in (ids if ids is not None else available)}}


@router.get("/{order_id}/fulfilment")
def order_fulfilment_preview(
    order_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles("ADMIN", "WAREHOUSE_MANAGER")),
):
    """Before accepting: what each line can be supplied with right now, in whole packs."""
    try:
        return get_fulfilment_preview(db, order_id, current_user)
    except OrderNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except OrderScopeError as e:
        raise HTTPException(status_code=403, detail=str(e))


@router.get("/{order_id}", response_model=OrderResponse)
def get_order(
    order_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles("ADMIN", "SALESMAN", "ACCOUNTANT", "WAREHOUSE_MANAGER", "DRIVER", "RETAILER")),
):
    try:
        return get_order_detail(db, order_id, current_user)
    except OrderNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except OrderScopeError as e:
        raise HTTPException(status_code=403, detail=str(e))

@router.post("/{order_id}/cash-collections", response_model=PaymentResponse)
def record_cash_collection(
    order_id: int,
    collection: CashCollectionCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles("SALESMAN")),
):
    try:
        return record_salesman_cash(db, order_id, collection, current_user)
    except OrderNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except OrderScopeError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.patch("/{order_id}/status")
def update_status(
    order_id: int,
    status: StatusUpdate,
    db: Session = Depends(get_db),
    current_user = Depends(require_roles("ADMIN", "WAREHOUSE_MANAGER", "DRIVER", "RETAILER")),
):
    try:
        return update_order_status(db, order_id, status, current_user)
    except OrderNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except OrderScopeError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except StatusTransitionForbiddenError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except InsufficientStockError as e:
        raise HTTPException(status_code=409, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

@router.get("/{order_id}/invoice-view", response_model=InvoiceView)
def get_invoice_view(order_id: int, db: Session = Depends(get_db), current_user = Depends(require_roles("ADMIN", "ACCOUNTANT", "WAREHOUSE_MANAGER", "SALESMAN"))):
    try:
        return get_order_invoice_view(db, order_id, current_user)
    except OrderNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except OrderScopeError as e:
        raise HTTPException(status_code=403, detail=str(e))

@router.post("/{order_id}/invoice")
def issue_missing_invoice(order_id: int, db: Session = Depends(get_db), current_user = Depends(require_roles("ADMIN", "ACCOUNTANT", "WAREHOUSE_MANAGER", "SALESMAN"))):
    try:
        invoice = issue_missing_order_invoice(db, order_id, current_user)
    except OrderNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except OrderScopeError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"invoice_number": invoice.invoice_number}


@router.get("/{order_id}/invoice.pdf")
def get_invoice_pdf(order_id: int, db: Session = Depends(get_db), current_user = Depends(require_roles("ADMIN", "ACCOUNTANT", "WAREHOUSE_MANAGER", "SALESMAN"))):
    try:
        order = get_order_for_invoice_pdf(db, order_id, current_user)
    except OrderNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except OrderScopeError as e:
        raise HTTPException(status_code=403, detail=str(e))
    if order.invoice is None:
        # A legitimate, expected state for an order that has not been accepted —
        # returning a PDF with a blank invoice number would be worse than an error.
        raise HTTPException(status_code=404, detail="No invoice has been issued for this order")
    output, filename = regenerate_invoice_pdf(db, order.invoice)
    headers = {"Content-Disposition": f'attachment; filename="{filename}"'}
    return StreamingResponse(output, media_type="application/pdf", headers=headers)
