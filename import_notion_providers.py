"""
Import/sync fournisseurs depuis la base Notion vers crm_providers_dashboard.

Mapping Notion → CRM :
  - "Contacté" (checkbox)                         → contacted_today / contacted_at
  - "Ne plus contacter pour le moment" (checkbox) → snoozed / snooze_until (+30j si transition)
  - "A cacher" (checkbox)                         → hidden
  - Commentaires (rich_text)                      → crm_comments (source='notion')

Matching : par nom (normalisé) entre Notion et crm_providers_dashboard.fournisseur

Idempotent : peut être relancé plusieurs fois.
  - Les statuts sont synchronisés dans les deux sens (coché ET décoché)
  - snooze_until n'est renseigné qu'à la transition False → True
  - Les commentaires sont dédupliqués via external_id, mis à jour si changés

Usage :
  python scripts/import_notion_providers.py
  python scripts/import_notion_providers.py --dry-run
  python scripts/import_notion_providers.py --from-file notion_providers.json
"""

import os
import sys
import json
import time
import unicodedata
import re
import argparse
from datetime import datetime, timedelta, timezone
from typing import Any

import requests
from dotenv import load_dotenv
from supabase import create_client

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

load_dotenv(os.path.join(os.path.dirname(__file__), '..', 'livequote-crm', '.env.local'))

NOTION_TOKEN = os.environ.get('NOTION_TOKEN', 'ntn_f77431432846yHVCo3NpUv731XAPA5q7bTAvvusXIRB9dJ')
NOTION_API_VERSION = '2025-09-03'
NOTION_DATA_SOURCE_ID = os.environ.get('NOTION_PROVIDERS_DS_ID', '28d1cd86-fd74-80a8-97de-000b992c7264')

SUPABASE_URL = os.environ['NEXT_PUBLIC_SUPABASE_URL']
SUPABASE_KEY = os.environ['SUPABASE_SERVICE_ROLE_KEY']

SNOOZE_DEFAULT_DAYS = 30


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def normalize_name(name: str) -> str:
    """Normalise un nom pour matching : minuscules, sans accents, espaces uniques."""
    s = unicodedata.normalize('NFKD', name)
    s = s.encode('ascii', 'ignore').decode('ascii')
    s = re.sub(r'[^a-z0-9\s]', '', s.lower())
    s = re.sub(r'\s+', ' ', s).strip()
    return s


def fetch_with_retry(url: str, headers: dict, body: dict, max_retries: int = 3) -> dict:
    """Fetch avec retry et backoff pour gérer les rate limits."""
    for attempt in range(max_retries):
        resp = requests.post(url, headers=headers, json=body, timeout=60)
        if resp.status_code == 429:
            wait = int(resp.headers.get('Retry-After', 2 ** attempt))
            print(f"    Rate limited, waiting {wait}s...")
            time.sleep(wait)
            continue
        if resp.status_code >= 500:
            time.sleep(2 ** attempt)
            continue
        resp.raise_for_status()
        return resp.json()
    resp.raise_for_status()
    return {}


# ---------------------------------------------------------------------------
# Notion API
# ---------------------------------------------------------------------------

def fetch_notion_database() -> list[dict[str, Any]]:
    """Fetch toutes les pages via /v1/data_sources/{id}/query."""
    headers = {
        'Authorization': f'Bearer {NOTION_TOKEN}',
        'Notion-Version': NOTION_API_VERSION,
        'Content-Type': 'application/json',
    }

    all_pages: list[dict[str, Any]] = []
    cursor: str | None = None
    page_num = 1

    print(f"Fetching Notion data_source {NOTION_DATA_SOURCE_ID}...")

    while True:
        body: dict[str, Any] = {'page_size': 100}
        if cursor:
            body['start_cursor'] = cursor

        data = fetch_with_retry(
            f'https://api.notion.com/v1/data_sources/{NOTION_DATA_SOURCE_ID}/query',
            headers,
            body,
        )

        batch = data.get('results', [])
        all_pages.extend(batch)
        print(f"  Page {page_num}: +{len(batch)} (total: {len(all_pages)})")

        if not batch or not data.get('has_more') or not data.get('next_cursor'):
            break
        cursor = data['next_cursor']
        page_num += 1

    return all_pages


# ---------------------------------------------------------------------------
# Extractors
# ---------------------------------------------------------------------------

def extract_title(props: dict, key: str) -> str:
    """Extrait le texte d'une propriété title."""
    prop = props.get(key, {})
    title_arr = prop.get('title', [])
    if not title_arr:
        return ''
    return ''.join(t.get('plain_text', '') for t in title_arr).strip()


def extract_rich_text(props: dict, key: str) -> str:
    """Extrait le texte d'une propriété rich_text."""
    prop = props.get(key, {})
    rt_arr = prop.get('rich_text', [])
    if not rt_arr:
        return ''
    return ''.join(t.get('plain_text', '') for t in rt_arr).strip()


