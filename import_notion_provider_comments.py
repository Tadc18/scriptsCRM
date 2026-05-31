"""
Importe les commentaires Notion (discussion threads) de la base fournisseurs
et les associe au bon auteur CRM via email.

Cible : base "Suivi Relances LiveQuote fournisseurs" (28d1cd86-fd74-80a8-97de-000b992c7264)

Workflow :
1. Map Notion users → CRM users (par email)
2. Parcourt toutes les pages de la data_source
3. Pour chaque page, fetch les commentaires Notion (/v1/comments)
4. Matche la page → fournisseur → provider_company_id
5. Insère dans crm_comments avec author_id correct
6. Dédupliqué par external_id = comment_{notion_comment_id}

Usage :
  python3 scripts/import_notion_provider_comments.py --dry-run
  python3 scripts/import_notion_provider_comments.py
"""

import os
import argparse
import unicodedata
import re
import time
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
NOTION_DATA_SOURCE_ID = '28d1cd86-fd74-80a8-97de-000b992c7264'

SUPABASE_URL = os.environ['NEXT_PUBLIC_SUPABASE_URL']
SUPABASE_KEY = os.environ['SUPABASE_SERVICE_ROLE_KEY']


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def normalize_name(name: str) -> str:
    s = unicodedata.normalize('NFKD', name)
    s = s.encode('ascii', 'ignore').decode('ascii')
    s = re.sub(r'[^a-z0-9\s]', '', s.lower())
    s = re.sub(r'\s+', ' ', s).strip()
    return s


def fetch_with_retry(url: str, headers: dict, body: dict | None = None, method: str = 'POST', max_retries: int = 3) -> dict:
    for attempt in range(max_retries):
        if method == 'GET':
            resp = requests.get(url, headers=headers, timeout=60)
        else:
            resp = requests.post(url, headers=headers, json=body or {}, timeout=60)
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
# Main
# ---------------------------------------------------------------------------

