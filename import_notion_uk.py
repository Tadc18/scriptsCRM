import os
import time
import logging
from collections import defaultdict

import requests
from dotenv import load_dotenv
from supabase import create_client

load_dotenv(os.path.join(os.path.dirname(__file__), '..', 'livequote-crm', '.env.local'))

logging.basicConfig(level=logging.INFO, format='%(levelname)s: %(message)s')
logger = logging.getLogger(__name__)

NOTION_TOKEN = os.environ.get('NOTION_TOKEN', 'ntn_f77431432846yHVCo3NpUv731XAPA5q7bTAvvusXIRB9dJ')
NOTION_API_VERSION = '2022-06-28'
DATABASE_ID = '34c1cd86-fd74-8039-b5ce-f60d2714a5f5'

FUNNEL_ID = 'd601c806-09df-4d9c-b86c-d1a14be28a15'
FUNNEL_STAGE = 'prospection'

SUPABASE_URL = os.environ['NEXT_PUBLIC_SUPABASE_URL']
SUPABASE_KEY = os.environ['SUPABASE_SERVICE_ROLE_KEY']

HEADERS = {
    'Authorization': f'Bearer {NOTION_TOKEN}',
    'Notion-Version': NOTION_API_VERSION,
    'Content-Type': 'application/json',
}


def get_prop(props, key):
    prop = props.get(key, {})
    t = prop.get('type', '')
    if t == 'title':
        parts = prop.get('title', [])
        return parts[0].get('plain_text', '').strip() if parts else ''
    elif t == 'rich_text':
        parts = prop.get('rich_text', [])
        return ' '.join(x.get('plain_text', '') for x in parts).strip()
    elif t == 'select':
        s = prop.get('select')
        return s.get('name', '') if s else ''
    elif t == 'email':
        return prop.get('email', '') or ''
    elif t == 'phone_number':
        return prop.get('phone_number', '') or ''
    elif t == 'number':
        return prop.get('number')
    elif t == 'url':
        return prop.get('url', '') or ''
    elif t == 'date':
        d = prop.get('date')
        return d.get('start', '') if d else ''
    return None


def fetch_all_entries():
    all_entries = []
    cursor = None

    while True:
        body = {'page_size': 100}
        if cursor:
            body['start_cursor'] = cursor

        resp = requests.post(
            f'https://api.notion.com/v1/databases/{DATABASE_ID}/query',
            headers=HEADERS,
            json=body,
        )
        resp.raise_for_status()
        data = resp.json()
        all_entries.extend(data.get('results', []))

        if not data.get('has_more') or not data.get('next_cursor'):
            break
        cursor = data['next_cursor']
        time.sleep(0.35)

    return all_entries


def is_likely_name(value):
    if not value or len(value) < 2:
        return False
    if value.startswith('http') or value.startswith('+') or '@' in value:
        return False
    if any(c.isdigit() for c in value):
        return False
    return True


