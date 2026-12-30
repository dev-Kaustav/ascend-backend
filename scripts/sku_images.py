"""Set SKU product images (the cover plus up to three carousel images) from a CSV.

Safe to run against production: it prints what would change and touches nothing unless
--apply is given, and it is all-or-nothing — one unknown id, a name that does not match the
id, or a non-https link, and nothing is written.

Usage (from the ascend-backend directory, on the server):

    # See the change, touching nothing (the default):
    docker compose exec app python scripts/sku_images.py --images scripts/sku_images/2026-12-30.csv

    # Actually write:
    docker compose exec app python scripts/sku_images.py --images scripts/sku_images/2026-12-30.csv --apply

The CSV has columns id,name,image_1,image_2,image_3,image_4. image_1 is the cover used on
every list, cart and order; images 2-4 are the extra product-page carousel images (blanks are
skipped). name must equal the SKU's name in the database, so a wrong id cannot slip through.
SKUs not in the file are left alone. Re-running the same file changes nothing.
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

from app.models import SKU  # noqa: E402
from app.schemas.admin import MAX_EXTRA_IMAGES, validate_https_url  # noqa: E402

IMAGE_COLUMNS = [f"image_{n}" for n in range(1, MAX_EXTRA_IMAGES + 2)]


def read_images(path):
    """Returns [(id, name, cover, extras)]; exits on a malformed file."""
    rows, problems = [], []
    with open(path, newline="") as handle:
        for line, row in enumerate(csv.DictReader(handle), start=2):
            try:
                urls = [validate_https_url(row.get(column)) for column in IMAGE_COLUMNS]
            except ValueError:
                problems.append(f"line {line}: every image must be an https:// link")
                continue
            urls = [url for url in urls if url]
            if not urls:
                problems.append(f"line {line}: no image")
                continue
            rows.append((int(row["id"]), row["name"].strip(), urls[0], urls[1:] or None))
    ids = [row[0] for row in rows]
    duplicates = sorted({sku_id for sku_id in ids if ids.count(sku_id) > 1})
    if duplicates:
        problems.append(f"ids listed more than once: {', '.join(map(str, duplicates))}")
    if problems:
        sys.exit("Nothing written.\n" + "\n".join(problems))
    return rows


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--images", required=True, help="CSV with columns id,name,image_1..image_4")
    parser.add_argument("--apply", action="store_true", help="Write the images (default: dry run)")
    args = parser.parse_args()

    database_url = os.environ.get("DATABASE_URL")
    if not database_url:
        sys.exit("DATABASE_URL is required.")
    rows = read_images(args.images)
    db = sessionmaker(bind=create_engine(database_url))()

    skus = {sku.id: sku for sku in db.query(SKU).filter(SKU.id.in_([row[0] for row in rows]))}
    problems = [f"id {sku_id}: no such SKU" for sku_id, *_ in rows if sku_id not in skus]
    problems += [
        f"id {sku_id}: file says {name!r}, database says {skus[sku_id].name.strip()!r}"
        for sku_id, name, *_ in rows
        if sku_id in skus and skus[sku_id].name.strip() != name
    ]
    if problems:
        db.rollback()
        sys.exit("Nothing written.\n" + "\n".join(problems))

    changed = 0
    for sku_id, name, cover, extras in rows:
        sku = skus[sku_id]
        if sku.image_url == cover and (sku.extra_image_urls or None) == extras:
            continue
        changed += 1
        before = 1 + len(sku.extra_image_urls or []) if sku.image_url else 0
        print(f"{sku_id:>4}  {name[:55]:<55}  images {before} -> {1 + len(extras or [])}")
        sku.image_url = cover
        sku.extra_image_urls = extras

    db.flush()
    still_missing = db.query(SKU).filter((SKU.image_url.is_(None)) | (SKU.image_url == "")).order_by(SKU.id).all()
    print(f"\n{changed} SKUs change; {len(rows) - changed} already match.")
    if still_missing:
        print(f"{len(still_missing)} SKUs would still have no image:")
        for sku in still_missing:
            print(f"{sku.id:>4}  {sku.name}")
    else:
        print("Every SKU would have an image.")

    if args.apply:
        db.commit()
        print("Applied.")
    else:
        db.rollback()
        print("Dry run: nothing written. Re-run with --apply to write.")


if __name__ == "__main__":
    main()
