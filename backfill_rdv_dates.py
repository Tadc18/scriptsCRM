"""
Backfill first_rdv_at and demo_at on crm_companies from Notion cache.

Usage:
    python scripts/backfill_rdv_dates.py

Requires:
    - scripts/notion_data.json (run fetch_notion_data.py first)
    - Migration 034_companies_rdv_dates.sql applied
    - livequote-crm/.env.local with NEXT_PUBLIC_SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY
"""

import os
import sys
import json
from dotenv import load_dotenv
from supabase import create_client

load_dotenv(os.path.join(os.path.dirname(__file__), '..', 'livequote-crm', '.env.local'))

SUPABASE_URL = os.environ['NEXT_PUBLIC_SUPABASE_URL']
SUPABASE_KEY = os.environ['SUPABASE_SERVICE_ROLE_KEY']
CACHE_FILE = os.path.join(os.path.dirname(__file__), 'notion_data.json')
BATCH_SIZE = 50


def extract_date(props: dict, key: str) -> str | None:
    prop = props.get(key, {})
    if prop.get('type') != 'date':
        return None
    date_obj = prop.get('date')
    if not date_obj:
        return None
    start = date_obj.get('start', '')
    return start if start else None


def main() -> None:
    if not os.path.exists(CACHE_FILE):
        print(f"ERROR: {CACHE_FILE} not found. Run fetch_notion_data.py first.")
        sys.exit(1)

    with open(CACHE_FILE, 'r', encoding='utf-8') as f:
        entries = json.load(f)
    print(f"Loaded {len(entries)} entries from cache")

    # Build map: notion_page_id -> {first_rdv_at?, demo_at?}
    notion_dates: dict[str, dict[str, str]] = {}
    for entry in entries:
        page_id = entry['id']
        props = entry.get('properties', {})
        first_rdv = extract_date(props, '1er RDV')
        demo = extract_date(props, 'RDV Démo')
        if first_rdv or demo:
            dates: dict[str, str] = {}
            if first_rdv:
                dates['first_rdv_at'] = first_rdv
            if demo:
                dates['demo_at'] = demo
            notion_dates[page_id] = dates

    print(f"Entries with at least one date: {len(notion_dates)}")

    if not notion_dates:
        print("Nothing to backfill.")
        return

    supabase = create_client(SUPABASE_URL, SUPABASE_KEY)

    updated = 0
    skipped = 0
    errors = 0
    notion_ids = list(notion_dates.keys())

    for i in range(0, len(notion_ids), BATCH_SIZE):
        batch = notion_ids[i:i + BATCH_SIZE]

        result = supabase.table('crm_companies') \
            .select('id, notion_id') \
            .in_('notion_id', batch) \
            .execute()

        matched_notion_ids = {row['notion_id'] for row in result.data}
        skipped += len(batch) - len(matched_notion_ids)

        for row in result.data:
            dates = notion_dates[row['notion_id']]
            try:
                supabase.table('crm_companies').update(dates).eq('id', row['id']).execute()
                updated += 1
            except Exception as e:
                print(f"  ERROR updating company {row['id']}: {e}")
                errors += 1

        print(f"  Batch {i // BATCH_SIZE + 1}: {len(result.data)} matched / {len(batch)} in batch")

    print(f"\n{'=' * 50}")
    print("BACKFILL COMPLETE")
    print(f"{'=' * 50}")
    print(f"  Updated : {updated}")
    print(f"  Skipped : {skipped}  (no matching company in Supabase)")
    print(f"  Errors  : {errors}")


if __name__ == '__main__':
    main()
