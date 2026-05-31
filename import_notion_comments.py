"""
Import Notion comments into crm_comments.

Usage:
    python scripts/import_notion_comments.py

Requires:
- Migration 021_crm_comments.sql applied
- scripts/notion_data.json present (for page IDs and company mapping)
- Notion integration has "Read comments" permission
"""

import os
import json
import time
import logging

import requests
from dotenv import load_dotenv
from supabase import create_client

load_dotenv(os.path.join(os.path.dirname(__file__), '..', 'livequote-crm', '.env.local'))

logging.basicConfig(level=logging.INFO, format='%(levelname)s: %(message)s')
logger = logging.getLogger(__name__)

NOTION_TOKEN = 'ntn_f77431432846yHVCo3NpUv731XAPA5q7bTAvvusXIRB9dJ'
SUPABASE_URL = os.environ['NEXT_PUBLIC_SUPABASE_URL']
SUPABASE_KEY = os.environ['SUPABASE_SERVICE_ROLE_KEY']

NOTION_USER_TO_EMAIL = {
    'a83a8bc6-a68d-4050-a446-36862787fd22': 'william.launay@stokelp.com',
    '5ad3f9c7-9420-4d6b-b5e7-8c274aae1415': 'margaux.jeanjirard@stokelp.com',
    '2e6d872b-594c-81e1-bf0e-0002391ecd18': 'naomi.lawrence@stokelp.com',
    'c44fd576-2df4-46bf-9559-dde54e5e7333': 'tanguy.decottignies@stokelp.com',
    '2f4d872b-594c-8173-89b8-00027b268bd2': 'louis@grof.io',
}

HEADERS = {
    'Authorization': f'Bearer {NOTION_TOKEN}',
    'Notion-Version': '2022-06-28',
}


def fetch_comments(page_id: str, retries: int = 5) -> list[dict]:
    """Fetch all comments for a Notion page with retry on timeout."""
    all_comments = []
    cursor = None

    while True:
        url = f'https://api.notion.com/v1/comments?block_id={page_id}'
        if cursor:
            url += f'&start_cursor={cursor}'

        for attempt in range(retries):
            try:
                resp = requests.get(url, headers=HEADERS, timeout=60)
                break
            except requests.exceptions.Timeout:
                wait = 2 ** attempt
                logger.warning(f"  Timeout page {page_id}, retry {attempt+1}/{retries} in {wait}s...")
                time.sleep(wait)
        else:
            logger.error(f"  Skipping page {page_id} after {retries} timeouts")
            return all_comments

        if resp.status_code == 429:
            time.sleep(2)
            continue
        if resp.status_code != 200:
            return all_comments

        data = resp.json()
        all_comments.extend(data.get('results', []))

        if not data.get('has_more'):
            break
        cursor = data.get('next_cursor')

    return all_comments


def main():
    supabase = create_client(SUPABASE_URL, SUPABASE_KEY)

    with open(os.path.join(os.path.dirname(__file__), 'notion_data.json'), 'r') as f:
        entries = json.load(f)

    logger.info(f"Loaded {len(entries)} entries from notion_data.json")

    # Build notion_page_id -> company mapping
    # First get all companies with notion_id
    all_companies = []
    offset = 0
    while True:
        batch = supabase.table('crm_companies').select('id, notion_id').not_.is_('notion_id', 'null').range(offset, offset + 999).execute()
        all_companies.extend(batch.data)
        if len(batch.data) < 1000:
            break
        offset += 1000

    notion_to_company = {c['notion_id']: c['id'] for c in all_companies}
    logger.info(f"Companies with notion_id: {len(notion_to_company)}")

    # Build email -> crm_user_id mapping
    users = supabase.table('crm_users').select('id, email').execute()
    email_to_user_id = {u['email']: u['id'] for u in users.data}

    notion_to_user_id = {}
    for notion_uid, email in NOTION_USER_TO_EMAIL.items():
        crm_uid = email_to_user_id.get(email)
        if crm_uid:
            notion_to_user_id[notion_uid] = crm_uid

    logger.info(f"User mapping: {len(notion_to_user_id)} users")

    # Load already-imported external_ids to skip duplicates (safe re-run)
    already_imported = set()
    offset = 0
    while True:
        batch = supabase.table('crm_comments').select('external_id').not_.is_('external_id', 'null').range(offset, offset + 999).execute()
        for row in batch.data:
            already_imported.add(row['external_id'])
        if len(batch.data) < 1000:
            break
        offset += 1000
    logger.info(f"Already imported: {len(already_imported)} comments (will skip)")

    # Process each page
    total_comments = 0
    total_imported = 0
    total_skipped = 0
    pages_with_comments = 0
    errors = 0

    for i, entry in enumerate(entries):
        page_id = entry['id']
        company_id = notion_to_company.get(page_id)
        if not company_id:
            continue

        comments = fetch_comments(page_id)
        if not comments:
            continue

        pages_with_comments += 1
        total_comments += len(comments)

        for comment in comments:
            text_parts = comment.get('rich_text', [])
            body = ' '.join(p.get('plain_text', '') for p in text_parts).strip()
            if not body:
                continue

            comment_id = comment.get('id', '')
            author_notion_id = comment.get('created_by', {}).get('id', '')
            author_crm_id = notion_to_user_id.get(author_notion_id)
            created_at = comment.get('created_time', '')

            # Skip already imported
            if comment_id in already_imported:
                total_skipped += 1
                continue

            try:
                supabase.table('crm_comments').insert({
                    'crm_company_id': company_id,
                    'author_id': author_crm_id,
                    'body': body,
                    'source': 'notion',
                    'external_id': comment_id,
                    'created_at': created_at,
                }).execute()
                total_imported += 1
                already_imported.add(comment_id)
            except Exception as e:
                if 'duplicate' in str(e).lower() or '23505' in str(e):
                    total_skipped += 1
                else:
                    errors += 1
                    if errors <= 5:
                        logger.error(f"Error: {e}")

        if (i + 1) % 50 == 0:
            logger.info(f"  Progress: {i+1}/{len(entries)} pages, {total_imported} comments imported")

        # Rate limit: Notion API allows ~3 req/sec
        time.sleep(0.35)

    logger.info("\n" + "=" * 50)
    logger.info("IMPORT COMMENTS COMPLETE")
    logger.info("=" * 50)
    logger.info(f"  Pages with comments: {pages_with_comments}")
    logger.info(f"  Total comments found: {total_comments}")
    logger.info(f"  Imported: {total_imported}")
    logger.info(f"  Skipped (already existed): {total_skipped}")
    logger.info(f"  Errors: {errors}")


if __name__ == '__main__':
    main()
