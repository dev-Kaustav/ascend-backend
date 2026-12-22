"""Correct legacy GST-inclusive invoice snapshots after approval of internal bill repairs.

Dry run by default. Use --apply --backup PATH to write all corrections atomically.
The backup records old/new tax fields and PDF digests for every affected invoice.
"""
import argparse
import hashlib
import json
from pathlib import Path
import sys
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import text
from sqlalchemy.orm import selectinload

from app.models import CompanyProfile, Invoice, InvoiceLine
from app.services.finance import ZERO, _round_money, inclusive_tax_amount
from app.services.invoice import _tax_components_for_item
from app.services.invoice_pdf import render_invoice_pdf

PREFIXES = ("cgst", "sgst", "igst", "cess")
MONEY_FIELDS = ("taxable_value", "total_tax_amount", *(f"{p}_amount" for p in PREFIXES))


def corrected_line(line):
    rates = [SimpleNamespace(tax_type=p.upper(), rate=getattr(line, f"{p}_rate"))
             for p in PREFIXES if getattr(line, f"{p}_rate")]
    rate = sum((row.rate for row in rates), ZERO)
    tax = inclusive_tax_amount(line.line_total, rate)
    if tax == line.total_tax_amount:
        return None
    if line.total_tax_amount != _round_money(line.line_total * rate / 100):
        raise ValueError(f"Invoice line {line.id} does not match the legacy GST formula")
    if line.taxable_value + line.total_tax_amount != line.line_total:
        raise ValueError(f"Invoice line {line.id} does not reconcile")
    components = _tax_components_for_item(SimpleNamespace(taxes=rates), tax)
    return {
        "taxable_value": line.line_total - tax,
        "total_tax_amount": tax,
        **{f"{p}_amount": components[f"{p}_amount"] for p in PREFIXES},
    }


def values(obj, fields):
    return {field: getattr(obj, field) for field in fields}


def plan_repairs(db):
    company = db.query(CompanyProfile).order_by(CompanyProfile.id).first()
    invoices = db.query(Invoice).options(
        selectinload(Invoice.lines), selectinload(Invoice.payment_qr_image)
    ).order_by(Invoice.id).all()
    repairs = []
    for invoice in invoices:
        lines = []
        corrected_lines = []
        for line in invoice.lines:
            correction = corrected_line(line)
            if correction:
                lines.append({"id": line.id, "before": values(line, MONEY_FIELDS), "after": correction})
            corrected_lines.append(SimpleNamespace(
                **(values(line, InvoiceLine.__table__.columns.keys()) | (correction or {}))
            ))
        if not lines:
            continue

        for field in (*MONEY_FIELDS, "grand_total"):
            line_field = "line_total" if field == "grand_total" else field
            if getattr(invoice, field) != sum((getattr(line, line_field) for line in invoice.lines), ZERO):
                raise ValueError(f"Invoice {invoice.invoice_number} does not reconcile: {field}")

        after = {field: sum((getattr(line, field) for line in corrected_lines), ZERO)
                 for field in MONEY_FIELDS}
        corrected = SimpleNamespace(
            **(values(invoice, Invoice.__table__.columns.keys()) | after),
            lines=corrected_lines,
            payment_qr_image=invoice.payment_qr_image,
        )
        after["pdf_sha256"] = hashlib.sha256(render_invoice_pdf(corrected, company).getvalue()).hexdigest()
        repairs.append({
            "id": invoice.id, "invoice_number": invoice.invoice_number,
            "grand_total": invoice.grand_total,
            "before": values(invoice, (*MONEY_FIELDS, "pdf_sha256")),
            "after": after,
            "lines": lines,
        })
    return repairs


def apply_repairs(db, repairs):
    # The caller holds an exclusive lock on both tables. PostgreSQL DDL and the
    # corrections share one transaction, so rollback restores both data and guards.
    for table, trigger in (
        ("invoices", "trg_invoices_immutable_update"),
        ("invoice_lines", "trg_invoice_lines_immutable_update"),
    ):
        db.execute(text(f"ALTER TABLE {table} DISABLE TRIGGER {trigger}"))
    for repair in repairs:
        for line in repair["lines"]:
            db.execute(InvoiceLine.__table__.update().where(InvoiceLine.id == line["id"]).values(**line["after"]))
        db.execute(Invoice.__table__.update().where(Invoice.id == repair["id"]).values(**repair["after"]))
    for table, trigger in (
        ("invoice_lines", "trg_invoice_lines_immutable_update"),
        ("invoices", "trg_invoices_immutable_update"),
    ):
        db.execute(text(f"ALTER TABLE {table} ENABLE TRIGGER {trigger}"))


def main():
    from app.db.session import SessionLocal

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--backup", type=Path)
    args = parser.parse_args()
    if args.apply and args.backup is None:
        parser.error("--apply requires --backup")
    if inclusive_tax_amount(270, 5) != _round_money("12.86"):
        raise RuntimeError("Deploy the corrected inclusive GST formula first")

    with SessionLocal() as db:
        if args.apply:
            db.execute(text("LOCK TABLE invoices, invoice_lines IN ACCESS EXCLUSIVE MODE"))
        repairs = plan_repairs(db)
        old_tax = sum((r["before"]["total_tax_amount"] for r in repairs), ZERO)
        new_tax = sum((r["after"]["total_tax_amount"] for r in repairs), ZERO)
        print(f"Affected: {len(repairs)} invoices, {sum(len(r['lines']) for r in repairs)} lines")
        print(f"GST: {old_tax:.2f} -> {new_tax:.2f} (reduction {old_tax - new_tax:.2f})")
        print(f"Grand total: {sum((r['grand_total'] for r in repairs), ZERO):.2f}")
        if args.backup:
            with args.backup.open("x") as backup:
                json.dump(repairs, backup, default=str, indent=2)
        if args.apply and repairs:
            apply_repairs(db, repairs)
            db.commit()
            print("Applied successfully.")
        else:
            db.rollback()
            print("No changes written.")


if __name__ == "__main__":
    main()
