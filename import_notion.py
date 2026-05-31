"""
Import "BDD prospection Live Quote" from Notion into Supabase CRM.

Usage:
    pip install requests supabase python-dotenv
    python scripts/import_notion.py

Env vars required (or .env file in project root):
    NOTION_TOKEN          - Notion integration token
    NEXT_PUBLIC_SUPABASE_URL
    SUPABASE_SERVICE_ROLE_KEY

This script:
1. Fetches all 395 entries from Notion data source
2. Creates crm_users (5 team members)
3. Inserts crm_companies (387)
4. Inserts crm_contacts (~265+)
5. Inserts crm_funnel_entries (387)
6. Inserts crm_activities (~500)
7. Inserts crm_test_accounts (~64)
8. Tags all companies with "Notion" (black tag)
"""

import os
import re
import json
import uuid
import logging
from datetime import datetime
from collections import defaultdict
from typing import Optional

import requests
from dotenv import load_dotenv
from supabase import create_client, Client

load_dotenv(os.path.join(os.path.dirname(__file__), '..', 'livequote-crm', '.env.local'))

logging.basicConfig(level=logging.INFO, format='%(levelname)s: %(message)s')
logger = logging.getLogger(__name__)

# ============================================================
# CONFIG
# ============================================================

NOTION_TOKEN = os.environ.get('NOTION_TOKEN', 'ntn_f77431432846yHVCo3NpUv731XAPA5q7bTAvvusXIRB9dJ')
NOTION_API_VERSION = '2025-09-03'
DATA_SOURCE_ID = '1f91cd86-fd74-80cd-a69d-000b3c3d6244'
FUNNEL_ID = '00000000-0000-0000-0000-000000000001'

SUPABASE_URL = os.environ['NEXT_PUBLIC_SUPABASE_URL']
SUPABASE_KEY = os.environ['SUPABASE_SERVICE_ROLE_KEY']

# ============================================================
# NOTION USERS → CRM USERS MAPPING
# ============================================================

NOTION_USERS = {
    'a83a8bc6-a68d-4050-a446-36862787fd22': {
        'first_name': 'William',
        'last_name': 'Launay',
        'email': 'william.launay@stokelp.com',
        'role': 'commercial',
    },
    '5ad3f9c7-9420-4d6b-b5e7-8c274aae1415': {
        'first_name': 'Margaux',
        'last_name': 'Jeanjirard',
        'email': 'margaux.jeanjirard@stokelp.com',
        'role': 'commercial',
    },
    '2e6d872b-594c-81e1-bf0e-0002391ecd18': {
        'first_name': 'Naomi',
        'last_name': 'Lawrence',
        'email': 'naomi.lawrence@stokelp.com',
        'role': 'commercial',
    },
    'c44fd576-2df4-46bf-9559-dde54e5e7333': {
        'first_name': 'Tanguy',
        'last_name': 'Decottignies',
        'email': 'tanguy.decottignies@stokelp.com',
        'role': 'admin',
    },
    '2f4d872b-594c-8173-89b8-00027b268bd2': {
        'first_name': 'Louis',
        'last_name': 'Tilquin',
        'email': 'louis@grof.io',
        'role': 'commercial',
    },
}

# IDs that have no name/email in Notion — will be ignored for owner mapping
UNKNOWN_NOTION_IDS = {
    'c81f63b9-8ed0-46a8-8a88-7ccada07ddf4',
    '2e6d872b-594c-8123-a132-0002aedf3fae',
}

# ============================================================
# STADE MAPPING
# ============================================================

STADE_TO_FUNNEL_SLUG = {
    'En cours de prospection': 'prospection',
    'A relancer bad Timing': 'a_relancer_bad_timing',
    'Pass découverte 3 mois': 'pass_decouverte',
    '1er RDV planifié': 'rdv_planifie',
    '1er RDV effectué': 'rdv_planifie',
    'RDV Démo/Test à venir': 'demo',
    'RDV démo effectué': 'demo',
    'Test calé / en cours': 'test_en_cours',
    'Offre avril': 'offre_avril',
    'Négo après test': 'nego',
    'Ppale faite': 'nego',
    'Validé signé': 'gagne',
    'Live': 'gagne',
    'KO 1er call': 'perdu',
    'KO après 1er RDV': 'perdu',
    'KO après RDV démo': 'perdu',
    'KO après Test': 'perdu',
    'KO après Ppale': 'perdu',
    'no icp': 'perdu',
}

