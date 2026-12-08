from typing import Literal
from datetime import datetime
from fastapi import APIRouter, Depends, Query, HTTPException
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session
from app.db.session import get_db
from app.models import SKU, Brand, Warehouse
from app.services.stock_ledger import TYPE_LABELS, export_stock_ledger_xlsx, get_stock_ledger
from app.services.admin import (
    create_brand,
    create_warehouse,
    create_retailer,
    create_sku,
    create_category,
    list_categories,
    update_category,
    update_brand,
    update_retailer,
    update_sku,
    RecordNotFoundError,
    add_inventory_receipt,
    get_inventory,
    get_orders_page,
    export_orders_excel,
    list_retailers,
    set_retailer_beat,
    list_brands,
    list_salesmen,
    list_warehouse_managers,
    list_drivers,
    list_skus,
    list_warehouses,
    get_admin_summary,
    get_order_status_summary,
    get_orders_value,
    list_users,
    set_user_active,
    set_user_role,
    set_user_password,
    list_groups,
    create_group,
    create_user,
    soft_delete_user,
    set_user_group,
    get_company_profile,
    update_company_profile,
    set_payment_qr_image,
)
from app.services.invoice import missing_company_invoice_fields
from app.services.invoice_export import export_invoices_xlsx, export_invoices_csv
from app.schemas.admin import (
    BrandCreate,
    BrandUpdate,
    BrandResponse,
    WarehouseCreate,
    WarehouseResponse,
    EmployeeResponse,
    RetailerCreate,
    RetailerUpdate,
    RetailerResponse,
    RetailerBeatUpdate,
    BeatUpdate,
    SKUCreate,
    SKUUpdate,
    SKUResponse,
    InventoryReceiptCreate,
    InventoryPage,
    UserCreate,
    UserAdminResponse,
    UserRoleUpdate,
    UserPasswordUpdate,
    GroupCreate,
    GroupResponse,
    UserGroupUpdate,
    CompanyProfileUpdate,
    CompanyProfileResponse,
    CategoryCreate,
    CategoryUpdate,
    CategoryResponse,
    StoreSettingsUpdate,
    StoreSettingsResponse,
)
from app.services.store_settings import get_store_settings, update_store_settings
from app.schemas.order import OrderListPage
from app.core.deps import require_admin, require_roles, require_warehouse_manager
from app.models.beat import Beat

router = APIRouter()

@router.post("/brands", response_model=BrandResponse)
def create_brand_endpoint(
    brand: BrandCreate,
    db: Session = Depends(get_db),
    current_user = Depends(require_roles("ADMIN", "ACCOUNTANT")),
):
    return create_brand(db, brand)

@router.post("/warehouses", response_model=WarehouseResponse)
def create_warehouse_endpoint(
    warehouse: WarehouseCreate,
    db: Session = Depends(get_db),
    current_user = Depends(require_admin),
):
    try:
        return create_warehouse(db, warehouse)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

@router.post("/retailers", response_model=RetailerResponse)
def create_retailer_endpoint(
    retailer: RetailerCreate,
    db: Session = Depends(get_db),
    current_user = Depends(require_admin),
):
    try:
        return create_retailer(db, retailer)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

@router.post("/skus", response_model=SKUResponse)
def create_sku_endpoint(
    sku: SKUCreate,
    db: Session = Depends(get_db),
    # The only role check for SKU creation. Accountants were let through here and then refused
    # by the service; the service check is gone and the refusal is now a plain 403.
    current_user = Depends(require_roles("ADMIN", "WAREHOUSE_MANAGER")),
):
    try:
        return create_sku(db, sku)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

@router.post("/categories", response_model=CategoryResponse)
def create_category_endpoint(
    payload: CategoryCreate,
    db: Session = Depends(get_db),
    current_user = Depends(require_admin),
):
    try:
        return create_category(db, payload)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

@router.get("/categories", response_model=list[CategoryResponse])
def list_categories_endpoint(db: Session = Depends(get_db), current_user = Depends(require_admin)):
    return list_categories(db)

@router.patch("/categories/{category_id}", response_model=CategoryResponse)
def update_category_endpoint(
    category_id: int,
    payload: CategoryUpdate,
    db: Session = Depends(get_db),
    current_user = Depends(require_admin),
):
    try:
        return update_category(db, category_id, payload)
    except RecordNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

