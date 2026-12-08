"""Set stock at one warehouse to a physical count, recorded in the stock ledger as adjustments.

Safe to run against production: it prints what would change and touches nothing unless
--apply is given, and it is all-or-nothing — one unknown code or one count below what open
orders hold, and nothing is written.

Usage (from the ascend-backend directory):

    # See the change, touching nothing (the default):
    DATABASE_URL=postgresql://... python scripts/stock_count.py \\
        --warehouse City --counts scripts/stock_counts/city-jabsons-2026-12-08.csv

    # Actually write:
    DATABASE_URL=postgresql://... python scripts/stock_count.py \\
        --warehouse City --counts scripts/stock_counts/city-jabsons-2026-12-08.csv --apply

The counts file is a CSV with columns code,counted — the SKU code and the counted pieces.
SKUs not in the file are left alone. Re-running the same file is harmless: once stock matches
the count, the change is 0 and no ledger row is written.
"""

import argparse
import csv
import os
import sys

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

# The app's settings modules read this at import time; this script never issues a token.
os.environ.setdefault("SECRET_KEY", "unused-by-this-script")

from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402

from app.models import SKU, Inventory, Warehouse  # noqa: E402
from app.services.stock_count import StockCountError, adjust_to_count  # noqa: E402


def read_counts(path):
    with open(path, newline="") as handle:
        rows = [(row["code"].strip(), int(row["counted"])) for row in csv.DictReader(handle)]
    codes = [code for code, _ in rows]
    duplicates = {code for code in codes if codes.count(code) > 1}
    if duplicates:
        sys.exit(f"Codes listed more than once: {', '.join(sorted(duplicates))}")
    return rows


def run(db, warehouse_name, counts):
    """Applies every count inside the session; returns the report rows. Raises on any problem."""
    warehouse = db.query(Warehouse).filter(Warehouse.name == warehouse_name).one_or_none()
    if warehouse is None:
        names = ", ".join(w.name for w in db.query(Warehouse).order_by(Warehouse.name))
        raise StockCountError(f"No warehouse named {warehouse_name!r}. Warehouses: {names}")
    skus = {sku.code: sku for sku in db.query(SKU).filter(SKU.code.in_([code for code, _ in counts]))}
    missing = [code for code, _ in counts if code not in skus]
    if missing:
        raise StockCountError(f"No SKU with code: {', '.join(missing)}")

    report = []
    for code, counted in counts:
        sku = skus[code]
        inventory = db.query(Inventory).filter_by(sku_id=sku.id, warehouse_id=warehouse.id).first()
        books = inventory.total_quantity if inventory else 0
        reserved = inventory.reserved_quantity if inventory else 0
        try:
            change = adjust_to_count(db, sku.id, warehouse.id, counted)
        except StockCountError as error:
            raise StockCountError(f"{code}: {error}") from error
        report.append((code, sku.name, sku.mrp, books, reserved, counted, change))
    return warehouse, report


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--warehouse", required=True, help="Warehouse name, e.g. City")
    parser.add_argument("--counts", required=True, help="CSV with columns code,counted")
    parser.add_argument("--apply", action="store_true", help="Write the adjustments (default: dry run)")
    args = parser.parse_args()

    database_url = os.environ.get("DATABASE_URL")
    if not database_url:
        sys.exit("DATABASE_URL is required.")
    counts = read_counts(args.counts)
    db = sessionmaker(bind=create_engine(database_url))()
    try:
        warehouse, report = run(db, args.warehouse, counts)
    except StockCountError as error:
        db.rollback()
        sys.exit(f"Nothing written. {error}")

    print(f"Warehouse: {warehouse.name} (id {warehouse.id})\n")
    print(f"{'Code':<14} {'SKU':<46} {'MRP':>5} {'Books':>7} {'Reserved':>8} {'Counted':>8} {'Change':>7}")
    for code, name, mrp, books, reserved, counted, change in report:
        mrp_text = f"{mrp:.0f}" if mrp is not None else "-"
        print(f"{code:<14} {name[:46]:<46} {mrp_text:>5} {books:>7} {reserved:>8} {counted:>8} {change:>+7}")
    print(f"\nNet change: {sum(row[-1] for row in report):+} pieces across {sum(1 for row in report if row[-1])} SKUs.")

    if args.apply:
        db.commit()
        print("Applied. The stock ledger shows these as Adjustment movements.")
    else:
        db.rollback()
        print("Dry run: nothing written. Re-run with --apply to write.")


if __name__ == "__main__":
    main()
