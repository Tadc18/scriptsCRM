"""
Unified Notion → Supabase CRM sync script.

Fetches all data from Notion (pages + comments), compares with existing
Supabase records, and performs upserts: creates missing records, updates
changed fields, never creates duplicates.

Usage:
    pip install requests supabase python-dotenv
    python scripts/sync_notion.py [--dry-run] [--force-refresh]

Flags:
    --dry-run        Show what would change without writing to Supabase
    --force-refresh  Re-fetch from Notion API even if notion_data.json exists

Env vars (from livequote-crm/.env.local):
    NEXT_PUBLIC_SUPABASE_URL
    SUPABASE_SERVICE_ROLE_KEY
"""

import os
import sys
import json
import time
import logging
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional

import requests
from dotenv import load_dotenv
from supabase import create_client, Client

load_dotenv(os.path.join(os.path.dirname(__file__), '..', 'livequote-crm', '.env.local'))

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s %(levelname)s: %(message)s',
    datefmt='%H:%M:%S',
)
logger = logging.getLogger(__name__)

# Suppress noisy HTTP logs from httpx/httpcore
logging.getLogger('httpx').setLevel(logging.WARNING)
logging.getLogger('httpcore').setLevel(logging.WARNING)

# ============================================================
# CONFIG
# ============================================================

NOTION_TOKEN = os.environ.get('NOTION_TOKEN', 'ntn_f77431432846yHVCo3NpUv731XAPA5q7bTAvvusXIRB9dJ')
NOTION_API_VERSION = '2025-09-03'
DATA_SOURCE_ID = '1f91cd86-fd74-80cd-a69d-000b3c3d6244'
FUNNEL_ID = '00000000-0000-0000-0000-000000000001'

SUPABASE_URL = os.environ['NEXT_PUBLIC_SUPABASE_URL']
SUPABASE_KEY = os.environ['SUPABASE_SERVICE_ROLE_KEY']

CACHE_FILE = os.path.join(os.path.dirname(__file__), 'notion_data.json')
BATCH_SIZE = 50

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

NOTION_USER_TO_EMAIL = {k: v['email'] for k, v in NOTION_USERS.items()}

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

