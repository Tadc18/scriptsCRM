"""
Backfill lost_at_stage on crm_funnel_entries for Notion-imported companies.
Maps the original Notion "Stade de vie" to the lost_at_stage value.
Also creates and applies a tag per KO type to each company.

Run after import_notion.py.
"""
import os
import json
from dotenv import load_dotenv
from supabase import create_client

load_dotenv(os.path.join(os.path.dirname(__file__), '..', 'livequote-crm', '.env.local'))

SUPABASE_URL = os.environ['NEXT_PUBLIC_SUPABASE_URL']
SUPABASE_KEY = os.environ['SUPABASE_SERVICE_ROLE_KEY']

NOTION_STADE_TO_LOST_AT = {
    'KO 1er call': 'ko_1er_call',
    'KO après 1er RDV': 'ko_apres_rdv',
    'KO après RDV démo': 'ko_apres_demo',
    'KO après Test': 'ko_apres_test',
    'KO après Ppale': 'ko_apres_ppale',
    'no icp': 'no_icp',
}

TAG_LABELS = {
    'ko_1er_call': 'KO 1er call',
    'ko_apres_rdv': 'KO après 1er RDV',
    'ko_apres_demo': 'KO après RDV démo',
    'ko_apres_test': 'KO après Test',
    'ko_apres_ppale': 'KO après Ppale',
    'no_icp': 'No ICP',
}

TAG_COLOR = '#EF4444'

supabase = create_client(SUPABASE_URL, SUPABASE_KEY)

with open(os.path.join(os.path.dirname(__file__), 'notion_data.json'), 'r') as f:
    entries = json.load(f)

notion_id_to_lost_at = {}
for e in entries:
    props = e.get('properties', {})
    stade_prop = props.get('Stade de vie', {})
    stade = ''
    if stade_prop.get('type') == 'select' and stade_prop.get('select'):
        stade = stade_prop['select']['name']
    lost_at = NOTION_STADE_TO_LOST_AT.get(stade)
    if lost_at:
        notion_id_to_lost_at[e['id']] = lost_at

print(f"Entries to backfill: {len(notion_id_to_lost_at)}")

# Create or get tags for each KO type
lost_at_to_tag_id = {}
for lost_at_value, label in TAG_LABELS.items():
    existing = supabase.table('crm_tags').select('id').eq('label', label).execute()
    if existing.data:
        lost_at_to_tag_id[lost_at_value] = existing.data[0]['id']
    else:
        result = supabase.table('crm_tags').insert({
            'label': label,
            'color': TAG_COLOR,
            'category': 'qualification',
        }).execute()
        lost_at_to_tag_id[lost_at_value] = result.data[0]['id']
    print(f"  Tag '{label}' → {lost_at_to_tag_id[lost_at_value]}")

updated = 0
tagged = 0
batch_size = 50
notion_ids = list(notion_id_to_lost_at.keys())

for i in range(0, len(notion_ids), batch_size):
    batch = notion_ids[i:i+batch_size]
    companies = supabase.table('crm_companies').select('id, notion_id').in_('notion_id', batch).execute()

    for company in companies.data:
        lost_at = notion_id_to_lost_at.get(company['notion_id'])
        if not lost_at:
            continue

        # Update lost_at_stage
        result = supabase.table('crm_funnel_entries').update(
            {'lost_at_stage': lost_at}
        ).eq('crm_company_id', company['id']).eq('stage', 'perdu').eq('is_current', True).execute()

        if result.data:
            updated += 1

        # Apply tag
        tag_id = lost_at_to_tag_id.get(lost_at)
        if tag_id:
            try:
                supabase.table('crm_entity_tags').insert({
                    'tag_id': tag_id,
                    'entity_type': 'company',
                    'entity_id': company['id'],
                }).execute()
                tagged += 1
            except Exception as e:
                if '23505' not in str(e):
                    print(f"  Tag error: {e}")

print(f"\nUpdated lost_at_stage: {updated}")
print(f"Tags applied: {tagged}")
print("Done.")