def extract_checkbox(props: dict, key: str) -> bool:
    """Extrait la valeur d'une propriété checkbox."""
    prop = props.get(key, {})
    return prop.get('checkbox', False)


def find_property_by_partial_name(props: dict, partial: str) -> str | None:
    """Trouve une propriété par match partiel insensible à la casse."""
    partial_lower = partial.lower()
    for key in props:
        if partial_lower in key.lower():
            return key
    return None


def extract_page_data(page: dict) -> dict[str, Any] | None:
    """Extrait les données pertinentes d'une page Notion.

    Propriétés exactes de la base "Suivi Relances LiveQuote fournisseurs" :
      - "Fournisseur" (title) → nom
      - "Contacté" (checkbox)
      - "Ne plus contacter pour le moment" (checkbox) → snoozed
      - "A cacher" (checkbox) → hidden
      - "Commentaires" (rich_text)
    """
    props = page.get('properties', {})

    # Nom = propriété "Fournisseur" (title)
    name = extract_title(props, 'Fournisseur')
    if not name:
        for key, val in props.items():
            if val.get('type') == 'title':
                name = extract_title(props, key)
                break

    if not name:
        return None

    contacte = extract_checkbox(props, 'Contacté')
    snoozed = extract_checkbox(props, 'Ne plus contacter pour le moment')
    hidden = extract_checkbox(props, 'A cacher')
    comments = extract_rich_text(props, 'Commentaires')

    return {
        'notion_page_id': page['id'],
        'name': name,
        'contacted': contacte,
        'snoozed': snoozed,
        'hidden': hidden,
        'comments': comments,
    }


# ---------------------------------------------------------------------------
# Supabase sync
# ---------------------------------------------------------------------------

