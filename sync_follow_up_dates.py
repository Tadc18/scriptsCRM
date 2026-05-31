"""
Aligne `crm_funnel_entries.follow_up_date` sur la date Notion `A relancer le`
pour toutes les entreprises du funnel principal.

Le matching se fait par **nom d'entreprise** (normalisé : minuscules, sans
accents, espaces collapsés). Les noms du CRM proviennent de Notion donc ils
sont identiques.

Pour chaque carte du funnel `00000000-0000-0000-0000-000000000001` (is_current=True) :
  - Cherche dans Notion l'entrée avec le même nom
  - Lit la valeur Notion `A relancer le`
  - Si différente de la valeur CRM → met à jour `crm_funnel_entries.follow_up_date`
    et `crm_companies.to_follow_up_at` pour rester cohérent.

Usage :
    pip install requests supabase python-dotenv
    python3 scripts/sync_follow_up_dates.py [--dry-run] [--force-refresh]

Flags :
    --dry-run        Affiche les changements sans écrire en base
    --force-refresh  Re-fetche depuis Notion même si notion_data.json existe
"""

import os
import re
import sys
import json
import time
import logging
import unicodedata

import requests
from dotenv import load_dotenv
from supabase import create_client, Client

load_dotenv(os.path.join(os.path.dirname(__file__), '..', 'livequote-crm', '.env.local'))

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

NOTION_TOKEN = os.environ.get('NOTION_TOKEN', 'ntn_f77431432846yHVCo3NpUv731XAPA5q7bTAvvusXIRB9dJ')
NOTION_API_VERSION = '2025-09-03'
DATA_SOURCE_ID = '1f91cd86-fd74-80cd-a69d-000b3c3d6244'
FUNNEL_ID = '00000000-0000-0000-0000-000000000001'

SUPABASE_URL = os.environ['NEXT_PUBLIC_SUPABASE_URL']
SUPABASE_KEY = os.environ['SUPABASE_SERVICE_ROLE_KEY']

CACHE_FILE = os.path.join(os.path.dirname(__file__), 'notion_data.json')


# ============================================================
# NOTION HELPERS
# ============================================================