# Master-data edits are admin-only, deliberately narrower than the matching POSTs (an
# accountant may create a brand but not rewrite one).
@router.patch("/brands/{brand_id}", response_model=BrandResponse)
def update_brand_endpoint(
    brand_id: int,
    payload: BrandUpdate,
    db: Session = Depends(get_db),
    current_user = Depends(require_admin),
):
    try:
        return update_brand(db, brand_id, payload)
    except RecordNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

@router.patch("/retailers/{retailer_id}", response_model=RetailerResponse)
def update_retailer_endpoint(
    retailer_id: int,
    payload: RetailerUpdate,
    db: Session = Depends(get_db),
    current_user = Depends(require_admin),
):
    try:
        return update_retailer(db, retailer_id, payload)
    except RecordNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

@router.patch("/skus/{sku_id}", response_model=SKUResponse)
def update_sku_endpoint(
    sku_id: int,
    payload: SKUUpdate,
    db: Session = Depends(get_db),
    current_user = Depends(require_admin),
):
    try:
        return update_sku(db, sku_id, payload)
    except RecordNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

@router.post("/inventory")
def add_inventory_receipt_endpoint(
    payload: InventoryReceiptCreate,
    db: Session = Depends(get_db),
    current_user = Depends(require_warehouse_manager),
):
    return add_inventory_receipt(db, payload)

@router.get("/inventory", response_model=InventoryPage)
def get_inventory_endpoint(
    db: Session = Depends(get_db),
    current_user = Depends(require_warehouse_manager),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    warehouse_id: int | None = Query(None, ge=1),
):
    items, total = get_inventory(db, limit=limit, offset=offset, warehouse_id=warehouse_id)
    return {"items": items, "total": total}

@router.get("/inventory/overview")
def inventory_overview_endpoint(
    db: Session = Depends(get_db),
    current_user=Depends(require_warehouse_manager),
    warehouse_id: int | None = Query(None, ge=1),
    from_date: str | None = Query(None),
    to_date: str | None = Query(None),
):
    from app.services.metrics import stock_overview
    return stock_overview(db, warehouse_id=warehouse_id, from_date=from_date, to_date=to_date)

def _ledger_filters(from_date, to_date, warehouse_id, brand_id, sku_id, transaction_type):
    return {
        "from_date": from_date,
        "to_date": to_date,
        "warehouse_id": warehouse_id,
        "brand_id": brand_id,
        "sku_id": sku_id,
        "transaction_type": transaction_type,
    }

@router.get("/inventory/ledger")
def get_stock_ledger_endpoint(
    db: Session = Depends(get_db),
    current_user = Depends(require_warehouse_manager),
    from_date: str | None = Query(None),
    to_date: str | None = Query(None),
    warehouse_id: int | None = Query(None, ge=1),
    brand_id: int | None = Query(None, ge=1),
    sku_id: int | None = Query(None, ge=1),
    transaction_type: Literal["IN", "OUT", "RETURN", "ADJUST"] | None = Query(None),
):
    return get_stock_ledger(db, **_ledger_filters(from_date, to_date, warehouse_id, brand_id, sku_id, transaction_type))

@router.get("/inventory/ledger/export")
def export_stock_ledger_endpoint(
    db: Session = Depends(get_db),
    current_user = Depends(require_warehouse_manager),
    from_date: str | None = Query(None),
    to_date: str | None = Query(None),
    warehouse_id: int | None = Query(None, ge=1),
    brand_id: int | None = Query(None, ge=1),
    sku_id: int | None = Query(None, ge=1),
    transaction_type: Literal["IN", "OUT", "RETURN", "ADJUST"] | None = Query(None),
):
    def names(model, record_id):
        return (db.query(model.name).filter(model.id == record_id).scalar() if record_id else None) or "All"

    labels = {
        "From": from_date or "Beginning",
        "To": to_date or "Today",
        "Warehouse": names(Warehouse, warehouse_id),
        "Brand": names(Brand, brand_id),
        "SKU": names(SKU, sku_id),
        "Type": TYPE_LABELS.get(transaction_type, "All"),
    }
    output = export_stock_ledger_xlsx(
        db, _ledger_filters(from_date, to_date, warehouse_id, brand_id, sku_id, transaction_type), labels
    )
    filename = f"stock_ledger_{datetime.utcnow().strftime('%Y%m%d_%H%M%S')}.xlsx"
    headers = {"Content-Disposition": f'attachment; filename="{filename}"'}
    return StreamingResponse(
        output,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers=headers,
    )

