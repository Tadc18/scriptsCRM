"""
Step 1: Fetch all Notion entries and save to notion_data.json
Run this first, then run import_notion.py
"""
import os
import json
import requests
from dotenv import load_dotenv

load_dotenv(os.path.join(os.path.dirname(__file__), '..', 'livequote-crm', '.env.local'))

NOTION_TOKEN = 'ntn_f77431432846yHVCo3NpUv731XAPA5q7bTAvvusXIRB9dJ'
NOTION_API_VERSION = '2025-09-03'
DATA_SOURCE_ID = '1f91cd86-fd74-80cd-a69d-000b3c3d6244'
OUTPUT_FILE = os.path.join(os.path.dirname(__file__), 'notion_data.json')

headers = {
    'Authorization': f'Bearer {NOTION_TOKEN}',
    'Notion-Version': NOTION_API_VERSION,
    'Content-Type': 'application/json',
}

all_entries = []
cursor = None
page = 1

print("Fetching Notion entries...")

while True:
    body = {'filter': {'value': 'page', 'property': 'object'}, 'page_size': 100}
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

    batch = [
        r for r in data.get('results', [])
        if r.get('parent', {}).get('data_source_id') == DATA_SOURCE_ID
    ]
    all_entries.extend(batch)
    print(f"  Page {page}: +{len(batch)} entries (total: {len(all_entries)})")

    if not data.get('has_more') or not data.get('next_cursor'):
        break
    cursor = data['next_cursor']
    page += 1

with open(OUTPUT_FILE, 'w', encoding='utf-8') as f:
    json.dump(all_entries, f, ensure_ascii=False, indent=2)

print(f"\nSaved {len(all_entries)} entries to {OUTPUT_FILE}")
