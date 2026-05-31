"""
Synchronise la date de relance Notion → CRM (crm_funnel_entries.follow_up_date)
pour toutes les entreprises du funnel 00000000-0000-0000-0000-000000000001.

Le trigger 077 propage automatiquement follow_up_date → crm_companies.to_follow_up_at.

Pour chaque entreprise du funnel (is_current=True) :
  1. Récupère le nom depuis crm_companies
  2. Cherche une correspondance par nom dans la BDD Notion
  3. Lit "A relancer le" dans Notion
  4. Si différent de crm_funnel_entries.follow_up_date → met à jour le funnel entry

Usage :
    pip install requests supabase python-dotenv
    python3 scripts/sync_follow_up_from_notion.py [--dry-run] [--force-refresh]
"""

import json
import logging
import os
import re
import sys
import time
import unicodedata
from pathlib import Path

import requests
from dotenv import load_dotenv
from supabase import Client, create_client

load_dotenv(Path(__file__).resolve().parent.parent / 'livequote-crm' / '.env.local')

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s %(levelname)s: %(message)s',
    datefmt='%H:%M:%S',
)
logger = logging.getLogger(__name__)
logging.getLogger('httpx').setLevel(logging.WARNING)
logging.getLogger('httpcore').setLevel(logging.WARNING)

# ============================================================
# CONFIG
# ============================================================

NOTION_TOKEN = os.environ['NOTION_TOKEN']
NOTION_API_VERSION = '2025-09-03'
DATA_SOURCE_ID = '1f91cd86-fd74-80cd-a69d-000b3c3d6244'
FUNNEL_ID = '00000000-0000-0000-0000-000000000001'

SUPABASE_URL = os.environ['NEXT_PUBLIC_SUPABASE_URL']
SUPABASE_KEY = os.environ['SUPABASE_SERVICE_ROLE_KEY']

CACHE_FILE = Path(__file__).resolve().parent / 'notion_relance_cache.json'
LEGACY_CACHE = Path(__file__).resolve().parent / 'notion_data.json'

MAX_EMPTY_PAGES = 30


# ============================================================
# HELPERS
# ============================================================


def normalize_name(name: str) -> str:
    """Normalize for matching: lowercase, no accents, collapsed spaces."""
    if not name:
        return ''
    result = name.lower().strip()
    result = ''.join(
        c for c in unicodedata.normalize('NFD', result)
        if unicodedata.category(c) != 'Mn'
    )
    result = re.sub(r'\s+', ' ', result)
    return result


def fetch_all_notion_pages() -> list[dict]:
    """Fetch all pages from the Notion BDD prospection via search API."""
    headers = {
        'Authorization': f'Bearer {NOTION_TOKEN}',
        'Notion-Version': NOTION_API_VERSION,
        'Content-Type': 'application/json',
    }
    all_pages: list[dict] = []
    cursor: str | None = None
    page_num = 0
    empty_streak = 0

    logger.info("Fetching Notion pages via search API...")

    while True:
        body: dict = {
            'filter': {'value': 'page', 'property': 'object'},
            'page_size': 100,
        }
        if cursor:
            body['start_cursor'] = cursor

        resp = requests.post(
            'https://api.notion.com/v1/search',
            headers=headers,
            json=body,
            timeout=60,
        )
        resp.raise_for_status()
        data = resp.json()

        results = data.get('results', [])
        matched = [
            p for p in results
            if p.get('parent', {}).get('data_source_id') == DATA_SOURCE_ID
        ]
        all_pages.extend(matched)
        page_num += 1

        if matched:
            empty_streak = 0
        else:
            empty_streak += 1

        logger.info(f"  Page {page_num}: {len(matched)} matched (total: {len(all_pages)})")

        if not data.get('has_more') or not data.get('next_cursor'):
            break
        if empty_streak >= MAX_EMPTY_PAGES:
            logger.info(f"  Early stop: {MAX_EMPTY_PAGES} consecutive empty pages")
            break
        cursor = data['next_cursor']
        time.sleep(0.35)

    logger.info(f"Total Notion pages: {len(all_pages)}")
    return all_pages


def extract_name(notion_page: dict) -> str:
    """Extract company name from Notion page (property 'Nom')."""
    prop = notion_page.get('properties', {}).get('Nom', {})
    if prop.get('type') == 'title':
        title_parts = prop.get('title', [])
        if title_parts:
            return title_parts[0].get('plain_text', '').strip()
    return ''


def extract_follow_up_date(notion_page: dict) -> str | None:
    """Extract 'A relancer le' date as YYYY-MM-DD or None."""
    prop = notion_page.get('properties', {}).get('A relancer le', {})
    if prop.get('type') != 'date':
        return None
    date_obj = prop.get('date')
    if not date_obj:
        return None
    start = date_obj.get('start')
    if not start:
        return None
    return start[:10]


def fetch_all_paginated(supabase: Client, table: str, select: str, filters: dict | None = None) -> list[dict]:
    """Fetch all rows with pagination (Supabase caps at 1000)."""
    rows: list[dict] = []
    offset = 0
    while True:
        query = supabase.table(table).select(select).range(offset, offset + 999)
        if filters:
            for k, v in filters.items():
                if v is None:
                    query = query.is_(k, 'null')
                else:
                    query = query.eq(k, v)
        batch = query.execute()
        rows.extend(batch.data)
        if len(batch.data) < 1000:
            break
        offset += 1000
    return rows