@router.get("/orders", response_model=OrderListPage)
def get_orders_endpoint(
    db: Session = Depends(get_db),
    current_user = Depends(require_roles("ADMIN", "ACCOUNTANT", "WAREHOUSE_MANAGER")),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    status: str | None = Query(None),
    payment_status: str | None = Query(None),
    search: str | None = Query(None),
    from_date: str | None = Query(None),
    to_date: str | None = Query(None),
    has_invoice: bool | None = Query(None),
    channel: Literal["ONLINE", "OFFLINE"] | None = Query(None),
    salesman_id: int | None = Query(None),
):
    items, total = get_orders_page(
        db,
        current_user,
        limit=limit,
        offset=offset,
        status=status,
        payment_status=payment_status,
        search=search,
        from_date=from_date,
        to_date=to_date,
        has_invoice=has_invoice,
        channel=channel,
        salesman_id=salesman_id,
    )
    total_value = get_orders_value(
        db,
        current_user,
        status=status,
        payment_status=payment_status,
        search=search,
        from_date=from_date,
        to_date=to_date,
        has_invoice=has_invoice,
        channel=channel,
        salesman_id=salesman_id,
    )
    return {"items": items, "total": total, "total_value": total_value}

@router.get("/orders/export")
def export_orders_endpoint(
    db: Session = Depends(get_db),
    current_user = Depends(require_roles("ADMIN", "ACCOUNTANT", "WAREHOUSE_MANAGER")),
    status: str | None = Query(None),
    payment_status: str | None = Query(None),
    search: str | None = Query(None),
    from_date: str | None = Query(None),
    to_date: str | None = Query(None),
    has_invoice: bool | None = Query(None),
    channel: Literal["ONLINE", "OFFLINE"] | None = Query(None),
    salesman_id: int | None = Query(None),
):
    output = export_orders_excel(
        db,
        status=status,
        payment_status=payment_status,
        search=search,
        from_date=from_date,
        to_date=to_date,
        has_invoice=has_invoice,
        channel=channel,
        salesman_id=salesman_id,
    )
    filename = f"orders_export_{datetime.utcnow().strftime('%Y%m%d_%H%M%S')}.xlsx"
    headers = {"Content-Disposition": f'attachment; filename="{filename}"'}
    return StreamingResponse(
        output,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers=headers,
    )

@router.get("/invoices/export")
def export_invoices_endpoint(
    db: Session = Depends(get_db),
    current_user = Depends(require_roles("ADMIN", "ACCOUNTANT", "WAREHOUSE_MANAGER")),
    format: str = Query("xlsx"),
    from_date: str | None = Query(None),
    to_date: str | None = Query(None),
):
    if format == "xlsx":
        output = export_invoices_xlsx(db, from_date=from_date, to_date=to_date)
        media_type = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        ext = "xlsx"
    elif format == "csv":
        output = export_invoices_csv(db, from_date=from_date, to_date=to_date)
        media_type = "text/csv"
        ext = "csv"
    else:
        raise HTTPException(status_code=400, detail="format must be 'xlsx' or 'csv'")

    filename = f"invoices_export_{datetime.utcnow().strftime('%Y%m%d_%H%M%S')}.{ext}"
    headers = {"Content-Disposition": f'attachment; filename="{filename}"'}
    return StreamingResponse(output, media_type=media_type, headers=headers)

@router.get("/summary")
def get_admin_summary_endpoint(
    db: Session = Depends(get_db),
    current_user = Depends(require_admin),
    from_date: str | None = Query(None),
    to_date: str | None = Query(None),
):
    return get_admin_summary(db, from_date=from_date, to_date=to_date)

def _company_profile_view(profile) -> CompanyProfileResponse:
    """Attach the computed completeness list the stored row does not carry."""
    view = CompanyProfileResponse.model_validate(profile)
    view.missing_invoice_fields = missing_company_invoice_fields(profile)
    return view