STADE_TO_LIFECYCLE = {
    'En cours de prospection': 'prospect',
    'A relancer bad Timing': 'prospect',
    'Pass découverte 3 mois': 'prospect',
    '1er RDV planifié': 'prospect',
    '1er RDV effectué': 'prospect',
    'RDV Démo/Test à venir': 'prospect',
    'RDV démo effectué': 'prospect',
    'Test calé / en cours': 'test',
    'Offre avril': 'prospect',
    'Négo après test': 'prospect',
    'Ppale faite': 'prospect',
    'Validé signé': 'client_actif',
    'Live': 'client_actif',
    'KO 1er call': 'prospect',
    'KO après 1er RDV': 'prospect',
    'KO après RDV démo': 'prospect',
    'KO après Test': 'prospect',
    'KO après Ppale': 'prospect',
    'no icp': 'prospect',
}

ACCOUNT_TYPE_MAP = {
    'Grand': 'grand_compte',
    'Moyen': 'eti',
    'Petit': 'pme',
}

APPRECIATION_MAP = {
    'OK': 4,
    'Bof': 2,
    'KO': 1,
}

# ============================================================
# HELPERS
# ============================================================


def get_prop_value(props: dict, key: str):
    """Extract typed value from a Notion property."""
    prop = props.get(key, {})
    t = prop.get('type', '')

    if t == 'title':
        ts = prop.get('title', [])
        return ts[0].get('plain_text', '').strip() if ts else ''
    elif t == 'rich_text':
        ts = prop.get('rich_text', [])
        return ' '.join(x.get('plain_text', '') for x in ts).strip()
    elif t == 'select':
        s = prop.get('select')
        return s.get('name', '') if s else ''
    elif t == 'multi_select':
        return [o.get('name', '') for o in prop.get('multi_select', [])]
    elif t == 'email':
        return prop.get('email', '') or ''
    elif t == 'phone_number':
        return prop.get('phone_number', '') or ''
    elif t == 'number':
        return prop.get('number')
    elif t == 'date':
        d = prop.get('date')
        return d.get('start', '') if d else ''
    elif t == 'checkbox':
        return prop.get('checkbox', False)
    elif t == 'people':
        return prop.get('people', [])
    elif t == 'formula':
        f = prop.get('formula', {})
        ft = f.get('type', '')
        if ft == 'string':
            return f.get('string', '') or ''
        if ft == 'number':
            return f.get('number')
    return None


def get_people_ids(props: dict, key: str) -> list[str]:
    """Get list of Notion user IDs from a people field."""
    people = get_prop_value(props, key)
    if not isinstance(people, list):
        return []
    return [p.get('id', '') for p in people if p.get('id')]


