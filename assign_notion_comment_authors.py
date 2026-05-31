"""
Assigne les auteurs aux commentaires Notion dans crm_comments.

Workflow :
1. Récupère tous les users Notion avec leurs emails
2. Mappe Notion email → crm_users.id
3. Pour chaque commentaire source='notion' dans crm_comments :
   - Récupère le commentaire Notion via son external_id
   - Lit le created_by → email → crm_user_id
   - Met à jour author_id dans crm_comments

Usage :
  python3 scripts/assign_notion_comment_authors.py --dry-run
  python3 scripts/assign_notion_comment_authors.py
"""

import os
import argparse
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
# Build user mappings
# ---------------------------------------------------------------------------

def build_notion_user_map() -> dict[str, str]:
    """Fetch Notion users → dict[notion_user_id → email]."""
    headers = {
        'Authorization': f'Bearer {NOTION_TOKEN}',
        'Notion-Version': NOTION_API_VERSION,
    }
    resp = requests.get('https://api.notion.com/v1/users', headers=headers, timeout=30)
    resp.raise_for_status()

    user_map: dict[str, str] = {}
    for u in resp.json().get('results', []):
        email = u.get('person', {}).get('email')
        if email:
            user_map[u['id']] = email.lower()
    return user_map


def build_crm_user_map(supabase: Any) -> dict[str, str]:
    """Fetch CRM users → dict[email → crm_user_id]."""
    resp = supabase.from_('crm_users').select('id, email').execute()
    return {u['email'].lower(): u['id'] for u in (resp.data or []) if u.get('email')}


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main() -> None:
    parser = argparse.ArgumentParser(description='Assigne les auteurs aux commentaires Notion')
    parser.add_argument('--dry-run', action='store_true')
    args = parser.parse_args()

    supabase = create_client(SUPABASE_URL, SUPABASE_KEY)

    print("1. Fetching Notion users...")
    notion_user_map = build_notion_user_map()
    print(f"   {len(notion_user_map)} users Notion avec email")

    print("2. Fetching CRM users...")
    crm_user_map = build_crm_user_map(supabase)
    print(f"   {len(crm_user_map)} users CRM")

    # Mapping complet : notion_user_id → crm_user_id
    notion_to_crm: dict[str, str] = {}
    for notion_id, email in notion_user_map.items():
        crm_id = crm_user_map.get(email)
        if crm_id:
            notion_to_crm[notion_id] = crm_id
            print(f"   ✓ {email} → {crm_id}")
        else:
            print(f"   ✗ {email} (pas dans CRM)")

    print(f"\n   {len(notion_to_crm)} mappings Notion → CRM")

    # 3. Récupérer les commentaires Notion providers sans auteur
    print("\n3. Fetching provider comments source='notion' with author_id=null...")
    comments_resp = supabase.from_('crm_comments').select('id, external_id, author_id').eq('source', 'notion').is_('author_id', 'null').not_.is_('provider_company_id', 'null').execute()
    comments = comments_resp.data or []
    print(f"   {len(comments)} commentaires sans auteur")

    # 4. Pour chaque commentaire, aller chercher le created_by dans Notion
    headers = {
        'Authorization': f'Bearer {NOTION_TOKEN}',
        'Notion-Version': NOTION_API_VERSION,
    }

    stats = {'updated': 0, 'already_correct': 0, 'not_found': 0, 'no_mapping': 0, 'errors': 0}

    # Grouper par page (external_id = notion_{page_id})
    page_ids = set()
    comment_by_external: dict[str, dict] = {}
    for c in comments:
        comment_by_external[c['external_id']] = c
        if c['external_id'] and c['external_id'].startswith('notion_'):
            page_ids.add(c['external_id'].replace('notion_', ''))

    print(f"\n4. Fetching comments from {len(page_ids)} Notion pages...")

    # Pour les commentaires provenant du champ "Commentaires" (rich_text),
    # external_id = notion_{page_id} — on ne peut pas savoir l'auteur car c'est un champ texte.
    # Pour les vrais commentaires Notion (discussion threads), on peut.
    # On va récupérer les commentaires de chaque page qui a des external_id
    # qui correspondent à de vrais comment IDs Notion.

    # Approche : parcourir toutes les pages de la data_source et récupérer leurs comments
    print("   Fetching all pages from data_source...")
    all_pages: list[dict] = []
    cursor = None
    while True:
        body: dict[str, Any] = {'page_size': 100}
        if cursor:
            body['start_cursor'] = cursor
        resp = requests.post(
            f'https://api.notion.com/v1/data_sources/{NOTION_DATA_SOURCE_ID}/query',
            headers=headers, json=body, timeout=30,
        )
        resp.raise_for_status()
        data = resp.json()
        batch = data.get('results', [])
        all_pages.extend(batch)
        if not batch or not data.get('has_more') or not data.get('next_cursor'):
            break
        cursor = data['next_cursor']

    print(f"   {len(all_pages)} pages")

    # Pour chaque page, fetcher ses commentaires Notion
    notion_comments_by_id: dict[str, dict] = {}
    pages_with_comments = 0

    for page in all_pages:
        page_id = page['id']
        try:
            resp = requests.get(
                f'https://api.notion.com/v1/comments?block_id={page_id}',
                headers=headers, timeout=30,
            )
            if resp.status_code != 200:
                continue
            page_comments = resp.json().get('results', [])
            if page_comments:
                pages_with_comments += 1
                for nc in page_comments:
                    notion_comments_by_id[nc['id']] = nc
        except Exception:
            continue

    print(f"   {len(notion_comments_by_id)} commentaires Notion récupérés ({pages_with_comments} pages)")

    # 5. Matcher et mettre à jour
    print(f"\n5. {'[DRY RUN] ' if args.dry_run else ''}Assigning authors...\n")

    for comment in comments:
        ext_id = comment['external_id']
        if not ext_id:
            stats['not_found'] += 1
            continue

        # external_id format: "comment_{notion_comment_id}" ou direct UUID
        lookup_id = ext_id.replace('comment_', '') if ext_id.startswith('comment_') else ext_id

        notion_comment = notion_comments_by_id.get(lookup_id)
        if not notion_comment:
            stats['not_found'] += 1
            continue

        notion_author_id = notion_comment.get('created_by', {}).get('id')
        if not notion_author_id:
            stats['not_found'] += 1
            continue

        crm_user_id = notion_to_crm.get(notion_author_id)
        if not crm_user_id:
            stats['no_mapping'] += 1
            continue

        # Déjà le bon auteur ?
        if comment['author_id'] == crm_user_id:
            stats['already_correct'] += 1
            continue

        # Mettre à jour
        if args.dry_run:
            email = notion_user_map.get(notion_author_id, '?')
            print(f"  [DRY] Comment {ext_id[:20]}... → {email}")
        else:
            try:
                supabase.from_('crm_comments').update({'author_id': crm_user_id}).eq('id', comment['id']).execute()
            except Exception as e:
                print(f"  ✗ Error: {e}")
                stats['errors'] += 1
                continue

        stats['updated'] += 1

    print(f"\n{'='*50}")
    print(f"RÉSUMÉ {'(DRY RUN)' if args.dry_run else ''}")
    print(f"{'='*50}")
    print(f"  Mis à jour         : {stats['updated']}")
    print(f"  Déjà correct       : {stats['already_correct']}")
    print(f"  Pas de commentaire : {stats['not_found']}")
    print(f"  Pas de mapping     : {stats['no_mapping']}")
    print(f"  Erreurs            : {stats['errors']}")


if __name__ == '__main__':
    main()
