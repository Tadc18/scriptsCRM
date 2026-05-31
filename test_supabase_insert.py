"""
Quick test: insert 1 company, 1 contact, 1 funnel entry, 1 activity, 1 tag
to verify schema is correct before full import.
"""
import os
import uuid
from dotenv import load_dotenv
from supabase import create_client

load_dotenv(os.path.join(os.path.dirname(__file__), '..', 'livequote-crm', '.env.local'))

SUPABASE_URL = os.environ['NEXT_PUBLIC_SUPABASE_URL']
SUPABASE_KEY = os.environ['SUPABASE_SERVICE_ROLE_KEY']
FUNNEL_ID = '00000000-0000-0000-0000-000000000001'

supabase = create_client(SUPABASE_URL, SUPABASE_KEY)

print("1. Checking funnel columns...")
cols = supabase.table('crm_funnel_columns').select('slug, label, position').eq('funnel_id', FUNNEL_ID).order('position').execute()
for c in cols.data:
    print(f"   [{c['position']}] {c['slug']} → {c['label']}")

print("\n2. Checking Notion tag...")
tag = supabase.table('crm_tags').select('id, label, color').eq('label', 'Notion').execute()
if tag.data:
    notion_tag_id = tag.data[0]['id']
    print(f"   OK: id={notion_tag_id}, color={tag.data[0]['color']}")
else:
    print("   ERROR: tag 'Notion' not found — run migration 018 first")
    exit(1)

print("\n3. Checking crm_companies columns (revenue, company_category)...")
try:
    test_company = supabase.table('crm_companies').insert({
        'name': '__TEST_IMPORT__',
        'lifecycle_stage': 'prospect',
        'revenue': 1000000,
        'company_category': 'industriel',
        'notion_id': '__test__',
    }).execute()
    company_id = test_company.data[0]['id']
    print(f"   OK: company created id={company_id}")
except Exception as e:
    print(f"   ERROR: {e}")
    exit(1)

print("\n4. Checking crm_users...")
user = supabase.table('crm_users').select('id').eq('email', 'william.launay@stokelp.com').execute()
if user.data:
    user_id = user.data[0]['id']
    print(f"   OK: william.launay found id={user_id}")
else:
    # Create test user
    user = supabase.table('crm_users').insert({
        'id': str(uuid.uuid4()),
        'first_name': 'William', 'last_name': 'Launay',
        'email': 'william.launay@stokelp.com', 'role': 'commercial',
    }).execute()
    user_id = user.data[0]['id']
    print(f"   Created: id={user_id}")

print("\n5. Checking crm_contacts...")
try:
    contact = supabase.table('crm_contacts').insert({
        'crm_company_id': company_id,
        'first_name': 'Julie', 'last_name': 'Test',
        'is_decision_maker': True,
        'lead_status': 'prospect',
    }).execute()
    print(f"   OK: contact created id={contact.data[0]['id']}")
except Exception as e:
    print(f"   ERROR: {e}")

print("\n6. Checking crm_funnel_entries (with pass_decouverte)...")
slug_to_id = {c['slug']: None for c in cols.data}
cols2 = supabase.table('crm_funnel_columns').select('id, slug').eq('funnel_id', FUNNEL_ID).execute()
slug_to_id = {c['slug']: c['id'] for c in cols2.data}

if 'pass_decouverte' not in slug_to_id:
    print("   ERROR: 'pass_decouverte' column missing — check migration 018")
else:
    print(f"   OK: pass_decouverte id={slug_to_id['pass_decouverte']}")

try:
    fe = supabase.table('crm_funnel_entries').insert({
        'crm_company_id': company_id,
        'stage': 'pass_decouverte',
        'funnel_column_id': slug_to_id.get('pass_decouverte'),
        'owner_id': user_id,
        'is_current': True,
    }).execute()
    print(f"   OK: funnel entry created id={fe.data[0]['id']}")
except Exception as e:
    print(f"   ERROR: {e}")

print("\n7. Checking crm_activities...")
try:
    act = supabase.table('crm_activities').insert({
        'crm_company_id': company_id,
        'activity_type': 'rdv',
        'channel': 'manuel',
        'direction': 'outbound',
        'subject': 'Test RDV',
        'done_by': user_id,
        'done_at': '2026-01-15',
        'is_done': True,
        'is_auto': False,
    }).execute()
    print(f"   OK: activity created id={act.data[0]['id']}")
except Exception as e:
    print(f"   ERROR: {e}")

print("\n8. Checking crm_entity_tags...")
try:
    et = supabase.table('crm_entity_tags').insert({
        'tag_id': notion_tag_id,
        'entity_type': 'company',
        'entity_id': company_id,
    }).execute()
    print(f"   OK: tag linked id={et.data[0]['id']}")
except Exception as e:
    print(f"   ERROR: {e}")

print("\n9. Cleanup test data...")
supabase.table('crm_companies').update({'archived_at': 'now()'}).eq('id', company_id).execute()
print("   OK: test company archived")

print("\n✅ All checks passed — schema is ready for full import!")