def main():
    supabase = create_client(SUPABASE_URL, SUPABASE_KEY)

    logger.info("Fetching Notion UK entries...")
    all_entries = fetch_all_entries()
    logger.info(f"Fetched {len(all_entries)} entries")

    valid_entries = []
    for e in all_entries:
        props = e.get('properties', {})
        prenom = get_prop(props, 'Prénom')
        entreprise = get_prop(props, 'Entreprise')
        if is_likely_name(prenom) and entreprise:
            valid_entries.append(e)

    logger.info(f"Valid entries (with name + company): {len(valid_entries)}")

    columns = supabase.table('crm_funnel_columns').select('id, slug').eq('funnel_id', FUNNEL_ID).execute()
    slug_to_column_id = {c['slug']: c['id'] for c in columns.data}
    prospection_column_id = slug_to_column_id.get(FUNNEL_STAGE)
    logger.info(f"Funnel columns: {list(slug_to_column_id.keys())}")
    if not prospection_column_id:
        logger.error("Prospection column not found in funnel EN — aborting")
        return

    tag_result = supabase.table('crm_tags').select('id').eq('label', 'Notion UK').execute()
    if not tag_result.data:
        tag_result = supabase.table('crm_tags').insert({
            'label': 'Notion UK',
            'color': '#3B82F6',
            'category': 'qualification',
        }).execute()
    notion_uk_tag_id = tag_result.data[0]['id']
    logger.info(f"Tag 'Notion UK' ID: {notion_uk_tag_id}")

    entries_by_company = defaultdict(list)
    for e in valid_entries:
        company_name = get_prop(e.get('properties', {}), 'Entreprise')
        entries_by_company[company_name].append(e)

    logger.info(f"Unique companies: {len(entries_by_company)}")

    stats = defaultdict(int)
    errors = []

    for company_name, contacts_entries in entries_by_company.items():
        try:
            first_props = contacts_entries[0].get('properties', {})

            city = get_prop(first_props, 'Ville')
            industry = get_prop(first_props, 'Activité principale') or get_prop(first_props, 'Industrie')
            employee_count = get_prop(first_props, 'Nb employés')
            follow_up_date = get_prop(first_props, 'a relancer le')

            existing = supabase.table('crm_companies').select('id').ilike('name', company_name).is_('archived_at', 'null').execute()

            if existing.data:
                company_id = existing.data[0]['id']
                stats['companies_reused'] += 1
                logger.info(f"  Reusing existing company: {company_name} ({company_id})")
            else:
                company_data = {'name': company_name, 'lifecycle_stage': 'prospect'}
                if city:
                    company_data['city'] = city
                if industry:
                    company_data['industry'] = industry

                result = supabase.table('crm_companies').insert(company_data).execute()
                company_id = result.data[0]['id']
                stats['companies_created'] += 1

                supabase.table('crm_entity_tags').insert({
                    'tag_id': notion_uk_tag_id,
                    'entity_type': 'company',
                    'entity_id': company_id,
                }).execute()

                existing_funnel = supabase.table('crm_funnel_entries').select('id').eq('crm_company_id', company_id).eq('is_current', True).execute()
                if not existing_funnel.data:
                    funnel_data = {
                        'crm_company_id': company_id,
                        'funnel_id': FUNNEL_ID,
                        'funnel_column_id': prospection_column_id,
                        'stage': FUNNEL_STAGE,
                        'is_current': True,
                    }
                    if follow_up_date:
                        funnel_data['follow_up_date'] = follow_up_date
                    supabase.table('crm_funnel_entries').insert(funnel_data).execute()
                    stats['funnel_entries'] += 1

            for entry in contacts_entries:
                props = entry.get('properties', {})
                prenom = get_prop(props, 'Prénom')
                nom = get_prop(props, 'Nom')
                email = get_prop(props, 'Email')
                phone1 = get_prop(props, 'Téléphone 1')
                phone2 = get_prop(props, 'Téléphone 2')
                linkedin = get_prop(props, 'URL LinkedIn')
                titre_exact = get_prop(props, 'Titre exact')
                poste_matche = get_prop(props, 'Poste (matché)')
                title = titre_exact or poste_matche or None

                contact_data = {
                    'crm_company_id': company_id,
                    'first_name': prenom,
                    'last_name': nom or '',
                    'lead_status': 'prospect',
                }
                if email:
                    contact_data['email'] = email
                if linkedin:
                    contact_data['linkedin_url'] = linkedin
                if title:
                    contact_data['title'] = title

                contact_result = supabase.table('crm_contacts').insert(contact_data).execute()
                contact_id = contact_result.data[0]['id']
                stats['contacts'] += 1

                phone_inserts = []
                if phone1:
                    phone_inserts.append({
                        'entity_type': 'contact',
                        'entity_id': contact_id,
                        'phone': str(phone1),
                        'label': 'Mobile',
                        'is_primary': True,
                        'position': 0,
                    })
                if phone2:
                    phone_inserts.append({
                        'entity_type': 'contact',
                        'entity_id': contact_id,
                        'phone': str(phone2),
                        'label': 'Fixe',
                        'is_primary': not phone1,
                        'position': 1,
                    })
                if phone_inserts:
                    supabase.table('crm_phone_numbers').insert(phone_inserts).execute()

        except Exception as exc:
            errors.append({'company': company_name, 'error': str(exc)})
            logger.error(f"Error on '{company_name}': {exc}")

    logger.info("\n" + "=" * 60)
    logger.info("IMPORT UK COMPLETE")
    logger.info("=" * 60)
    for key, count in stats.items():
        logger.info(f"  {key}: {count}")

    if errors:
        logger.warning(f"\n  ERRORS: {len(errors)}")
        for err in errors[:10]:
            logger.warning(f"    {err['company']}: {err['error']}")

    logger.info("\nDone.")


if __name__ == '__main__':
    main()