def parse_contact_name(raw: str) -> list[dict]:
    """
    Parse the 'Acheteur' field into one or more contacts.
    Returns list of {first_name, last_name, title}.
    """
    if not raw:
        return []

    contacts = []

    # Split multi-contacts on separators: " + ", " / ", ", " but not inside role descriptions
    # First check if it has role indicators mixed in
    separators = [' + ', ' / ']
    parts = [raw]

    for sep in separators:
        new_parts = []
        for part in parts:
            new_parts.extend(part.split(sep))
        parts = new_parts

    # Also split on ", " but only if not followed by common role words
    final_parts = []
    for part in parts:
        sub = re.split(r',\s+(?=[A-Z])', part)
        final_parts.extend(sub)

    for part in final_parts:
        part = part.strip()
        if not part:
            continue

        title = None
        name_part = part

        # Extract role if present
        role_patterns = [
            (r'^(DG)\s*[-:]\s*(.+)', r'\2', r'\1'),
            (r'^(dir\w*\s+\w+)\s*[-:]\s*(.+)', r'\2', r'\1'),
            (r'^(responsable\s+\w+)\s*[-:]\s*(.+)', r'\2', r'\1'),
            (r'^(directeur\w*\s+\w+)\s*[-:]\s*(.+)', r'\2', r'\1'),
            (r'^(directrice\s+\w+)\s*[-:]\s*(.+)', r'\2', r'\1'),
            (r'(.+?)\s*[-:]\s*(DG|dir\w*\s+\w+|responsable\s+\w+|directeur\w*|acheteur|acheteuse)', r'\1', r'\2'),
            (r'(.+?)\s+\((DG|PDG|pdm|dg)\)', r'\1', r'\2'),
        ]

        for pattern, name_group, role_group in role_patterns:
            m = re.match(pattern, part, re.IGNORECASE)
            if m:
                # Determine which group is name vs role
                groups = m.groups()
                if re.match(r'^(DG|dir|responsable|directeur|directrice)', groups[0], re.IGNORECASE):
                    title = groups[0].strip()
                    name_part = groups[1].strip() if len(groups) > 1 else ''
                else:
                    name_part = groups[0].strip()
                    title = groups[1].strip() if len(groups) > 1 else None
                break

        # Skip non-name text
        if not name_part or len(name_part) < 2:
            continue
        if name_part.lower().startswith(('doit ', 'relancer', 'un autre')):
            continue

        # Split into first/last name
        name_words = name_part.split()
        if len(name_words) >= 2:
            first_name = name_words[0]
            last_name = ' '.join(name_words[1:])
        else:
            first_name = name_words[0]
            last_name = ''

        contacts.append({
            'first_name': first_name,
            'last_name': last_name,
            'title': title,
        })

    return contacts


def resolve_owner_id(notion_people_ids: list[str], user_id_map: dict) -> Optional[str]:
    """Resolve Notion user IDs to CRM user UUID."""
    for nid in notion_people_ids:
        if nid in UNKNOWN_NOTION_IDS:
            continue
        crm_id = user_id_map.get(nid)
        if crm_id:
            return crm_id
    return None


# ============================================================
# NOTION FETCH
# ============================================================


def fetch_all_notion_entries() -> list[dict]:
    """Fetch all pages from the BDD prospection data source via Notion search API."""
    headers = {
        'Authorization': f'Bearer {NOTION_TOKEN}',
        'Notion-Version': NOTION_API_VERSION,
        'Content-Type': 'application/json',
    }

    all_entries = []
    cursor = None

    while True:
        body = {
            'filter': {'value': 'page', 'property': 'object'},
            'page_size': 100,
        }
        if cursor:
            body['start_cursor'] = cursor

        resp = requests.post('https://api.notion.com/v1/search', headers=headers, json=body)
        resp.raise_for_status()
        data = resp.json()

        for page in data.get('results', []):
            parent = page.get('parent', {})
            if parent.get('data_source_id') == DATA_SOURCE_ID:
                all_entries.append(page)

        if not data.get('has_more') or not data.get('next_cursor'):
            break
        cursor = data['next_cursor']

    return all_entries


# ============================================================
# MAIN IMPORT
# ============================================================


