"""
List all unique comment authors from Notion pages.
Run this to identify who needs a CRM account.

Usage:
    python scripts/list_comment_authors.py
"""

import os
import json
import time
import requests
from collections import defaultdict
from dotenv import load_dotenv

load_dotenv(os.path.join(os.path.dirname(__file__), '..', 'livequote-crm', '.env.local'))

NOTION_TOKEN = 'ntn_f77431432846yHVCo3NpUv731XAPA5q7bTAvvusXIRB9dJ'
HEADERS = {
    'Authorization': f'Bearer {NOTION_TOKEN}',
    'Notion-Version': '2022-06-28',
}

# Known users already in CRM
KNOWN_USERS = {
    'a83a8bc6-a68d-4050-a446-36862787fd22': {'name': 'William Launay', 'email': 'william.launay@stokelp.com'},
    '5ad3f9c7-9420-4d6b-b5e7-8c274aae1415': {'name': 'Margaux Jeanjirard', 'email': 'margaux.jeanjirard@stokelp.com'},
    '2e6d872b-594c-81e1-bf0e-0002391ecd18': {'name': 'Naomi Lawrence', 'email': 'naomi.lawrence@stokelp.com'},
    'c44fd576-2df4-46bf-9559-dde54e5e7333': {'name': 'Tanguy Decottignies', 'email': 'tanguy.decottignies@stokelp.com'},
    '2f4d872b-594c-8173-89b8-00027b268bd2': {'name': 'Louis Tilquin', 'email': 'louis@grof.io'},
}

with open(os.path.join(os.path.dirname(__file__), 'notion_data.json'), 'r') as f:
    entries = json.load(f)

print(f"Scanning {len(entries)} pages for comment authors...\n")

# author_id -> {name, comment_count, sample_comments}
authors = defaultdict(lambda: {'name': '', 'notion_id': '', 'comment_count': 0, 'sample': []})

for i, entry in enumerate(entries):
    page_id = entry['id']

    resp = requests.get(
        f'https://api.notion.com/v1/comments?block_id={page_id}',
        headers=HEADERS,
        timeout=30,
    )

    if resp.status_code == 429:
        time.sleep(1)
        continue
    if resp.status_code != 200:
        continue

    comments = resp.json().get('results', [])
    for c in comments:
        author = c.get('created_by', {})
        author_id = author.get('id', '')
        author_name = author.get('name', '')
        text_parts = c.get('rich_text', [])
        text = ' '.join(p.get('plain_text', '') for p in text_parts).strip()

        if author_id:
            authors[author_id]['notion_id'] = author_id
            if author_name:
                authors[author_id]['name'] = author_name
            authors[author_id]['comment_count'] += 1
            if len(authors[author_id]['sample']) < 2 and text:
                authors[author_id]['sample'].append(text[:80])

    if (i + 1) % 100 == 0:
        print(f"  Progress: {i+1}/{len(entries)} pages scanned...")

    time.sleep(0.35)

print("\n" + "=" * 60)
print("COMMENT AUTHORS FOUND")
print("=" * 60)

known = []
unknown = []

for author_id, info in sorted(authors.items(), key=lambda x: -x[1]['comment_count']):
    if author_id in KNOWN_USERS:
        known.append((author_id, info))
    else:
        unknown.append((author_id, info))

print(f"\n✅ ALREADY IN CRM ({len(known)} users):")
for author_id, info in known:
    user = KNOWN_USERS[author_id]
    print(f"  {user['name']} ({user['email']}) → {info['comment_count']} commentaires")

print(f"\n❌ NOT IN CRM ({len(unknown)} users) — need to create accounts:")
for author_id, info in unknown:
    print(f"\n  Notion ID : {author_id}")
    print(f"  Nom Notion: {info['name'] or '(unknown)'}")
    print(f"  Commentaires: {info['comment_count']}")
    if info['sample']:
        for s in info['sample']:
            print(f"  Exemple: \"{s}\"")

print("\n" + "=" * 60)
print(f"TOTAL: {len(authors)} auteurs, {sum(a['comment_count'] for a in authors.values())} commentaires")
print("=" * 60)