def sync_to_supabase(pages_data: list[dict[str, Any]], dry_run: bool = False) -> dict[str, int]:
    """Synchronise les données Notion vers crm_providers_dashboard."""
    supabase = create_client(SUPABASE_URL, SUPABASE_KEY)
    now = datetime.now(timezone.utc).isoformat()
    snooze_until = (datetime.now(timezone.utc) + timedelta(days=SNOOZE_DEFAULT_DAYS)).isoformat()

    stats = {
        'matched': 0, 'updated': 0, 'comments_added': 0, 'comments_updated': 0,
        'not_found': 0, 'errors': 0,
        'notion_contacted': 0, 'notion_snoozed': 0, 'notion_hidden': 0, 'notion_non_contacte': 0,
        'will_set_contacted': 0, 'will_set_snoozed': 0, 'will_set_hidden': 0,
        'will_unset_contacted': 0, 'will_unset_snoozed': 0, 'will_unset_hidden': 0,
    }

    # Charger tous les providers avec leur état actuel
    providers_resp = supabase.from_('crm_providers_dashboard').select(
        'company_id, fournisseur, contacted_today, snoozed, snooze_until, hidden'
    ).execute()
    providers = providers_resp.data or []

    # Index par nom normalisé — détecter doublons
    provider_map: dict[str, dict[str, Any]] = {}
    for p in providers:
        key = normalize_name(p['fournisseur'])
        if key in provider_map:
            print(f"  ⚠ Doublon nom normalisé : '{p['fournisseur']}' (company_id={p['company_id']}, existant={provider_map[key]['company_id']})")
        provider_map[key] = p

    print(f"\n{len(providers)} fournisseurs en base, {len(pages_data)} pages Notion à traiter\n")

    for entry in pages_data:
        name = entry['name']
        name_key = normalize_name(name)

        provider = provider_map.get(name_key)
        if not provider:
            stats['not_found'] += 1
            continue

        company_id = provider['company_id']
        stats['matched'] += 1

        # Comptage des statuts Notion
        if entry['contacted']:
            stats['notion_contacted'] += 1
        if entry['snoozed']:
            stats['notion_snoozed'] += 1
        if entry['hidden']:
            stats['notion_hidden'] += 1
        if not entry['contacted'] and not entry['snoozed'] and not entry['hidden']:
            stats['notion_non_contacte'] += 1

        # Synchroniser les 3 flags dans les deux sens
        updates: dict[str, Any] = {}

        # contacted_today : sync bidirectionnelle
        if entry['contacted'] and not provider['contacted_today']:
            updates['contacted_today'] = True
            updates['contacted_at'] = now
            stats['will_set_contacted'] += 1
        elif not entry['contacted'] and provider['contacted_today']:
            updates['contacted_today'] = False
            updates['contacted_at'] = None
            stats['will_unset_contacted'] += 1

        # hidden : sync bidirectionnelle
        if entry['hidden'] and not provider['hidden']:
            updates['hidden'] = True
            stats['will_set_hidden'] += 1
        elif not entry['hidden'] and provider['hidden']:
            updates['hidden'] = False
            stats['will_unset_hidden'] += 1

        # snoozed : only set snooze_until on transition False → True
        if entry['snoozed'] and not provider['snoozed']:
            updates['snoozed'] = True
            updates['snooze_until'] = snooze_until
            stats['will_set_snoozed'] += 1
        elif not entry['snoozed'] and provider['snoozed']:
            updates['snoozed'] = False
            updates['snooze_until'] = None
            stats['will_unset_snoozed'] += 1

        if updates:
            try:
                if dry_run:
                    print(f"  [DRY] Update {name}: {updates}")
                else:
                    supabase.from_('crm_providers_dashboard').update(updates).eq('company_id', company_id).execute()
                    print(f"  ✓ {name}: {list(updates.keys())}")
                stats['updated'] += 1
            except Exception as e:
                print(f"  ✗ Erreur update {name}: {e}")
                stats['errors'] += 1

        # Commentaires — dédupliqué par external_id, mis à jour si contenu changé
        if entry['comments']:
            external_id = f"notion_{entry['notion_page_id']}"

            try:
                existing = supabase.from_('crm_comments').select('id, body').eq('external_id', external_id).execute()

                if existing.data and len(existing.data) > 0:
                    if existing.data[0]['body'] != entry['comments']:
                        if not dry_run:
                            supabase.from_('crm_comments').update({
                                'body': entry['comments'],
                            }).eq('external_id', external_id).execute()
                        stats['comments_updated'] += 1
                else:
                    if dry_run:
                        print(f"  [DRY] Comment {name}: {entry['comments'][:60]}...")
                    else:
                        supabase.from_('crm_comments').insert({
                            'provider_company_id': company_id,
                            'body': entry['comments'],
                            'source': 'notion',
                            'external_id': external_id,
                        }).execute()
                    stats['comments_added'] += 1
            except Exception as e:
                print(f"  ✗ Erreur comment {name}: {e}")
                stats['errors'] += 1

    return stats


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main() -> None:
    parser = argparse.ArgumentParser(description='Import fournisseurs depuis Notion')
    parser.add_argument('--dry-run', action='store_true', help='Affiche les changements sans les appliquer')
    parser.add_argument('--from-file', type=str, help='Charger depuis un fichier JSON au lieu de l\'API Notion')
    args = parser.parse_args()

    if args.from_file:
        print(f"Loading from file: {args.from_file}")
        with open(args.from_file, encoding='utf-8') as f:
            raw_pages = json.load(f)
    else:
        raw_pages = fetch_notion_database()

    pages_data: list[dict[str, Any]] = []
    for page in raw_pages:
        extracted = extract_page_data(page)
        if extracted:
            pages_data.append(extracted)

    print(f"\n{len(pages_data)} pages avec un nom extrait sur {len(raw_pages)} total")

    if not pages_data:
        print("Rien à importer.")
        return

    # Debug : afficher les propriétés de la 1ère page
    if raw_pages:
        props = raw_pages[0].get('properties', {})
        print("\nPropriétés détectées :")
        for key in sorted(props.keys()):
            print(f"  - {key} ({props[key].get('type', '?')})")

    print(f"\n{'[DRY RUN] ' if args.dry_run else ''}Synchronisation...\n")
    stats = sync_to_supabase(pages_data, dry_run=args.dry_run)

    print(f"\n{'='*50}")
    print(f"RÉSUMÉ {'(DRY RUN)' if args.dry_run else ''}")
    print(f"{'='*50}")
    print(f"\n  --- Notion (source) ---")
    print(f"  Contactés          : {stats['notion_contacted']}")
    print(f"  Snoozés            : {stats['notion_snoozed']}")
    print(f"  Cachés             : {stats['notion_hidden']}")
    print(f"  Non contactés      : {stats['notion_non_contacte']}")
    print(f"\n  --- Matching ---")
    print(f"  Matchés            : {stats['matched']}")
    print(f"  Non trouvés        : {stats['not_found']}")
    print(f"\n  --- Changements ---")
    print(f"  Mis à jour         : {stats['updated']}")
    print(f"  → Contacté         : +{stats['will_set_contacted']} / -{stats['will_unset_contacted']}")
    print(f"  → Snoozé           : +{stats['will_set_snoozed']} / -{stats['will_unset_snoozed']}")
    print(f"  → Caché            : +{stats['will_set_hidden']} / -{stats['will_unset_hidden']}")
    print(f"\n  --- Commentaires ---")
    print(f"  Ajoutés            : {stats['comments_added']}")
    print(f"  Mis à jour         : {stats['comments_updated']}")
    print(f"\n  Erreurs            : {stats['errors']}")


if __name__ == '__main__':
    main()