def main():
    # Load from local cache if available (run fetch_notion_data.py first)
    cache_file = os.path.join(os.path.dirname(__file__), 'notion_data.json')
    if os.path.exists(cache_file):
        logger.info(f"Loading Notion entries from cache: {cache_file}")
        with open(cache_file, 'r', encoding='utf-8') as f:
            entries = json.load(f)
        logger.info(f"Loaded {len(entries)} entries from cache")
    else:
        logger.info("Fetching Notion entries from API...")
        entries = fetch_all_notion_entries()
        logger.info(f"Fetched {len(entries)} entries from Notion")

    # Filter out entries without a name
    valid_entries = []
    for e in entries:
        props = e.get('properties', {})
        nom = get_prop_value(props, 'Nom')
        if nom:
            valid_entries.append(e)
        else:
            logger.warning(f"Skipping entry without name: {e['id']}")

    logger.info(f"Valid entries (with name): {len(valid_entries)}")

    # Connect to Supabase
    supabase: Client = create_client(SUPABASE_URL, SUPABASE_KEY)

    # ----------------------------------------------------------
    # STEP 1: Create/upsert crm_users
    # ----------------------------------------------------------
    logger.info("Creating CRM users...")
    user_id_map = {}  # notion_id -> crm_user_id

    for notion_id, user_data in NOTION_USERS.items():
        # Check if user already exists by email
        existing = supabase.table('crm_users').select('id').eq('email', user_data['email']).execute()

        if existing.data:
            crm_id = existing.data[0]['id']
            logger.info(f"  User exists: {user_data['email']} -> {crm_id}")
        else:
            # Insert user — id must be provided (no default, normally mirrors auth.users.id)
            result = supabase.table('crm_users').insert({
                'id': str(uuid.uuid4()),
                'first_name': user_data['first_name'],
                'last_name': user_data['last_name'],
                'email': user_data['email'],
                'role': user_data['role'],
                'is_active': True,
            }).execute()
            crm_id = result.data[0]['id']
            logger.info(f"  Created user: {user_data['email']} -> {crm_id}")

        user_id_map[notion_id] = crm_id

    # ----------------------------------------------------------
    # STEP 2: Get tag "Notion" ID
    # ----------------------------------------------------------
    tag_result = supabase.table('crm_tags').select('id').eq('label', 'Notion').execute()
    if not tag_result.data:
        tag_result = supabase.table('crm_tags').insert({
            'label': 'Notion',
            'color': '#000000',
            'category': 'qualification',
        }).execute()
    notion_tag_id = tag_result.data[0]['id']
    logger.info(f"Notion tag ID: {notion_tag_id}")

    # ----------------------------------------------------------
    # STEP 3: Get funnel column IDs
    # ----------------------------------------------------------
    columns_result = supabase.table('crm_funnel_columns').select('id, slug').eq('funnel_id', FUNNEL_ID).execute()
    slug_to_column_id = {c['slug']: c['id'] for c in columns_result.data}
    logger.info(f"Funnel columns loaded: {list(slug_to_column_id.keys())}")

    # ----------------------------------------------------------
    # STEP 4: Process each entry
    # ----------------------------------------------------------
    stats = defaultdict(int)
    errors = []

    for entry in valid_entries:
        props = entry.get('properties', {})
        notion_page_id = entry['id']

        try:
            # --- Extract fields ---
            nom = get_prop_value(props, 'Nom')
            email = get_prop_value(props, 'Email')
            phone = get_prop_value(props, 'Phone')
            ca = get_prop_value(props, 'CA')
            mrr = get_prop_value(props, 'MRR')
            arr_val = get_prop_value(props, 'ARR')
            montant_facture = get_prop_value(props, 'Montant facturé')
            date_contrat = get_prop_value(props, 'Date de contrat')
            type_compte = get_prop_value(props, 'Type de compte')
            industriel_trader = get_prop_value(props, 'Industriel/ Trader')
            appreciation = get_prop_value(props, 'Appréciation globale')
            a_relancer = get_prop_value(props, 'A relancer le')
            next_step = get_prop_value(props, 'Next step')
            suivi = get_prop_value(props, 'Suivi des discussions / commentaires')
            offre_raw = get_prop_value(props, 'Offre à soumettre')
            raison_echec = get_prop_value(props, '🚨 Raison de l\'échec test')
            stade_vie = get_prop_value(props, 'Stade de vie')
            test_effectue = get_prop_value(props, 'Test effectué')
            test_planifie = get_prop_value(props, 'Test planifié')
            rdv_1 = get_prop_value(props, '1er RDV')
            rdv_demo = get_prop_value(props, 'RDV Démo')
            cr_demo = get_prop_value(props, 'CR de Démo')
            cr_call = get_prop_value(props, 'CR de call (Phatom)')
            acheteur_raw = get_prop_value(props, 'Acheteur')
            name_field = get_prop_value(props, 'name')

            # People fields
            qui_premiere_touche_ids = get_people_ids(props, 'Qui fait la première touche')
            qui_rdv_ids = get_people_ids(props, 'Qui a fait le rdv')
            demonstrateur_ids = get_people_ids(props, 'Démonstrateur')

            # --- Resolve mappings ---
            funnel_slug = STADE_TO_FUNNEL_SLUG.get(stade_vie, 'prospection')
            lifecycle = STADE_TO_LIFECYCLE.get(stade_vie, 'prospect')
            account_type = ACCOUNT_TYPE_MAP.get(type_compte)
            global_appreciation = APPRECIATION_MAP.get(appreciation)
            company_category = industriel_trader.lower() if industriel_trader else None
            if company_category and company_category not in ('industriel', 'trader'):
                company_category = None

            owner_id = resolve_owner_id(qui_rdv_ids, user_id_map)
            if not owner_id:
                owner_id = resolve_owner_id(qui_premiere_touche_ids, user_id_map)
            secondary_owner_id = resolve_owner_id(demonstrateur_ids, user_id_map)

            # Offer type
            offer_type = None
            has_offer = False
            if isinstance(offre_raw, list) and offre_raw:
                has_offer = True
                if 'PE gratuite' in offre_raw:
                    offer_type = 'pe_gratuite'
                elif 'Sans engagement' in offre_raw:
                    offer_type = 'sans_engagement'
            elif isinstance(offre_raw, str) and offre_raw:
                has_offer = True
                if 'PE gratuite' in offre_raw:
                    offer_type = 'pe_gratuite'
                elif 'Sans engagement' in offre_raw:
                    offer_type = 'sans_engagement'

            # --- INSERT crm_companies ---
            company_data = {
                'name': nom,
                'notion_id': notion_page_id,
                'lifecycle_stage': lifecycle,
                'owner_id': owner_id,
            }
            if email:
                company_data['email'] = email
            if phone:
                company_data['phone'] = phone
            if ca:
                company_data['revenue'] = ca
            if mrr:
                company_data['mrr'] = mrr
            if arr_val and arr_val != 0:
                company_data['arr'] = arr_val
            if montant_facture:
                company_data['total_billed'] = montant_facture
            if date_contrat:
                company_data['contract_signed_at'] = date_contrat
            if account_type:
                company_data['account_type'] = account_type
            if company_category:
                company_data['company_category'] = company_category
            if global_appreciation:
                company_data['global_appreciation'] = global_appreciation
            if a_relancer:
                company_data['to_follow_up_at'] = a_relancer
            if next_step:
                company_data['next_step'] = next_step
            if suivi:
                company_data['discussion_notes'] = suivi
            if has_offer:
                company_data['offer_to_submit'] = True
            if raison_echec:
                company_data['loss_reason'] = raison_echec

            # Set prod_company_status for signed clients
            if lifecycle == 'client_actif':
                company_data['prod_company_status'] = 'client'
            elif lifecycle == 'test':
                company_data['prod_company_status'] = 'test'

            company_result = supabase.table('crm_companies').insert(company_data).execute()
            company_id = company_result.data[0]['id']
            stats['companies'] += 1

            # --- INSERT crm_entity_tags (Notion tag) ---
            supabase.table('crm_entity_tags').insert({
                'tag_id': notion_tag_id,
                'entity_type': 'company',
                'entity_id': company_id,
            }).execute()
            stats['tags'] += 1

            # --- INSERT crm_contacts ---
            contacts = parse_contact_name(acheteur_raw)

            # Also add from "name" field if different from acheteur
            if name_field and name_field != acheteur_raw:
                secondary_contacts = parse_contact_name(name_field)
                for sc in secondary_contacts:
                    sc['is_secondary'] = True
                contacts.extend(secondary_contacts)

            for contact in contacts:
                contact_data = {
                    'crm_company_id': company_id,
                    'first_name': contact['first_name'],
                    'last_name': contact['last_name'],
                    'owner_id': owner_id,
                    'is_decision_maker': not contact.get('is_secondary', False),
                    'lead_status': 'prospect',
                }
                if contact.get('title'):
                    contact_data['title'] = contact['title']

                supabase.table('crm_contacts').insert(contact_data).execute()
                stats['contacts'] += 1

            # --- INSERT crm_funnel_entries ---
            funnel_column_id = slug_to_column_id.get(funnel_slug)

            # Determine entered_stage_at based on the most relevant date
            entered_at = None
            if funnel_slug == 'gagne' and date_contrat:
                entered_at = date_contrat
            elif funnel_slug in ('test_en_cours', 'pass_decouverte') and test_planifie:
                entered_at = test_planifie
            elif funnel_slug == 'demo' and rdv_demo:
                entered_at = rdv_demo
            elif funnel_slug == 'rdv_planifie' and rdv_1:
                entered_at = rdv_1

            funnel_data = {
                'crm_company_id': company_id,
                'stage': funnel_slug,
                'funnel_column_id': funnel_column_id,
                'funnel_id': FUNNEL_ID,
                'owner_id': owner_id,
                'is_current': True,
            }
            if secondary_owner_id:
                funnel_data['secondary_owner_id'] = secondary_owner_id
            if offer_type:
                funnel_data['offer_type'] = offer_type
            if a_relancer:
                funnel_data['follow_up_date'] = a_relancer
                funnel_data['original_follow_up_date'] = a_relancer
            if test_planifie:
                funnel_data['test_start_date'] = test_planifie
            if entered_at:
                funnel_data['entered_stage_at'] = entered_at
            if raison_echec:
                funnel_data['loss_reason'] = raison_echec
            if mrr:
                funnel_data['amount_estimated'] = mrr * 12

            supabase.table('crm_funnel_entries').insert(funnel_data).execute()
            stats['funnel_entries'] += 1

            # --- INSERT crm_activities ---
            # Activity: 1er RDV
            if rdv_1:
                supabase.table('crm_activities').insert({
                    'crm_company_id': company_id,
                    'activity_type': 'rdv',
                    'channel': 'manuel',
                    'direction': 'outbound',
                    'subject': f'1er RDV - {nom}',
                    'outcome': 'rdv_pris',
                    'done_by': owner_id,
                    'done_at': rdv_1,
                    'is_done': True,
                    'is_auto': False,
                }).execute()
                stats['activities'] += 1

            # Activity: RDV Démo
            if rdv_demo:
                activity_data = {
                    'crm_company_id': company_id,
                    'activity_type': 'demo',
                    'channel': 'manuel',
                    'direction': 'outbound',
                    'subject': f'Démo - {nom}',
                    'done_by': owner_id,
                    'done_at': rdv_demo,
                    'is_done': True,
                    'is_auto': False,
                }
                if cr_demo:
                    activity_data['body'] = cr_demo
                supabase.table('crm_activities').insert(activity_data).execute()
                stats['activities'] += 1

            # Activity: CR de call (Phantom)
            if cr_call:
                call_date = rdv_1 or a_relancer or None
                activity_data = {
                    'crm_company_id': company_id,
                    'activity_type': 'call',
                    'channel': 'manuel',
                    'direction': 'outbound',
                    'subject': f'Call prospection - {nom}',
                    'body': cr_call,
                    'done_by': resolve_owner_id(qui_premiere_touche_ids, user_id_map),
                    'is_done': True,
                    'is_auto': False,
                }
                if call_date:
                    activity_data['done_at'] = call_date
                supabase.table('crm_activities').insert(activity_data).execute()
                stats['activities'] += 1

            # --- INSERT crm_test_accounts ---
            if test_planifie or test_effectue:
                test_status = 'termine' if test_effectue else 'planifie'
                if funnel_slug == 'gagne':
                    test_status = 'converti'

                test_outcome = None
                if appreciation:
                    test_outcome = {'OK': 'ok', 'Bof': 'bof', 'KO': 'negatif'}.get(appreciation)

                test_data = {
                    'crm_company_id': company_id,
                    'test_status': test_status,
                }
                if test_planifie:
                    test_data['test_start_at'] = test_planifie
                if test_outcome:
                    test_data['test_outcome'] = test_outcome
                if offer_type:
                    test_data['test_type'] = offer_type

                supabase.table('crm_test_accounts').insert(test_data).execute()
                stats['test_accounts'] += 1

        except Exception as exc:
            errors.append({'notion_id': notion_page_id, 'nom': nom, 'error': str(exc)})
            logger.error(f"Error on '{nom}' ({notion_page_id}): {exc}")

    # ----------------------------------------------------------
    # SUMMARY
    # ----------------------------------------------------------
    logger.info("\n" + "=" * 60)
    logger.info("IMPORT COMPLETE")
    logger.info("=" * 60)
    for table, count in stats.items():
        logger.info(f"  {table}: {count}")

    if errors:
        logger.warning(f"\n  ERRORS: {len(errors)}")
        for err in errors[:10]:
            logger.warning(f"    {err['nom']}: {err['error']}")

    logger.info("\nDone.")


if __name__ == '__main__':
    main()