def fetch_all_notion_entries() -> list[dict]:
    """Fetch all pages from the Notion BDD prospection data source."""
    headers = {
        'Authorization': f'Bearer {NOTION_TOKEN}',
        'Notion-Version': NOTION_API_VERSION,
        'Content-Type': 'application/json',
    }
    all_entries = []
    cursor = None
    page = 1

    logger.info("Fetching Notion entries from API...")
    while True:
        body = {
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

        for p in data.get('results', []):
            if p.get('parent', {}).get('data_source_id') == DATA_SOURCE_ID:
                all_entries.append(p)

        if not data.get('has_more') or not data.get('next_cursor'):
            break
        cursor = data['next_cursor']
        page += 1
        time.sleep(0.35)

    logger.info(f"Fetched {len(all_entries)} entries from Notion")
    return all_entries


def extract_follow_up_date(notion_entry: dict) -> str | None:
    """Return Notion 'A relancer le' as YYYY-MM-DD or None."""
    prop = notion_entry.get('properties', {}).get('A relancer le', {})
    if prop.get('type') != 'date':
        return None
    date_obj = prop.get('date')
    if not date_obj:
        return None
    start = date_obj.get('start')
    if not start:
        return None
    return start[:10]


def extract_notion_name(notion_entry: dict) -> str:
    """Return the Notion 'Nom' title as a plain string."""
    title = notion_entry.get('properties', {}).get('Nom', {}).get('title', [])
    if not title:
        return ''
    return title[0].get('plain_text', '').strip()


def normalize_name(name: str) -> str:
    """Normalize a company name for fuzzy matching.

    - Lowercase
    - Strip accents/diacritics
    - Collapse whitespace
    """
    if not name:
        return ''
    normalized = name.lower().strip()
    normalized = ''.join(
        c for c in unicodedata.normalize('NFD', normalized)
        if unicodedata.category(c) != 'Mn'
    )
    normalized = re.sub(r'\s+', ' ', normalized)
    return normalized


def fetch_all_paginated(supabase: Client, table: str, select: str, filters: dict | None = None) -> list[dict]:
    """Fetch all rows of a table with pagination."""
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
        logger.info("=== DRY RUN — no writes ===")

    # 1) Load Notion entries (cache or refresh)
    if force_refresh or not os.path.exists(CACHE_FILE):
        entries = fetch_all_notion_entries()
        with open(CACHE_FILE, 'w', encoding='utf-8') as f:
            json.dump(entries, f, ensure_ascii=False, indent=2)
        logger.info(f"Saved {len(entries)} entries to {CACHE_FILE}")
    else:
        with open(CACHE_FILE, 'r', encoding='utf-8') as f:
            entries = json.load(f)
        logger.info(f"Loaded {len(entries)} entries from cache")

    # Build a name-indexed lookup of Notion entries.
    # If multiple Notion entries share the same name, keep the most-recently-edited one.
    notion_by_name: dict[str, dict] = {}
    notion_collisions: dict[str, int] = {}
    for e in entries:
        name = extract_notion_name(e)
        if not name:
            continue
        key = normalize_name(name)
        existing = notion_by_name.get(key)
        if existing is None:
            notion_by_name[key] = e
            continue
        # Collision: keep the most recent one
        notion_collisions[key] = notion_collisions.get(key, 1) + 1
        if (e.get('last_edited_time') or '') > (existing.get('last_edited_time') or ''):
            notion_by_name[key] = e

    logger.info(f"Notion entries indexed by name: {len(notion_by_name)}")
    if notion_collisions:
        logger.warning(f"Notion name collisions (kept most recent): {len(notion_collisions)}")
        for key, count in list(notion_collisions.items())[:5]:
            logger.warning(f"  '{key}' appears {count} times in Notion")

    # 2) Connect Supabase + load CRM data
    supabase: Client = create_client(SUPABASE_URL, SUPABASE_KEY)

    logger.info("Loading CRM companies...")
    companies = fetch_all_paginated(
        supabase,
        'crm_companies',
        'id, name, notion_id, to_follow_up_at, archived_at',
    )
    company_by_id = {c['id']: c for c in companies if not c.get('archived_at')}
    logger.info(f"  Active companies loaded: {len(company_by_id)}")

    logger.info(f"Loading current funnel entries for funnel {FUNNEL_ID}...")
    funnel_entries = fetch_all_paginated(
        supabase,
        'crm_funnel_entries',
        'id, crm_company_id, follow_up_date, original_follow_up_date',
        {'is_current': True, 'funnel_id': FUNNEL_ID},
    )
    logger.info(f"  Funnel entries loaded: {len(funnel_entries)}")

    # 3) Walk each funnel entry, compare follow_up_date with Notion (matched BY NAME)
    stats = {
        'checked': 0,
        'no_company': 0,
        'empty_name': 0,
        'no_notion_match': 0,
        'aligned': 0,
        'updated': 0,
        'set_to_null': 0,
        'set_from_null': 0,
    }
    changes: list[dict] = []
    unmatched: list[str] = []

    for fe in funnel_entries:
        stats['checked'] += 1
        company = company_by_id.get(fe['crm_company_id'])
        if not company:
            stats['no_company'] += 1
            continue

        crm_name = (company.get('name') or '').strip()
        if not crm_name:
            stats['empty_name'] += 1
            continue

        # Match by NAME (Notion is the source of truth for company names)
        key = normalize_name(crm_name)
        notion_entry = notion_by_name.get(key)
        if not notion_entry:
            stats['no_notion_match'] += 1
            unmatched.append(crm_name)
            continue

        notion_date = extract_follow_up_date(notion_entry)
        crm_date = (fe.get('follow_up_date') or '')[:10] or None

        if notion_date == crm_date:
            stats['aligned'] += 1
            continue

        # Categorize the change
        if notion_date is None:
            stats['set_to_null'] += 1
            kind = 'CLEAR'
        elif crm_date is None:
            stats['set_from_null'] += 1
            kind = 'FILL'
        else:
            stats['updated'] += 1
            kind = 'UPDATE'

        changes.append({
            'name': company['name'],
            'company_id': company['id'],
            'funnel_id': fe['id'],
            'crm_date': crm_date,
            'notion_date': notion_date,
            'kind': kind,
        })

        # Apply the update unless we're in dry-run mode
        if not dry_run:
            supabase.table('crm_funnel_entries').update(
                {'follow_up_date': notion_date}
            ).eq('id', fe['id']).execute()
            supabase.table('crm_companies').update(
                {'to_follow_up_at': notion_date}
            ).eq('id', company['id']).execute()

    # 4) Detailed list of changes (full list in dry-run, otherwise capped to 50)
    if changes:
        logger.info("")
        action = "Would change" if dry_run else "Changed"
        logger.info(f"=== {action} {len(changes)} entries ===")

        # Group by kind for easier scanning
        by_kind: dict[str, list[dict]] = {'UPDATE': [], 'FILL': [], 'CLEAR': []}
        for c in changes:
            by_kind[c['kind']].append(c)

        kind_label = {
            'UPDATE': 'CRM date → Notion date',
            'FILL': 'NULL → Notion date',
            'CLEAR': 'CRM date → NULL',
        }

        # In real runs, cap output to 50 to avoid log spam — dry-run shows everything
        max_per_kind = None if dry_run else 50

        for kind in ('UPDATE', 'FILL', 'CLEAR'):
            items = by_kind[kind]
            if not items:
                continue
            logger.info("")
            logger.info(f"-- {kind} ({len(items)}) — {kind_label[kind]} --")
            shown = items if max_per_kind is None else items[:max_per_kind]
            for c in shown:
                crm = c['crm_date'] if c['crm_date'] is not None else 'NULL'
                notion = c['notion_date'] if c['notion_date'] is not None else 'NULL'
                logger.info(f"  {c['name'][:50]:50s}  CRM={crm:>10s}  →  Notion={notion}")
            if max_per_kind is not None and len(items) > max_per_kind:
                logger.info(f"  ... and {len(items) - max_per_kind} more")

    # 5) Summary
    logger.info("")
    logger.info("=" * 60)
    logger.info("FOLLOW-UP DATE SYNC COMPLETE" + (" (DRY RUN)" if dry_run else ""))
    logger.info("=" * 60)
    logger.info(f"  Checked:                  {stats['checked']}")
    logger.info(f"  Already aligned:          {stats['aligned']}")
    logger.info(f"  Updated (CRM ≠ Notion):   {stats['updated']}")
    logger.info(f"  Set from NULL → date:     {stats['set_from_null']}")
    logger.info(f"  Set from date → NULL:     {stats['set_to_null']}")
    logger.info(f"  No company match:         {stats['no_company']}")
    logger.info(f"  Empty company name:       {stats['empty_name']}")
    logger.info(f"  No Notion entry by name:  {stats['no_notion_match']}")

    # Show unmatched names so the user can investigate
    if unmatched:
        logger.info("")
        logger.info(f"=== Companies with no Notion match by name ({len(unmatched)}) ===")
        for name in unmatched[:30]:
            logger.info(f"  {name}")
        if len(unmatched) > 30:
            logger.info(f"  ... and {len(unmatched) - 30} more")

    logger.info("")
    logger.info("Done.")


if __name__ == '__main__':
    main()