@router.get("/company-profile", response_model=CompanyProfileResponse)
def get_company_profile_endpoint(db: Session = Depends(get_db), current_user = Depends(require_admin)):
    return _company_profile_view(get_company_profile(db))

@router.patch("/company-profile", response_model=CompanyProfileResponse)
def update_company_profile_endpoint(
    payload: CompanyProfileUpdate,
    db: Session = Depends(get_db),
    current_user = Depends(require_admin),
):
    return _company_profile_view(update_company_profile(db, payload))

@router.get("/store-settings", response_model=StoreSettingsResponse)
def get_store_settings_endpoint(db: Session = Depends(get_db), current_user = Depends(require_admin)):
    return get_store_settings(db)

@router.patch("/store-settings", response_model=StoreSettingsResponse)
def update_store_settings_endpoint(
    payload: StoreSettingsUpdate,
    db: Session = Depends(get_db),
    current_user = Depends(require_admin),
):
    try:
        return update_store_settings(db, payload)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

@router.get("/orders/status-summary")
def get_order_status_summary_endpoint(
    db: Session = Depends(get_db),
    current_user = Depends(require_roles("ADMIN", "ACCOUNTANT", "WAREHOUSE_MANAGER")),
    from_date: str | None = Query(None),
    to_date: str | None = Query(None),
    salesman_id: int | None = Query(None),
):
    return get_order_status_summary(db, from_date=from_date, to_date=to_date, salesman_id=salesman_id)

@router.get("/retailers", response_model=list[RetailerResponse])
def list_retailers_endpoint(db: Session = Depends(get_db), current_user = Depends(require_roles("ADMIN", "ACCOUNTANT", "WAREHOUSE_MANAGER"))):
    return list_retailers(db)

@router.patch("/retailers/{retailer_id}/beat", response_model=RetailerResponse)
def set_retailer_beat_endpoint(
    retailer_id: int,
    payload: RetailerBeatUpdate,
    db: Session = Depends(get_db),
    current_user = Depends(require_admin),
):
    try:
        return set_retailer_beat(db, retailer_id, payload.beat_id)
    except ValueError as e:
        message = str(e)
        status_code = 404 if message == "Retailer not found" else 400
        raise HTTPException(status_code=status_code, detail=message)

@router.get("/salesmen", response_model=list[EmployeeResponse])
def list_salesmen_endpoint(db: Session = Depends(get_db), current_user = Depends(require_roles("ADMIN", "ACCOUNTANT", "WAREHOUSE_MANAGER"))):
    return list_salesmen(db)

@router.get("/drivers", response_model=list[EmployeeResponse])
def list_drivers_endpoint(db: Session = Depends(get_db), current_user = Depends(require_roles("ADMIN", "WAREHOUSE_MANAGER"))):
    return list_drivers(db)

@router.get("/skus", response_model=list[SKUResponse])
def list_skus_endpoint(db: Session = Depends(get_db), current_user = Depends(require_roles("ADMIN", "ACCOUNTANT", "WAREHOUSE_MANAGER"))):
    return list_skus(db)

@router.get("/warehouses", response_model=list[WarehouseResponse])
def list_warehouses_endpoint(db: Session = Depends(get_db), current_user = Depends(require_roles("ADMIN", "ACCOUNTANT", "WAREHOUSE_MANAGER"))):
    return list_warehouses(db)

@router.get("/beats")
def list_beats_endpoint(db: Session = Depends(get_db), current_user = Depends(require_roles("ADMIN", "ACCOUNTANT", "WAREHOUSE_MANAGER"))):
    return db.query(Beat).order_by(Beat.name).all()

@router.post("/beats")
def create_beat_endpoint(payload: dict, db: Session = Depends(get_db), current_user = Depends(require_admin)):
    name = (payload.get("name") or "").strip()
    if not name:
        from fastapi import HTTPException
        raise HTTPException(status_code=400, detail="Beat name is required")
    existing = db.query(Beat).filter(Beat.name == name).first()
    if existing:
        from fastapi import HTTPException
        raise HTTPException(status_code=400, detail="Beat already exists")
    beat = Beat(name=name, warehouse_id=payload.get("warehouse_id") or None)
    db.add(beat)
    db.commit()
    db.refresh(beat)
    return beat