NOTION_STADE_TO_LOST_AT = {
    'KO 1er call': 'ko_1er_call',
    'KO après 1er RDV': 'ko_apres_rdv',
    'KO après RDV démo': 'ko_apres_demo',
    'KO après Test': 'ko_apres_test',
    'KO après Ppale': 'ko_apres_ppale',
    'no icp': 'no_icp',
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

TAG_KO_LABELS = {
    'ko_1er_call': 'KO 1er call',
    'ko_apres_rdv': 'KO après 1er RDV',
    'ko_apres_demo': 'KO après RDV démo',
    'ko_apres_test': 'KO après Test',
    'ko_apres_ppale': 'KO après Ppale',
    'no_icp': 'No ICP',
}

# ============================================================
# STATS TRACKING
# ============================================================


@dataclass
class SyncStats:
    companies_created: int = 0
    companies_updated: int = 0
    companies_unchanged: int = 0
    contacts_created: int = 0
    contacts_updated: int = 0
    contacts_unchanged: int = 0
    funnel_created: int = 0
    funnel_updated: int = 0
    funnel_unchanged: int = 0
    funnel_crm_protected: int = 0
    activities_created: int = 0
    activities_updated: int = 0
    activities_skipped: int = 0
    recordings_created: int = 0
    recordings_updated: int = 0
    recordings_unchanged: int = 0
    test_accounts_created: int = 0
    test_accounts_updated: int = 0
    test_accounts_unchanged: int = 0
    comments_created: int = 0
    comments_skipped: int = 0
    tags_created: int = 0
    tags_removed: int = 0
    tags_skipped: int = 0
    errors: list = field(default_factory=list)


# ============================================================
# NOTION PROPERTY HELPERS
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


def resolve_owner_id(notion_people_ids: list[str], user_id_map: dict) -> Optional[str]:
    """Resolve Notion user IDs to CRM user UUID."""
    for nid in notion_people_ids:
        if nid in UNKNOWN_NOTION_IDS:
            continue
        crm_id = user_id_map.get(nid)
        if crm_id:
            return crm_id
    return None


import re


def parse_contact_name(raw: str) -> list[dict]:
    """Parse the 'Acheteur' field into one or more contacts."""
    if not raw:
        return []

    contacts = []
    separators = [' + ', ' / ']
    parts = [raw]

    for sep in separators:
        new_parts = []
        for part in parts:
            new_parts.extend(part.split(sep))
        parts = new_parts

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
                groups = m.groups()
                if re.match(r'^(DG|dir|responsable|directeur|directrice)', groups[0], re.IGNORECASE):
                    title = groups[0].strip()
                    name_part = groups[1].strip() if len(groups) > 1 else ''
                else:
                    name_part = groups[0].strip()
                    title = groups[1].strip() if len(groups) > 1 else None
                break

        if not name_part or len(name_part) < 2:
            continue
        if name_part.lower().startswith(('doit ', 'relancer', 'un autre')):
            continue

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


# ============================================================
# NOTION FETCH
# ============================================================


def fetch_all_notion_entries() -> list[dict]:
    """Fetch all pages from Notion BDD prospection via search API."""
    headers = {
        'Authorization': f'Bearer {NOTION_TOKEN}',
        'Notion-Version': NOTION_API_VERSION,
        'Content-Type': 'application/json',
    }

    all_entries = []
    cursor = None
    page_num = 1

    logger.info("Fetching Notion entries from API...")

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

        logger.info(f"  Page {page_num}: {len(all_entries)} entries total")
        page_num += 1

        if not data.get('has_more') or not data.get('next_cursor'):
            break
        cursor = data['next_cursor']
        time.sleep(0.35)

    return all_entries


def fetch_comments_for_page(page_id: str, retries: int = 5) -> list[dict]:
    """Fetch all comments for a Notion page with retry."""
    headers = {
        'Authorization': f'Bearer {NOTION_TOKEN}',
        'Notion-Version': '2022-06-28',
    }
    all_comments = []
    cursor = None

    while True:
        url = f'https://api.notion.com/v1/comments?block_id={page_id}'
        if cursor:
            url += f'&start_cursor={cursor}'

        for attempt in range(retries):
            try:
                resp = requests.get(url, headers=headers, timeout=60)
                break
            except requests.exceptions.Timeout:
                wait = 2 ** attempt
                time.sleep(wait)
        else:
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


# ============================================================
# DIFF HELPERS
# ============================================================


def compute_diff(existing: dict, desired: dict, fields: list[str], not_null_fields: Optional[set] = None) -> dict:
    """Compare existing record vs desired values. Returns dict of changed fields.

    not_null_fields: fields that have a NOT NULL constraint in DB — skip if desired value is None.
    """
    changes = {}
    not_null = not_null_fields or set()
    for f in fields:
        if f not in desired:
            continue
        new_val = desired[f]
        old_val = existing.get(f)
        # Never set a NOT NULL field to None
        if f in not_null and new_val is None:
            continue
        # Normalize None vs empty string
        if old_val is None and new_val == '':
            continue
        if old_val == '' and new_val is None:
            continue
        # Normalize numeric comparisons
        if isinstance(old_val, (int, float)) and isinstance(new_val, (int, float)):
            if float(old_val) == float(new_val):
                continue
        if old_val != new_val:
            changes[f] = new_val
    return changes


def fetch_all_paginated(supabase: Client, table: str, select: str, filters: Optional[dict] = None) -> list[dict]:
    """Fetch all records from a table with pagination."""
    all_records = []
    offset = 0
    while True:
        query = supabase.table(table).select(select).range(offset, offset + 999)
        if filters:
            for key, val in filters.items():
                if val is None:
                    query = query.is_(key, 'null')
                else:
                    query = query.eq(key, val)
        batch = query.execute()
        all_records.extend(batch.data)
        if len(batch.data) < 1000:
            break
        offset += 1000
    return all_records


# ============================================================
# SYNC LOGIC
# ============================================================


def sync_users(supabase: Client) -> dict[str, str]:
    """Ensure all Notion users exist in crm_users. Returns notion_id -> crm_user_id map."""
    user_id_map = {}

    for notion_id, user_data in NOTION_USERS.items():
        existing = supabase.table('crm_users').select('id').eq('email', user_data['email']).execute()

        if existing.data:
            user_id_map[notion_id] = existing.data[0]['id']
        else:
            import uuid
            result = supabase.table('crm_users').insert({
                'id': str(uuid.uuid4()),
                'first_name': user_data['first_name'],
                'last_name': user_data['last_name'],
                'email': user_data['email'],
                'role': user_data['role'],
                'is_active': True,
            }).execute()
            user_id_map[notion_id] = result.data[0]['id']
            logger.info(f"  Created user: {user_data['email']}")

    return user_id_map


def sync_tags(supabase: Client) -> dict[str, str]:
    """Ensure Notion + KO tags exist. Returns label -> tag_id map."""
    tag_map = {}

    all_tags_needed = [('Notion', '#000000', 'qualification')]
    for lost_at_val, label in TAG_KO_LABELS.items():
        all_tags_needed.append((label, '#EF4444', 'qualification'))

    for label, color, category in all_tags_needed:
        existing = supabase.table('crm_tags').select('id').eq('label', label).execute()
        if existing.data:
            tag_map[label] = existing.data[0]['id']
        else:
            result = supabase.table('crm_tags').insert({
                'label': label,
                'color': color,
                'category': category,
            }).execute()
            tag_map[label] = result.data[0]['id']
            logger.info(f"  Created tag: {label}")

    return tag_map


def build_company_data(
    props: dict,
    notion_page_id: str,
    owner_id: Optional[str],
    stade_vie: str,
) -> dict:
    """Build company record dict from Notion properties."""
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
    rdv_1 = get_prop_value(props, '1er RDV')
    rdv_demo = get_prop_value(props, 'RDV Démo')

    lifecycle = STADE_TO_LIFECYCLE.get(stade_vie, 'prospect')
    account_type = ACCOUNT_TYPE_MAP.get(type_compte)
    global_appreciation = APPRECIATION_MAP.get(appreciation)
    company_category = industriel_trader.lower() if industriel_trader else None
    if company_category and company_category not in ('industriel', 'trader'):
        company_category = None

    has_offer = False
    if isinstance(offre_raw, list) and offre_raw:
        has_offer = True
    elif isinstance(offre_raw, str) and offre_raw:
        has_offer = True

    data = {
        'name': nom,
        'notion_id': notion_page_id,
        'lifecycle_stage': lifecycle,
        'owner_id': owner_id,
        'email': email or None,
        'phone': phone or None,
        'revenue': ca if ca else None,
        'mrr': mrr if mrr else None,
        'arr': arr_val if arr_val and arr_val != 0 else None,
        'total_billed': montant_facture if montant_facture else None,
        'contract_signed_at': date_contrat or None,
        'account_type': account_type,
        'company_category': company_category,
        'global_appreciation': global_appreciation,
        'to_follow_up_at': a_relancer or None,
        'next_step': next_step or None,
        'discussion_notes': suivi or None,
        'offer_to_submit': True if has_offer else None,
        'loss_reason': raison_echec or None,
        'first_rdv_at': rdv_1 or None,
        'demo_at': rdv_demo or None,
    }

    # Notion can only PROMOTE prod_company_status (None → test → client), never downgrade.
    # If lifecycle suggests an upgrade we set the value; otherwise leave the field absent
    # so compute_diff() ignores it and preserves the CRM-side manual link.
    if lifecycle == 'client_actif':
        data['prod_company_status'] = 'client'
    elif lifecycle == 'test':
        data['prod_company_status'] = 'test'
    # Else: do NOT set the key — it stays out of the diff and the existing value is preserved

    return data


COMPANY_SYNC_FIELDS = [
    'name', 'lifecycle_stage', 'owner_id', 'email', 'phone',
    'revenue', 'mrr', 'arr', 'total_billed', 'contract_signed_at',
    'account_type', 'company_category', 'global_appreciation',
    'to_follow_up_at', 'next_step', 'discussion_notes',
    'offer_to_submit', 'loss_reason', 'prod_company_status',
    'first_rdv_at', 'demo_at',
]

# prod_company_status is special: never downgrade an existing client → test or test → None
PROD_STATUS_RANK = {None: 0, '': 0, 'test': 1, 'client': 2}


def build_funnel_data(
    props: dict,
    company_id: str,
    owner_id: Optional[str],
    secondary_owner_id: Optional[str],
    stade_vie: str,
    slug_to_column_id: dict,
) -> dict:
    """Build funnel entry record from Notion properties."""
    funnel_slug = STADE_TO_FUNNEL_SLUG.get(stade_vie, 'prospection')
    funnel_column_id = slug_to_column_id.get(funnel_slug)

    a_relancer = get_prop_value(props, 'A relancer le')
    test_planifie = get_prop_value(props, 'Test planifié')
    rdv_1 = get_prop_value(props, '1er RDV')
    rdv_demo = get_prop_value(props, 'RDV Démo')
    date_contrat = get_prop_value(props, 'Date de contrat')
    raison_echec = get_prop_value(props, '🚨 Raison de l\'échec test')
    mrr = get_prop_value(props, 'MRR')
    offre_raw = get_prop_value(props, 'Offre à soumettre')

    offer_type = None
    if isinstance(offre_raw, list) and offre_raw:
        if 'PE gratuite' in offre_raw:
            offer_type = 'pe_gratuite'
        elif 'Sans engagement' in offre_raw:
            offer_type = 'sans_engagement'
    elif isinstance(offre_raw, str) and offre_raw:
        if 'PE gratuite' in offre_raw:
            offer_type = 'pe_gratuite'
        elif 'Sans engagement' in offre_raw:
            offer_type = 'sans_engagement'

    entered_at = None
    if funnel_slug == 'gagne' and date_contrat:
        entered_at = date_contrat
    elif funnel_slug in ('test_en_cours', 'pass_decouverte') and test_planifie:
        entered_at = test_planifie
    elif funnel_slug == 'demo' and rdv_demo:
        entered_at = rdv_demo
    elif funnel_slug == 'rdv_planifie' and rdv_1:
        entered_at = rdv_1

    lost_at_stage = NOTION_STADE_TO_LOST_AT.get(stade_vie)

    data = {
        'crm_company_id': company_id,
        'stage': funnel_slug,
        'funnel_column_id': funnel_column_id,
        'funnel_id': FUNNEL_ID,
        'owner_id': owner_id,
        'secondary_owner_id': secondary_owner_id,
        'is_current': True,
        'offer_type': offer_type,
        'follow_up_date': a_relancer or None,
        'original_follow_up_date': a_relancer or None,
        'test_start_date': test_planifie or None,
        'entered_stage_at': entered_at,
        'loss_reason': raison_echec or None,
        'lost_at_stage': lost_at_stage,
        'amount_estimated': mrr * 12 if mrr else None,
    }

    return data


FUNNEL_SYNC_FIELDS = [
    'stage', 'funnel_column_id', 'owner_id', 'secondary_owner_id',
    'offer_type', 'follow_up_date', 'original_follow_up_date',
    'test_start_date', 'entered_stage_at', 'loss_reason',
    'lost_at_stage', 'amount_estimated',
]

# Fields that should NOT be overwritten if the CRM entry was modified more recently than Notion
FUNNEL_CRM_PRIORITY_FIELDS = {'stage', 'funnel_column_id', 'follow_up_date', 'entered_stage_at'}

# Fields that are purely CRM-managed and should NEVER be synced from Notion
FUNNEL_CRM_ONLY_FIELDS = {'current_outcome', 'current_step_index'}


def build_activities(
    props: dict,
    company_id: str,
    owner_id: Optional[str],
    user_id_map: dict,
    nom: str,
) -> list[dict]:
    """Build activity records from Notion fields (RDV + Démo only — CR de call goes to crm_recordings).

    Returns list of activity dicts with a fingerprint key.
    """
    activities = []

    rdv_1 = get_prop_value(props, '1er RDV')
    rdv_demo = get_prop_value(props, 'RDV Démo')
    cr_demo = get_prop_value(props, 'CR de Démo')

    if rdv_1:
        activities.append({
            '_fingerprint': f'rdv|{company_id}|{rdv_1}',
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
            'source': 'stokelp',
        })

    if rdv_demo:
        act = {
            '_fingerprint': f'demo|{company_id}|{rdv_demo}',
            'crm_company_id': company_id,
            'activity_type': 'demo',
            'channel': 'manuel',
            'direction': 'outbound',
            'subject': f'Démo - {nom}',
            'done_by': owner_id,
            'done_at': rdv_demo,
            'is_done': True,
            'is_auto': False,
            'source': 'stokelp',
        }
        if cr_demo:
            act['body'] = cr_demo
        activities.append(act)

    return activities


def build_recording(
    props: dict,
    company_id: str,
    user_id_map: dict,
    nom: str,
) -> Optional[dict]:
    """Build a recording record from Notion 'CR de call (Phatom)' field.

    Returns None if no CR de call text exists.
    """
    cr_call = get_prop_value(props, 'CR de call (Phatom)')
    if not cr_call:
        return None

    rdv_1 = get_prop_value(props, '1er RDV')
    a_relancer = get_prop_value(props, 'A relancer le')
    qui_premiere_touche_ids = get_people_ids(props, 'Qui fait la première touche')

    call_owner = resolve_owner_id(qui_premiere_touche_ids, user_id_map)
    recorded_at = rdv_1 or a_relancer or None

    return {
        'crm_company_id': company_id,
        'title': f'Call prospection - {nom}',
        'body': cr_call,
        'recorded_at': recorded_at,
        'created_by': call_owner,
    }


# Fields synced on every run. created_by is intentionally excluded — it's only set on creation
# (see sync block which fills it conditionally if currently NULL).
RECORDING_SYNC_FIELDS = ['title', 'body', 'recorded_at']


def build_test_account(
    props: dict,
    company_id: str,
    stade_vie: str,
) -> Optional[dict]:
    """Build test account record if applicable."""
    test_effectue = get_prop_value(props, 'Test effectué')
    test_planifie = get_prop_value(props, 'Test planifié')
    appreciation = get_prop_value(props, 'Appréciation globale')
    offre_raw = get_prop_value(props, 'Offre à soumettre')

    if not test_planifie and not test_effectue:
        return None

    funnel_slug = STADE_TO_FUNNEL_SLUG.get(stade_vie, 'prospection')
    test_status = 'termine' if test_effectue else 'planifie'
    if funnel_slug == 'gagne':
        test_status = 'converti'

    test_outcome = None
    if appreciation:
        test_outcome = {'OK': 'ok', 'Bof': 'bof', 'KO': 'negatif'}.get(appreciation)

    offer_type = None
    if isinstance(offre_raw, list) and offre_raw:
        if 'PE gratuite' in offre_raw:
            offer_type = 'pe_gratuite'
        elif 'Sans engagement' in offre_raw:
            offer_type = 'sans_engagement'

    data = {
        'crm_company_id': company_id,
        'test_status': test_status,
        'test_start_at': test_planifie or None,
        'test_outcome': test_outcome,
        'test_type': offer_type,
    }

    return data


TEST_ACCOUNT_SYNC_FIELDS = ['test_status', 'test_start_at', 'test_outcome', 'test_type']


# ============================================================
# MAIN SYNC
# ============================================================


def main():
    dry_run = '--dry-run' in sys.argv
    force_refresh = '--force-refresh' in sys.argv
    skip_comments = '--skip-comments' in sys.argv

    if dry_run:
        logger.info("=== DRY RUN MODE — no writes to Supabase ===")
    if skip_comments:
        logger.info("=== Comments sync skipped (--skip-comments) ===")

    # ----------------------------------------------------------
    # STEP 0: Fetch Notion data
    # ----------------------------------------------------------
    if force_refresh or not os.path.exists(CACHE_FILE):
        entries = fetch_all_notion_entries()
        with open(CACHE_FILE, 'w', encoding='utf-8') as f:
            json.dump(entries, f, ensure_ascii=False, indent=2)
        logger.info(f"Saved {len(entries)} entries to {CACHE_FILE}")
    else:
        with open(CACHE_FILE, 'r', encoding='utf-8') as f:
            entries = json.load(f)
        logger.info(f"Loaded {len(entries)} entries from cache")

    # Filter valid entries
    valid_entries = []
    for e in entries:
        props = e.get('properties', {})
        nom = get_prop_value(props, 'Nom')
        if nom:
            valid_entries.append(e)

    logger.info(f"Valid entries: {len(valid_entries)}")

    # Count name occurrences in Notion to detect ambiguous names (used by the re-link fallback)
    notion_name_counts: dict[str, int] = defaultdict(int)
    for e in valid_entries:
        n = (get_prop_value(e.get('properties', {}), 'Nom') or '').strip().lower()
        if n:
            notion_name_counts[n] += 1

    # Connect to Supabase
    supabase: Client = create_client(SUPABASE_URL, SUPABASE_KEY)
    stats = SyncStats()

    # ----------------------------------------------------------
    # STEP 1: Sync users
    # ----------------------------------------------------------
    logger.info("Syncing users...")
    user_id_map = sync_users(supabase)
    logger.info(f"  Users mapped: {len(user_id_map)}")

    # Build email -> user_id for comments
    users_data = supabase.table('crm_users').select('id, email').execute()
    email_to_user_id = {u['email']: u['id'] for u in users_data.data}
    notion_to_user_id = {}
    for notion_uid, email in NOTION_USER_TO_EMAIL.items():
        crm_uid = email_to_user_id.get(email)
        if crm_uid:
            notion_to_user_id[notion_uid] = crm_uid

    # ----------------------------------------------------------
    # STEP 2: Sync tags
    # ----------------------------------------------------------
    logger.info("Syncing tags...")
    tag_map = sync_tags(supabase)
    notion_tag_id = tag_map['Notion']

    # ----------------------------------------------------------
    # STEP 3: Load funnel columns
    # ----------------------------------------------------------
    columns_result = supabase.table('crm_funnel_columns').select('id, slug').eq('funnel_id', FUNNEL_ID).execute()
    slug_to_column_id = {c['slug']: c['id'] for c in columns_result.data}
    logger.info(f"Funnel columns: {list(slug_to_column_id.keys())}")

    # Validate that all Notion-mapped slugs exist in CRM (fail fast if a column was renamed)
    expected_slugs = set(STADE_TO_FUNNEL_SLUG.values())
    missing_slugs = expected_slugs - set(slug_to_column_id.keys())
    if missing_slugs:
        logger.error(f"FATAL: Funnel columns missing in CRM for slugs: {missing_slugs}")
        logger.error("Add these columns to the CRM funnel before running sync, or update STADE_TO_FUNNEL_SLUG.")
        sys.exit(1)

    # ----------------------------------------------------------
    # STEP 4: Load existing Supabase data (for diff)
    # ----------------------------------------------------------
    logger.info("Loading existing Supabase data for comparison...")

    # Companies indexed by notion_id
    existing_companies_raw = fetch_all_paginated(supabase, 'crm_companies', '*')
    existing_companies = {c['notion_id']: c for c in existing_companies_raw if c.get('notion_id')}
    # Fallback index by lowercased name for companies that lost their notion_id link
    existing_companies_by_name = {
        (c.get('name') or '').strip().lower(): c
        for c in existing_companies_raw
        if (c.get('name') or '').strip() and not c.get('archived_at')
    }
    logger.info(f"  Existing companies with notion_id: {len(existing_companies)}")
    logger.info(f"  Existing active companies indexed by name: {len(existing_companies_by_name)}")

    # Contacts indexed by company_id
    existing_contacts_raw = fetch_all_paginated(supabase, 'crm_contacts', '*')
    existing_contacts_by_company: dict[str, list[dict]] = defaultdict(list)
    for c in existing_contacts_raw:
        if c.get('crm_company_id'):
            existing_contacts_by_company[c['crm_company_id']].append(c)

    # Funnel entries indexed by company_id (current only)
    existing_funnel_raw = fetch_all_paginated(supabase, 'crm_funnel_entries', '*', {'is_current': True, 'funnel_id': FUNNEL_ID})
    existing_funnel_by_company = {f['crm_company_id']: f for f in existing_funnel_raw}

    # Activities indexed by company_id
    existing_activities_raw = fetch_all_paginated(supabase, 'crm_activities', 'id, crm_company_id, activity_type, done_at, channel, subject, body')
    existing_activities_by_company: dict[str, list[dict]] = defaultdict(list)
    for a in existing_activities_raw:
        if a.get('crm_company_id'):
            existing_activities_by_company[a['crm_company_id']].append(a)

    # Test accounts indexed by company_id
    existing_tests_raw = fetch_all_paginated(supabase, 'crm_test_accounts', '*')
    existing_tests_by_company = {t['crm_company_id']: t for t in existing_tests_raw}

    # Recordings indexed by company_id (for "Call prospection -" — moved from activities by migration 067)
    # Match by company_id + title (one Notion CR de call → one recording per company)
    existing_recordings_raw = fetch_all_paginated(supabase, 'crm_recordings', 'id, crm_company_id, title, body, recorded_at, created_by')
    existing_recordings_by_company: dict[str, list[dict]] = defaultdict(list)
    for r in existing_recordings_raw:
        if r.get('crm_company_id'):
            existing_recordings_by_company[r['crm_company_id']].append(r)

    # Comments external_ids (for dedup)
    existing_comments_raw = fetch_all_paginated(supabase, 'crm_comments', 'external_id')
    existing_comment_ids = {c['external_id'] for c in existing_comments_raw if c.get('external_id')}

    # Entity tags indexed by (entity_type, entity_id, tag_id)
    existing_entity_tags_raw = fetch_all_paginated(supabase, 'crm_entity_tags', 'entity_type, entity_id, tag_id')
    existing_entity_tags = {
        (t['entity_type'], t['entity_id'], t['tag_id'])
        for t in existing_entity_tags_raw
    }

    logger.info("  Data loaded.")

    # ----------------------------------------------------------
    # STEP 5: Process each Notion entry
    # ----------------------------------------------------------
    logger.info("Processing entries...")

    for idx, entry in enumerate(valid_entries):
        props = entry.get('properties', {})
        notion_page_id = entry['id']
        nom = get_prop_value(props, 'Nom')

        try:
            # Resolve owners
            qui_rdv_ids = get_people_ids(props, 'Qui a fait le rdv')
            qui_premiere_touche_ids = get_people_ids(props, 'Qui fait la première touche')
            demonstrateur_ids = get_people_ids(props, 'Démonstrateur')

            owner_id = resolve_owner_id(qui_rdv_ids, user_id_map)
            if not owner_id:
                owner_id = resolve_owner_id(qui_premiere_touche_ids, user_id_map)
            secondary_owner_id = resolve_owner_id(demonstrateur_ids, user_id_map)

            stade_vie = get_prop_value(props, 'Stade de vie')

            # ═══ COMPANY ═══
            company_data = build_company_data(props, notion_page_id, owner_id, stade_vie)

            existing_company = existing_companies.get(notion_page_id)

            # Fallback: match by name if notion_id link is broken/missing
            # Only when the name is unique in Notion (avoid collisions on duplicate names)
            if not existing_company and nom:
                name_key = nom.strip().lower()
                if notion_name_counts.get(name_key, 0) == 1:
                    name_match = existing_companies_by_name.get(name_key)
                    if name_match and not name_match.get('notion_id'):
                        existing_company = name_match
                        logger.info(f"  Re-linking '{nom}' by name (was missing notion_id)")

            if existing_company:
                # Skip archived companies — never resurrect soft-deleted records via sync
                if existing_company.get('archived_at'):
                    logger.info(f"  Skipping archived company: {nom} (notion_id={notion_page_id[:8]}...)")
                    stats.companies_unchanged += 1
                    continue

                company_id = existing_company['id']
                changes = compute_diff(existing_company, company_data, COMPANY_SYNC_FIELDS)

                # Protect prod_company_status: never downgrade
                if 'prod_company_status' in changes:
                    new_rank = PROD_STATUS_RANK.get(changes['prod_company_status'], 0)
                    old_rank = PROD_STATUS_RANK.get(existing_company.get('prod_company_status'), 0)
                    if new_rank < old_rank:
                        del changes['prod_company_status']

                if changes:
                    if not dry_run:
                        supabase.table('crm_companies').update(changes).eq('id', company_id).execute()
                    stats.companies_updated += 1
                    logger.debug(f"  Updated company '{nom}': {list(changes.keys())}")
                else:
                    stats.companies_unchanged += 1
            else:
                # Remove None values for insert
                insert_data = {k: v for k, v in company_data.items() if v is not None}
                if not dry_run:
                    result = supabase.table('crm_companies').insert(insert_data).execute()
                    company_id = result.data[0]['id']
                else:
                    company_id = f'new-{notion_page_id}'
                stats.companies_created += 1
                logger.info(f"  Created company: {nom}")

            # ═══ ENTITY TAG (Notion) ═══
            tag_key = ('company', company_id, notion_tag_id)
            if tag_key not in existing_entity_tags:
                if not dry_run:
                    try:
                        supabase.table('crm_entity_tags').insert({
                            'tag_id': notion_tag_id,
                            'entity_type': 'company',
                            'entity_id': company_id,
                        }).execute()
                    except Exception as e:
                        if '23505' not in str(e):
                            raise
                existing_entity_tags.add(tag_key)
                stats.tags_created += 1
            else:
                stats.tags_skipped += 1

            # ═══ KO TAGS ═══
            # Apply the current KO tag (if any), and remove any other KO tags that no longer apply
            lost_at = NOTION_STADE_TO_LOST_AT.get(stade_vie)
            current_ko_label = TAG_KO_LABELS.get(lost_at) if lost_at else None
            current_ko_tag_id = tag_map.get(current_ko_label) if current_ko_label else None

            # All known KO tag IDs
            all_ko_tag_ids = {tag_map[label] for label in TAG_KO_LABELS.values() if label in tag_map}

            # Add the right KO tag
            if current_ko_tag_id:
                ko_tag_key = ('company', company_id, current_ko_tag_id)
                if ko_tag_key not in existing_entity_tags:
                    if not dry_run:
                        try:
                            supabase.table('crm_entity_tags').insert({
                                'tag_id': current_ko_tag_id,
                                'entity_type': 'company',
                                'entity_id': company_id,
                            }).execute()
                        except Exception as e:
                            if '23505' not in str(e):
                                raise
                    existing_entity_tags.add(ko_tag_key)
                    stats.tags_created += 1

            # Remove obsolete KO tags (company moved out of KO, or moved to a different KO)
            for ko_tag_id in all_ko_tag_ids:
                if ko_tag_id == current_ko_tag_id:
                    continue
                obsolete_key = ('company', company_id, ko_tag_id)
                if obsolete_key in existing_entity_tags:
                    if not dry_run:
                        supabase.table('crm_entity_tags').delete()\
                            .eq('entity_type', 'company')\
                            .eq('entity_id', company_id)\
                            .eq('tag_id', ko_tag_id).execute()
                    existing_entity_tags.discard(obsolete_key)
                    stats.tags_removed += 1

            # ═══ CONTACTS ═══
            acheteur_raw = get_prop_value(props, 'Acheteur')
            name_field = get_prop_value(props, 'name')

            desired_contacts = parse_contact_name(acheteur_raw)
            if name_field and name_field != acheteur_raw:
                secondary = parse_contact_name(name_field)
                for sc in secondary:
                    sc['is_secondary'] = True
                desired_contacts.extend(secondary)

            # Internal dedup: same first+last name should appear only once
            # (handles cases where Acheteur and 'name' field reference same person)
            seen_names = set()
            unique_contacts = []
            for c in desired_contacts:
                key = (c['first_name'].lower(), c['last_name'].lower())
                if key in seen_names:
                    continue
                seen_names.add(key)
                unique_contacts.append(c)
            desired_contacts = unique_contacts

            existing_company_contacts = existing_contacts_by_company.get(company_id, [])

            for contact in desired_contacts:
                first = contact['first_name']
                last = contact['last_name']

                # Match by first_name + last_name (case-insensitive)
                matched = None
                for ec in existing_company_contacts:
                    if (ec.get('first_name', '').lower() == first.lower()
                            and ec.get('last_name', '').lower() == last.lower()):
                        matched = ec
                        break

                if matched:
                    # Check for changes
                    desired_contact_data = {
                        'is_decision_maker': not contact.get('is_secondary', False),
                    }
                    if contact.get('title'):
                        desired_contact_data['title'] = contact['title']

                    changes = compute_diff(matched, desired_contact_data, ['is_decision_maker', 'title'])
                    if changes:
                        if not dry_run:
                            supabase.table('crm_contacts').update(changes).eq('id', matched['id']).execute()
                        stats.contacts_updated += 1
                    else:
                        stats.contacts_unchanged += 1
                else:
                    # Set lead_status only on creation; never overwrite an existing contact's status
                    contact_data = {
                        'crm_company_id': company_id,
                        'first_name': first,
                        'last_name': last,
                        'owner_id': owner_id,
                        'is_decision_maker': not contact.get('is_secondary', False),
                        'lead_status': 'prospect',
                    }
                    if contact.get('title'):
                        contact_data['title'] = contact['title']

                    if not dry_run:
                        result = supabase.table('crm_contacts').insert(contact_data).execute()
                        new_contact = result.data[0]
                        existing_company_contacts.append(new_contact)
                    stats.contacts_created += 1

            # ═══ FUNNEL ENTRY ═══
            funnel_data = build_funnel_data(props, company_id, owner_id, secondary_owner_id, stade_vie, slug_to_column_id)

            existing_funnel = existing_funnel_by_company.get(company_id)

            if existing_funnel:
                # Determine which fields to sync based on the proof of CRM-side modifications.
                #
                # Notion is generally the source of truth — only protect fields when we have
                # POSITIVE EVIDENCE that the CRM was actively modified (not just touched by the
                # initial import). entered_stage_at alone is not enough proof, because the
                # initial import sets it to "now" even though the user did nothing.
                notion_last_edit = entry.get('last_edited_time') or ''
                crm_entered_at = existing_funnel.get('entered_stage_at') or ''

                # Proof that the CRM-side stage was changed AFTER the initial import:
                #  - entered_stage_at is more than ~30 minutes after the entry's created_at
                #    (the initial import sets them within the same second; later moves diverge).
                created_at = existing_funnel.get('created_at') or ''
                stage_moved_in_crm = False
                if crm_entered_at and created_at:
                    try:
                        from datetime import datetime as _dt
                        e_at = _dt.fromisoformat(crm_entered_at.replace('Z', '+00:00'))
                        c_at = _dt.fromisoformat(created_at.replace('Z', '+00:00'))
                        stage_moved_in_crm = (e_at - c_at).total_seconds() > 1800
                    except (ValueError, TypeError):
                        stage_moved_in_crm = False

                # Stage protection requires BOTH:
                #  - the stage was clearly moved in the CRM (stage_moved_in_crm)
                #  - AND the move happened after Notion's last edit
                crm_stage_is_newer = bool(
                    stage_moved_in_crm
                    and crm_entered_at and notion_last_edit
                    and crm_entered_at > notion_last_edit
                )

                # follow_up_date protection: only when the CRM value clearly diverges from the
                # initial import value (original_follow_up_date) AND the CRM date is in the
                # future. If CRM == original, the user never touched it — Notion wins.
                crm_follow_up = existing_funnel.get('follow_up_date')
                notion_follow_up = funnel_data.get('follow_up_date')
                original_follow_up = existing_funnel.get('original_follow_up_date')
                from datetime import date as _date
                today = _date.today().isoformat()
                crm_user_changed_follow_up = (
                    crm_follow_up and original_follow_up
                    and crm_follow_up != original_follow_up
                )
                follow_up_protected = (
                    crm_user_changed_follow_up
                    and crm_follow_up and notion_follow_up
                    and crm_follow_up > today  # CRM has a future date set by the user
                    and notion_follow_up < crm_follow_up  # Notion would push it earlier
                )

                # current_outcome and current_step_index: ALWAYS protect (purely CRM-managed)
                sync_fields = [f for f in FUNNEL_SYNC_FIELDS if f not in FUNNEL_CRM_ONLY_FIELDS]

                # Apply CRM stage protection
                if crm_stage_is_newer:
                    sync_fields = [f for f in sync_fields if f not in FUNNEL_CRM_PRIORITY_FIELDS]

                # Apply follow-up date protection (independent of stage protection)
                if follow_up_protected and 'follow_up_date' in sync_fields:
                    sync_fields = [f for f in sync_fields if f != 'follow_up_date']

                # test_start_date protection: if CRM has a date and Notion doesn't, keep CRM's
                if (existing_funnel.get('test_start_date')
                        and not funnel_data.get('test_start_date')
                        and 'test_start_date' in sync_fields):
                    sync_fields = [f for f in sync_fields if f != 'test_start_date']

                changes = compute_diff(
                    existing_funnel, funnel_data, sync_fields,
                    not_null_fields={'entered_stage_at'},
                )
                if changes:
                    if not dry_run:
                        supabase.table('crm_funnel_entries').update(changes).eq('id', existing_funnel['id']).execute()
                    stats.funnel_updated += 1
                    if crm_stage_is_newer:
                        stats.funnel_crm_protected += 1
                        logger.debug(f"  Funnel '{nom}': CRM newer, only synced {list(changes.keys())}")
                else:
                    if crm_stage_is_newer:
                        stats.funnel_crm_protected += 1
                    stats.funnel_unchanged += 1
            else:
                insert_data = {k: v for k, v in funnel_data.items() if v is not None}
                if not dry_run:
                    supabase.table('crm_funnel_entries').insert(insert_data).execute()
                stats.funnel_created += 1

            # ═══ ACTIVITIES ═══
            desired_activities = build_activities(props, company_id, owner_id, user_id_map, nom)
            company_existing_activities = existing_activities_by_company.get(company_id, [])

            for act in desired_activities:
                fingerprint = act.pop('_fingerprint')
                act_type = act['activity_type']
                act_date = act.get('done_at')
                act_channel = act.get('channel')
                act_subject = act.get('subject', '')

                # Dedup: match by type + channel + date + subject prefix for this company
                # Channel='manuel' ensures we don't confuse Notion-imported with real Aircall calls
                # Subject prefix ensures we don't confuse different events on the same date
                matched_existing = None
                for ea in company_existing_activities:
                    ea_date = ea.get('done_at', '')
                    if isinstance(ea_date, str):
                        ea_date_short = ea_date[:10]
                    else:
                        ea_date_short = ''
                    act_date_short = (act_date or '')[:10]

                    # Match: same type + channel + date + similar subject
                    if (ea.get('activity_type') == act_type
                            and ea.get('channel') == act_channel
                            and ea_date_short == act_date_short
                            and (ea.get('subject') or '').startswith(act_subject[:20])):
                        matched_existing = ea
                        break

                if matched_existing:
                    # Activity exists — check if body needs update (CR de Démo edited in Notion)
                    new_body = act.get('body')
                    old_body = matched_existing.get('body')
                    # Normalize whitespace before comparison to avoid spurious updates
                    norm_new = ' '.join((new_body or '').split())
                    norm_old = ' '.join((old_body or '').split())
                    if new_body and norm_new != norm_old:
                        if not dry_run:
                            supabase.table('crm_activities').update({'body': new_body}).eq('id', matched_existing['id']).execute()
                        stats.activities_updated += 1
                    else:
                        stats.activities_skipped += 1
                else:
                    if not dry_run:
                        result = supabase.table('crm_activities').insert(act).execute()
                        company_existing_activities.append(result.data[0])
                    stats.activities_created += 1

            # ═══ RECORDING (CR de call from Notion → crm_recordings) ═══
            recording_data = build_recording(props, company_id, user_id_map, nom)

            if recording_data:
                expected_title = recording_data['title']
                company_recordings = existing_recordings_by_company.get(company_id, [])

                # Match by title — exact first, then by 'Call prospection -' prefix (CRM may have edited titles).
                # The 'Call prospection - ' prefix is a strong fingerprint of Notion-imported recordings.
                matched_recording = None
                for er in company_recordings:
                    if (er.get('title') or '').strip() == expected_title.strip():
                        matched_recording = er
                        break
                if not matched_recording:
                    for er in company_recordings:
                        title = (er.get('title') or '').strip()
                        if title.startswith('Call prospection -'):
                            matched_recording = er
                            break

                if matched_recording:
                    changes = compute_diff(matched_recording, recording_data, RECORDING_SYNC_FIELDS)
                    # Backfill created_by if currently NULL (never overwrite an existing CRM-set value)
                    if not matched_recording.get('created_by') and recording_data.get('created_by'):
                        changes['created_by'] = recording_data['created_by']
                    if changes:
                        if not dry_run:
                            supabase.table('crm_recordings').update(changes).eq('id', matched_recording['id']).execute()
                        stats.recordings_updated += 1
                    else:
                        stats.recordings_unchanged += 1
                else:
                    if not dry_run:
                        insert_data = {k: v for k, v in recording_data.items() if v is not None}
                        result = supabase.table('crm_recordings').insert(insert_data).execute()
                        company_recordings.append(result.data[0])
                        existing_recordings_by_company[company_id] = company_recordings
                    stats.recordings_created += 1

            # ═══ TEST ACCOUNTS ═══
            test_data = build_test_account(props, company_id, stade_vie)

            if test_data:
                existing_test = existing_tests_by_company.get(company_id)
                if existing_test:
                    # Never downgrade a terminal status (termine/converti) back to planifie
                    existing_status = existing_test.get('test_status')
                    if existing_status in ('termine', 'converti') and test_data.get('test_status') == 'planifie':
                        test_data['test_status'] = existing_status

                    changes = compute_diff(existing_test, test_data, TEST_ACCOUNT_SYNC_FIELDS)
                    if changes:
                        if not dry_run:
                            supabase.table('crm_test_accounts').update(changes).eq('id', existing_test['id']).execute()
                        stats.test_accounts_updated += 1
                    else:
                        stats.test_accounts_unchanged += 1
                else:
                    insert_data = {k: v for k, v in test_data.items() if v is not None}
                    if not dry_run:
                        supabase.table('crm_test_accounts').insert(insert_data).execute()
                    stats.test_accounts_created += 1

        except Exception as exc:
            stats.errors.append({'notion_id': notion_page_id, 'nom': nom, 'error': str(exc)})
            logger.error(f"Error on '{nom}' ({notion_page_id}): {exc}")

        if (idx + 1) % 50 == 0:
            logger.info(f"  Progress: {idx+1}/{len(valid_entries)} entries processed")

    # ----------------------------------------------------------
    # STEP 6: Sync comments
    # ----------------------------------------------------------
    if skip_comments:
        logger.info("Skipping comments sync.")
        valid_entries_for_comments = []
    else:
        logger.info("Syncing comments...")
        valid_entries_for_comments = valid_entries

    for idx, entry in enumerate(valid_entries_for_comments):
        notion_page_id = entry['id']

        # Only fetch comments for companies that exist in CRM
        existing_company = existing_companies.get(notion_page_id)
        if not existing_company:
            # Check if we just created it
            if not dry_run:
                check = supabase.table('crm_companies').select('id').eq('notion_id', notion_page_id).execute()
                if not check.data:
                    continue
                company_id = check.data[0]['id']
            else:
                continue
        else:
            company_id = existing_company['id']

        comments = fetch_comments_for_page(notion_page_id)

        for comment in comments:
            comment_id = comment.get('id', '')
            if comment_id in existing_comment_ids:
                stats.comments_skipped += 1
                continue

            text_parts = comment.get('rich_text', [])
            body = ' '.join(p.get('plain_text', '') for p in text_parts).strip()
            if not body:
                continue

            author_notion_id = comment.get('created_by', {}).get('id', '')
            author_crm_id = notion_to_user_id.get(author_notion_id)
            created_at = comment.get('created_time', '')

            if not dry_run:
                try:
                    supabase.table('crm_comments').insert({
                        'crm_company_id': company_id,
                        'author_id': author_crm_id,
                        'body': body,
                        'source': 'notion',
                        'external_id': comment_id,
                        'created_at': created_at,
                    }).execute()
                    existing_comment_ids.add(comment_id)
                    stats.comments_created += 1
                except Exception as e:
                    if '23505' in str(e) or 'duplicate' in str(e).lower():
                        stats.comments_skipped += 1
                    else:
                        stats.errors.append({'notion_id': notion_page_id, 'error': f'Comment: {e}'})
            else:
                stats.comments_created += 1

        if (idx + 1) % 50 == 0:
            logger.info(f"  Comments progress: {idx+1}/{len(valid_entries)} pages")

        time.sleep(0.35)

    # ----------------------------------------------------------
    # SUMMARY
    # ----------------------------------------------------------
    logger.info("")
    logger.info("=" * 60)
    logger.info("SYNC COMPLETE" + (" (DRY RUN)" if dry_run else ""))
    logger.info("=" * 60)
    logger.info("")
    logger.info("  COMPANIES:")
    logger.info(f"    Created:   {stats.companies_created}")
    logger.info(f"    Updated:   {stats.companies_updated}")
    logger.info(f"    Unchanged: {stats.companies_unchanged}")
    logger.info("")
    logger.info("  CONTACTS:")
    logger.info(f"    Created:   {stats.contacts_created}")
    logger.info(f"    Updated:   {stats.contacts_updated}")
    logger.info(f"    Unchanged: {stats.contacts_unchanged}")
    logger.info("")
    logger.info("  FUNNEL ENTRIES:")
    logger.info(f"    Created:   {stats.funnel_created}")
    logger.info(f"    Updated:   {stats.funnel_updated}")
    logger.info(f"    Unchanged: {stats.funnel_unchanged}")
    logger.info(f"    CRM-protected: {stats.funnel_crm_protected} (stage/follow_up kept, CRM was newer)")
    logger.info("")
    logger.info("  ACTIVITIES (RDV + Démo):")
    logger.info(f"    Created:   {stats.activities_created}")
    logger.info(f"    Updated:   {stats.activities_updated} (body changed)")
    logger.info(f"    Skipped:   {stats.activities_skipped} (already exist)")
    logger.info("")
    logger.info("  RECORDINGS (CR de call from Notion):")
    logger.info(f"    Created:   {stats.recordings_created}")
    logger.info(f"    Updated:   {stats.recordings_updated}")
    logger.info(f"    Unchanged: {stats.recordings_unchanged}")
    logger.info("")
    logger.info("  TEST ACCOUNTS:")
    logger.info(f"    Created:   {stats.test_accounts_created}")
    logger.info(f"    Updated:   {stats.test_accounts_updated}")
    logger.info(f"    Unchanged: {stats.test_accounts_unchanged}")
    logger.info("")
    logger.info("  COMMENTS:")
    logger.info(f"    Created:   {stats.comments_created}")
    logger.info(f"    Skipped:   {stats.comments_skipped} (already exist)")
    logger.info("")
    logger.info("  TAGS:")
    logger.info(f"    Created:   {stats.tags_created}")
    logger.info(f"    Removed:   {stats.tags_removed} (KO obsolete)")
    logger.info(f"    Skipped:   {stats.tags_skipped} (already exist)")
    logger.info("")

    if stats.errors:
        logger.warning(f"  ERRORS: {len(stats.errors)}")
        for err in stats.errors[:15]:
            logger.warning(f"    {err.get('nom', '?')}: {err['error']}")

    logger.info("Done.")


if __name__ == '__main__':
    main()
