"""
Test import: 1 company per funnel column to verify mapping works.
Run, verify in Supabase, then delete test data.

Usage:
    python scripts/test_import_one_per_column.py
    python scripts/test_import_one_per_column.py --cleanup
"""

import os
import sys
from dotenv import load_dotenv
from supabase import create_client

load_dotenv(os.path.join(os.path.dirname(__file__), '..', 'livequote-crm', '.env.local'))

SUPABASE_URL = os.environ['NEXT_PUBLIC_SUPABASE_URL']
SUPABASE_KEY = os.environ['SUPABASE_SERVICE_ROLE_KEY']
FUNNEL_ID = '00000000-0000-0000-0000-000000000001'
TEST_PREFIX = '[TEST-IMPORT] '

supabase = create_client(SUPABASE_URL, SUPABASE_KEY)

# Each column gets one test company
TEST_ENTRIES = [
    {'slug': 'prospection', 'name': 'Test Prospection SA'},
    {'slug': 'rdv_planifie', 'name': 'Test RDV Planifié SARL'},
    {'slug': 'demo', 'name': 'Test Démo SAS'},
    {'slug': 'test_en_cours', 'name': 'Test En Cours SA'},
    {'slug': 'nego', 'name': 'Test Négo SARL'},
    {'slug': 'a_relancer_bad_timing', 'name': 'Test Bad Timing SAS', 'follow_up_date': '2026-06-15'},
    {'slug': 'pass_decouverte', 'name': 'Test Pass Découverte SA'},
    {'slug': 'offre_avril', 'name': 'Test Offre Avril SARL'},
    {'slug': 'gagne', 'name': 'Test Validé SAS'},
    {'slug': 'perdu', 'name': 'Test Perdu SA', 'lost_at_stage': 'ko_apres_demo'},
]


def cleanup():
    """Delete all test companies and their related data."""
    companies = supabase.table('crm_companies').select('id, name').like('name', f'{TEST_PREFIX}%').execute()

    if not companies.data:
        print("No test data to clean up.")
        return

    ids = [c['id'] for c in companies.data]
    print(f"Deleting {len(ids)} test companies and related data...")

    supabase.table('crm_funnel_entries').delete().in_('crm_company_id', ids).execute()
    supabase.table('crm_entity_tags').delete().in_('entity_id', ids).execute()
    supabase.table('crm_companies').delete().in_('id', ids).execute()

    print("Cleanup done.")


def run_test():
    """Insert 1 test company per funnel column."""
    # Load funnel columns
    columns = supabase.table('crm_funnel_columns').select('id, slug').eq('funnel_id', FUNNEL_ID).execute()
    slug_to_column_id = {c['slug']: c['id'] for c in columns.data}

    print(f"Funnel columns loaded: {list(slug_to_column_id.keys())}")
    print(f"Inserting {len(TEST_ENTRIES)} test companies...\n")

    for entry in TEST_ENTRIES:
        slug = entry['slug']
        column_id = slug_to_column_id.get(slug)

        if not column_id:
            print(f"  ❌ {slug} — column not found in DB!")
            continue

        # Insert company
        company_name = TEST_PREFIX + entry['name']
        company_result = supabase.table('crm_companies').insert({
            'name': company_name,
            'lifecycle_stage': 'prospect',
        }).execute()
        company_id = company_result.data[0]['id']

        # Insert funnel entry
        funnel_data = {
            'crm_company_id': company_id,
            'stage': slug,
            'funnel_column_id': column_id,
            'funnel_id': FUNNEL_ID,
            'is_current': True,
        }
        if entry.get('follow_up_date'):
            funnel_data['follow_up_date'] = entry['follow_up_date']
        if entry.get('lost_at_stage'):
            funnel_data['lost_at_stage'] = entry['lost_at_stage']

        supabase.table('crm_funnel_entries').insert(funnel_data).execute()

        print(f"  ✅ {slug:25s} → {company_name}")

    print("\nTest import done. Check Supabase then run with --cleanup to remove.")


if __name__ == '__main__':
    if '--cleanup' in sys.argv:
        cleanup()
    else:
        run_test()