def main() -> None:
    parser = argparse.ArgumentParser(description='Import commentaires Notion providers avec auteurs')
    parser.add_argument('--dry-run', action='store_true')
    args = parser.parse_args()

    supabase = create_client(SUPABASE_URL, SUPABASE_KEY)
    headers = {
        'Authorization': f'Bearer {NOTION_TOKEN}',
        'Notion-Version': NOTION_API_VERSION,
        'Content-Type': 'application/json',
    }

    # 1. Map Notion users → CRM users
    print("1. Building user mapping...")
    resp = requests.get('https://api.notion.com/v1/users', headers={'Authorization': f'Bearer {NOTION_TOKEN}', 'Notion-Version': NOTION_API_VERSION}, timeout=30)
    resp.raise_for_status()
    notion_users = {u['id']: u.get('person', {}).get('email', '').lower() for u in resp.json().get('results', []) if u.get('person', {}).get('email')}

    crm_resp = supabase.from_('crm_users').select('id, email').execute()
    crm_users = {u['email'].lower(): u['id'] for u in (crm_resp.data or []) if u.get('email')}

    notion_to_crm: dict[str, str] = {}
    for notion_id, email in notion_users.items():
        crm_id = crm_users.get(email)
        if crm_id:
            notion_to_crm[notion_id] = crm_id
    print(f"   {len(notion_to_crm)} mappings Notion → CRM")

    # 2. Load providers for matching
    print("2. Loading providers...")
    providers_resp = supabase.from_('crm_providers_dashboard').select('company_id, fournisseur').execute()
    providers = providers_resp.data or []
    provider_map: dict[str, int] = {}
    for p in providers:
        provider_map[normalize_name(p['fournisseur'])] = p['company_id']
    print(f"   {len(providers)} providers")

    # 3. Load existing external_ids to avoid duplicates
    print("3. Loading existing comment external_ids...")
    existing_resp = supabase.from_('crm_comments').select('external_id').not_.is_('external_id', 'null').execute()
    existing_ids = {r['external_id'] for r in (existing_resp.data or [])}
    print(f"   {len(existing_ids)} existants")

    # 4. Fetch all pages
    print("4. Fetching pages from data_source...")
    all_pages: list[dict] = []
    cursor = None
    while True:
        body: dict[str, Any] = {'page_size': 100}
        if cursor:
            body['start_cursor'] = cursor
        data = fetch_with_retry(
            f'https://api.notion.com/v1/data_sources/{NOTION_DATA_SOURCE_ID}/query',
            headers, body,
        )
        batch = data.get('results', [])
        all_pages.extend(batch)
        if not batch or not data.get('has_more') or not data.get('next_cursor'):
            break
        cursor = data['next_cursor']
    print(f"   {len(all_pages)} pages")

    # 5. For each page, fetch comments and import
    print(f"\n5. {'[DRY RUN] ' if args.dry_run else ''}Importing comments...\n")

    stats = {'pages_with_comments': 0, 'total_comments': 0, 'imported': 0, 'already_exists': 0, 'no_author': 0, 'errors': 0}

    for i, page in enumerate(all_pages):
        page_id = page['id']
        props = page.get('properties', {})
        name_arr = props.get('Fournisseur', {}).get('title', [])
        name = ''.join(t.get('plain_text', '') for t in name_arr).strip()

        if not name:
            continue

        # Match provider
        company_id = provider_map.get(normalize_name(name))
        if not company_id:
            continue

        # Fetch comments for this page
        try:
            comments_data = fetch_with_retry(
                f'https://api.notion.com/v1/comments?block_id={page_id}',
                {'Authorization': f'Bearer {NOTION_TOKEN}', 'Notion-Version': NOTION_API_VERSION},
                method='GET',
            )
        except Exception:
            continue

        page_comments = comments_data.get('results', [])
        if not page_comments:
            continue

        stats['pages_with_comments'] += 1
        stats['total_comments'] += len(page_comments)

        for comment in page_comments:
            comment_id = comment['id']
            external_id = f"comment_{comment_id}"

            if external_id in existing_ids:
                stats['already_exists'] += 1
                continue

            # Author
            notion_author_id = comment.get('created_by', {}).get('id')
            crm_author_id = notion_to_crm.get(notion_author_id) if notion_author_id else None
            if not crm_author_id:
                stats['no_author'] += 1

            # Body
            body_text = ''.join(t.get('plain_text', '') for t in comment.get('rich_text', []))
            if not body_text.strip():
                continue

            created_at = comment.get('created_time')

            if args.dry_run:
                author_email = notion_users.get(notion_author_id, '?') if notion_author_id else '?'
                if stats['imported'] < 10:
                    print(f"  [DRY] {name} | {author_email} | {body_text[:60]}")
            else:
                try:
                    supabase.from_('crm_comments').insert({
                        'provider_company_id': company_id,
                        'body': body_text.strip(),
                        'source': 'notion',
                        'external_id': external_id,
                        'author_id': crm_author_id,
                        'created_at': created_at,
                    }).execute()
                except Exception as e:
                    stats['errors'] += 1
                    if stats['errors'] <= 3:
                        print(f"  ✗ Error {name}: {e}")
                    continue

            stats['imported'] += 1
            existing_ids.add(external_id)

        if (i + 1) % 100 == 0:
            print(f"  ... {i+1}/{len(all_pages)} pages traitées, {stats['imported']} importés")

    print(f"\n{'='*50}")
    print(f"RÉSUMÉ {'(DRY RUN)' if args.dry_run else ''}")
    print(f"{'='*50}")
    print(f"  Pages avec commentaires : {stats['pages_with_comments']}")
    print(f"  Total commentaires      : {stats['total_comments']}")
    print(f"  Importés                : {stats['imported']}")
    print(f"  Déjà existants          : {stats['already_exists']}")
    print(f"  Sans auteur CRM         : {stats['no_author']}")
    print(f"  Erreurs                 : {stats['errors']}")


if __name__ == '__main__':
    main()