@router.patch("/beats/{beat_id}")
def update_beat_endpoint(beat_id: int, payload: BeatUpdate, db: Session = Depends(get_db), current_user = Depends(require_admin)):
    beat = db.get(Beat, beat_id)
    if beat is None:
        raise HTTPException(status_code=404, detail="Beat not found")
    changes = payload.model_dump(exclude_unset=True)
    if "name" in changes and db.query(Beat).filter(Beat.name == changes["name"], Beat.id != beat_id).first():
        raise HTTPException(status_code=400, detail="Beat already exists")
    if changes.get("warehouse_id") is not None and db.get(Warehouse, changes["warehouse_id"]) is None:
        raise HTTPException(status_code=400, detail="Warehouse not found")
    for field, value in changes.items():
        setattr(beat, field, value)
    db.commit()
    db.refresh(beat)
    return beat

@router.get("/lookups")
def list_lookups_endpoint(db: Session = Depends(get_db), current_user = Depends(require_roles("ADMIN", "ACCOUNTANT", "WAREHOUSE_MANAGER"))):
    return {
        "brands": list_brands(db),
        "retailers": list_retailers(db),
        "warehouses": list_warehouses(db),
        "skus": list_skus(db),
        "salesmen": list_salesmen(db),
        "warehouse_managers": list_warehouse_managers(db),
        "drivers": list_drivers(db),
        "beats": db.query(Beat).order_by(Beat.name).all(),
    }

@router.get("/groups", response_model=list[GroupResponse])
def list_groups_endpoint(db: Session = Depends(get_db), current_user = Depends(require_admin)):
    return list_groups(db)

@router.post("/groups", response_model=GroupResponse)
def create_group_endpoint(payload: GroupCreate, db: Session = Depends(get_db), current_user = Depends(require_admin)):
    try:
        return create_group(db, payload)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

@router.get("/users", response_model=list[UserAdminResponse])
def list_users_endpoint(db: Session = Depends(get_db), current_user = Depends(require_admin)):
    return list_users(db)

@router.post("/users", response_model=UserAdminResponse)
def create_user_endpoint(payload: UserCreate, db: Session = Depends(get_db), current_user = Depends(require_admin)):
    try:
        return create_user(
            db,
            payload.email,
            payload.password,
            payload.role,
            payload.employee_id,
            payload.phone_number,
            payload.is_active,
            payload.group_id,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

@router.patch("/users/{user_id}/active", response_model=UserAdminResponse)
def set_user_active_endpoint(
    user_id: int,
    is_active: bool = Query(...),
    db: Session = Depends(get_db),
    current_user = Depends(require_admin),
):
    try:
        return set_user_active(db, user_id, is_active, current_user)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))

@router.patch("/users/{user_id}/role", response_model=UserAdminResponse)
def set_user_role_endpoint(
    user_id: int,
    payload: UserRoleUpdate,
    db: Session = Depends(get_db),
    current_user = Depends(require_admin),
):
    try:
        return set_user_role(db, user_id, payload.role, current_user)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

@router.patch("/users/{user_id}/password", response_model=UserAdminResponse)
def set_user_password_endpoint(
    user_id: int,
    payload: UserPasswordUpdate,
    db: Session = Depends(get_db),
    current_user = Depends(require_admin),
):
    try:
        return set_user_password(db, user_id, payload.password, current_user)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))

@router.delete("/users/{user_id}", response_model=UserAdminResponse)
def delete_user_endpoint(
    user_id: int,
    db: Session = Depends(get_db),
    current_user = Depends(require_admin),
):
    try:
        return soft_delete_user(db, user_id, current_user)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))

@router.patch("/users/{user_id}/group", response_model=UserAdminResponse)
def set_user_group_endpoint(
    user_id: int,
    payload: UserGroupUpdate,
    db: Session = Depends(get_db),
    current_user = Depends(require_admin),
):
    try:
        return set_user_group(db, user_id, payload.group_id, current_user)
    except ValueError as e:
        message = str(e)
        status_code = 404 if "not found" in message.lower() else 400
        raise HTTPException(status_code=status_code, detail=message)
