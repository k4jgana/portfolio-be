"""Import a film export and backfill missing collection metadata."""
import argparse
import csv
import logging
import time

from persistence import Movie, get_db_session, init_db
from services.catalog_metadata import enrich

logging.basicConfig(level=logging.INFO)


def import_csv(path):
    db = get_db_session()
    count = 0
    try:
        with open(path, newline="", encoding="utf-8-sig") as file:
            for row in csv.DictReader(file):
                title, year = row["Name"].strip(), int(row["Year"])
                if not db.query(Movie).filter(Movie.title == title, Movie.year == year).first():
                    db.add(Movie(title=title, year=year, added_date=row["Date"] or None))
                    db.flush()
                    count += 1
        db.commit()
        print(f"Imported {count} films", flush=True)
    finally:
        db.close()


def backfill(model, kind, retries, include_unmatched=False):
    for attempt in range(retries):
        db = get_db_session()
        try:
            statuses = ["pending", "failed"]
            if include_unmatched and attempt == 0:
                statuses.append("unmatched")
            ids = [row[0] for row in db.query(model.id).filter(
                model.enrichment_status.is_(None) | model.enrichment_status.in_(statuses)
            ).order_by(model.id).all()]
        finally:
            db.close()
        if not ids:
            return
        print(f"{kind}: {len(ids)} records to process, pass {attempt + 1}", flush=True)
        for record_id in ids:
            enrich(kind, record_id)
        if attempt + 1 < retries:
            time.sleep(10)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--csv")
    parser.add_argument("--kind", choices=["movie"], default="movie")
    parser.add_argument("--retries", type=int, default=3)
    parser.add_argument("--include-unmatched", action="store_true")
    args = parser.parse_args()
    init_db()
    if args.csv:
        import_csv(args.csv)
    backfill(Movie, "movie", args.retries, args.include_unmatched)