# ============================================================
# MAIN
# ============================================================


def main() -> None:
    dry_run = '--dry-run' in sys.argv
    force_refresh = '--force-refresh' in sys.argv

    if dry_run:
        logger.info("=== DRY RUN — aucune écriture ===")

    # 1) Load Notion data (from cache or fresh)
    if force_refresh or (not CACHE_FILE.exists() and not LEGACY_CACHE.exists()):
        notion_pages = fetch_all_notion_pages()
        with open(CACHE_FILE, 'w', encoding='utf-8') as f:
            json.dump(notion_pages, f, ensure_ascii=False, indent=2)
        logger.info(f"Cache saved: {CACHE_FILE}")
    else:
        cache_path = CACHE_FILE if CACHE_FILE.exists() else LEGACY_CACHE
        with open(cache_path, 'r', encoding='utf-8') as f:
            notion_pages = json.load(f)
        logger.info(f"Loaded {len(notion_pages)} entries from cache ({cache_path.name})")

    # 2) Build name → follow_up_date index from Notion
    notion_dates: dict[str, str | None] = {}
    collisions = 0

    for page in notion_pages:
        name = extract_name(page)
        if not name:
            continue
        key = normalize_name(name)
        date = extract_follow_up_date(page)

        if key in notion_dates:
            collisions += 1
        notion_dates[key] = date

    logger.info(f"Notion: {len(notion_dates)} entreprises indexées par nom")
    if collisions:
        logger.warning(f"  ({collisions} doublons Notion, dernier gardé)")

    # 3) Load CRM data
    supabase: Client = create_client(SUPABASE_URL, SUPABASE_KEY)

    logger.info("Chargement des funnel entries + companies...")
    funnel_entries = fetch_all_paginated(
        supabase,
        'crm_funnel_entries',
        'id, crm_company_id, follow_up_date',
        {'is_current': True, 'funnel_id': FUNNEL_ID},
    )
    logger.info(f"  {len(funnel_entries)} entrées funnel")

    company_ids = {fe['crm_company_id'] for fe in funnel_entries}
    companies = fetch_all_paginated(
        supabase,
        'crm_companies',
        'id, name, archived_at',
    )
    company_by_id = {
        c['id']: c for c in companies
        if c['id'] in company_ids and not c.get('archived_at')
    }
    logger.info(f"  {len(company_by_id)} entreprises actives dans le funnel")

    # 4) Compare and update crm_funnel_entries.follow_up_date
    aligned = 0
    no_match = 0
    changes: list[dict] = []
    unmatched: list[str] = []

    for fe in funnel_entries:
        company = company_by_id.get(fe['crm_company_id'])
        if not company:
            continue

        crm_name = (company.get('name') or '').strip()
        if not crm_name:
            continue

        key = normalize_name(crm_name)
        if key not in notion_dates:
            no_match += 1
            unmatched.append(crm_name)
            continue

        notion_date = notion_dates[key]
        crm_date = (fe.get('follow_up_date') or '')[:10] or None

        if notion_date == crm_date:
            aligned += 1
            continue

        changes.append({
            'name': crm_name,
            'funnel_entry_id': fe['id'],
            'crm_date': crm_date,
            'notion_date': notion_date,
        })

        if not dry_run:
            supabase.table('crm_funnel_entries').update(
                {'follow_up_date': notion_date}
            ).eq('id', fe['id']).execute()

    # 5) Report
    if changes:
        logger.info("")
        action = "À modifier" if dry_run else "Modifié"
        logger.info(f"=== {action}: {len(changes)} funnel entries ===")
        logger.info(f"  {'Entreprise':<50s}  {'CRM':>12s}  →  {'Notion':<12s}")
        logger.info("  " + "-" * 78)
        for c in changes:
            crm_val = c['crm_date'] or 'NULL'
            notion_val = c['notion_date'] or 'NULL'
            logger.info(f"  {c['name'][:48]:<50s}  {crm_val:>12s}  →  {notion_val:<12s}")

    logger.info("")
    logger.info("=" * 60)
    logger.info(f"RÉSUMÉ" + (" (DRY RUN)" if dry_run else ""))
    logger.info("=" * 60)
    logger.info(f"  Funnel entries vérifiées:  {len(funnel_entries)}")
    logger.info(f"  Déjà alignées:             {aligned}")
    logger.info(f"  Mises à jour:              {len(changes)}")
    logger.info(f"  Pas de match Notion:       {no_match}")

    if unmatched:
        logger.info("")
        logger.info(f"=== Sans correspondance Notion ({len(unmatched)}) ===")
        for name in sorted(unmatched)[:30]:
            logger.info(f"  • {name}")
        if len(unmatched) > 30:
            logger.info(f"  ... et {len(unmatched) - 30} autres")

    logger.info("")
    logger.info("Terminé.")


if __name__ == '__main__':
    main()
