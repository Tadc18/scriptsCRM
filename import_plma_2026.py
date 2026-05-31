"""
Import PLMA 2026 Exhibitors into Supabase CRM.

Usage:
    pip install openpyxl supabase python-dotenv
    python scripts/import_plma_2026.py

Env vars required (or .env.local in livequote-crm/):
    NEXT_PUBLIC_SUPABASE_URL
    SUPABASE_SERVICE_ROLE_KEY

This script:
1. Reads 'Exposants' sheet (1 678 rows) + 3 Apollo contact sheets
2. Deduplicates against existing crm_companies (by domain_name then name)
3. Inserts crm_companies (lifecycle_stage='prospect')
4. Inserts crm_contacts from Apollo sheets (deduplicated by email + linkedin)
5. Inserts crm_funnel_entries (stage='prospection', funnel EN)
6. Tags all imported companies with "PLMA 2026" (orange tag)
"""

import os
import logging
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Optional

import openpyxl
from dotenv import load_dotenv
from supabase import create_client, Client

load_dotenv(os.path.join(os.path.dirname(__file__), '..', 'livequote-crm', '.env.local'))

logging.basicConfig(level=logging.INFO, format='%(levelname)s: %(message)s')
logger = logging.getLogger(__name__)

# ============================================================
# CONFIG
# ============================================================

XLSX_PATH = os.path.join(os.path.dirname(__file__), '..', 'PLMA_2026_exposants_europe_3.xlsx')

FUNNEL_ID   = 'd601c806-09df-4d9c-b86c-d1a14be28a15'
OWNER_ID    = '1e2992a8-ffdc-469f-b324-9fd0dc2897d8'  # Tanguy
FUNNEL_STAGE = 'prospection'
TAG_LABEL   = 'PLMA 2026'
TAG_COLOR   = '#F97316'  # orange

SUPABASE_URL = os.environ['NEXT_PUBLIC_SUPABASE_URL']
SUPABASE_KEY = os.environ['SUPABASE_SERVICE_ROLE_KEY']

# ============================================================
# COUNTRY ISO MAP
# ============================================================

COUNTRY_ISO: dict[str, str] = {
    'Belgium':                  'BE',
    'Bosnia and Herzegovina':   'BA',
    'Bulgaria':                 'BG',
    'Croatia':                  'HR',
    'Cyprus':                   'CY',
    'Czech Republic':           'CZ',
    'Denmark':                  'DK',
    'Estonia':                  'EE',
    'Finland':                  'FI',
    'France':                   'FR',
    'Georgia':                  'GE',
    'Germany':                  'DE',
    'Greece':                   'GR',
    'Hungary':                  'HU',
    'Ireland':                  'IE',
    'Italy':                    'IT',
    'Luxembourg':               'LU',
    'Poland':                   'PL',
    'Portugal':                 'PT',
    'Romania':                  'RO',
    'Serbia':                   'RS',
    'Spain':                    'ES',
    'Sweden':                   'SE',
    'Switzerland':              'CH',
    'Ukraine':                  'UA',
    'United Kingdom':           'GB',
}

# ============================================================
# DATA CLASSES
# ============================================================

@dataclass
class ExhibitorRow:
    name: str
    country_raw: str
    hall: str
    stand: str
    website: Optional[str]
    domain: Optional[str]
    products: Optional[str]
    email: Optional[str]
    phone: Optional[str]
    contact_name: Optional[str]
    contact_title: Optional[str]
    linkedin: Optional[str]

@dataclass
class ApolloContactRow:
    company_name: str
    domain: Optional[str]
    full_name: str
    title: Optional[str]
    seniority: Optional[str]
    email: Optional[str]
    email_status: Optional[str]
    city: Optional[str]
    country_raw: Optional[str]
    linkedin: Optional[str]

@dataclass
class ImportStats:
    companies_created: int = 0
    companies_skipped_duplicate: int = 0
    contacts_created: int = 0
    contacts_skipped_duplicate: int = 0
    funnel_entries_created: int = 0
    tags_created: int = 0
    errors: list = field(default_factory=list)

# ============================================================
# XLSX READERS
# ============================================================

def read_exhibitors(wb: openpyxl.Workbook) -> list[ExhibitorRow]:
    ws = wb['Exposants']
    rows = []
    for row in ws.iter_rows(min_row=2, values_only=True):
        name = (row[0] or '').strip()
        if not name:
            continue
        rows.append(ExhibitorRow(
            name=name,
            country_raw=(row[1] or '').strip(),
            hall=str(row[2] or '').strip(),
            stand=(row[3] or '').strip(),
            website=(row[4] or '').strip() or None,
            domain=(row[5] or '').strip() or None,
            products=(row[6] or '').strip() or None,
            email=(row[7] or '').strip() or None,
            phone=(row[9] or '').strip() or None,
            contact_name=(row[10] or '').strip() or None,
            contact_title=(row[11] or '').strip() or None,
            linkedin=(row[12] or '').strip() or None,
        ))
    return rows


def read_apollo_contacts(wb: openpyxl.Workbook) -> list[ApolloContactRow]:
    sheet_names = ['Contacts Italie Apollo', 'Contacts Pologne Apollo', 'Contacts UK Apollo']
    contacts = []
    for sheet_name in sheet_names:
        if sheet_name not in wb.sheetnames:
            continue
        ws = wb[sheet_name]
        for row in ws.iter_rows(min_row=2, values_only=True):
            company_name = (row[0] or '').strip()
            full_name = (row[2] or '').strip()
            if not company_name or not full_name:
                continue
            contacts.append(ApolloContactRow(
                company_name=company_name,
                domain=(row[1] or '').strip() or None,
                full_name=full_name,
                title=(row[3] or '').strip() or None,
                seniority=(row[4] or '').strip() or None,
                email=(row[5] or '').strip() or None,
                email_status=(row[6] or '').strip() or None,
                city=(row[7] or '').strip() or None,
                country_raw=(row[8] or '').strip() or None,
                linkedin=(row[9] or '').strip() or None,
            ))
    return contacts

# ============================================================
# DEDUP HELPERS
# ============================================================

def normalize_domain(domain: Optional[str]) -> Optional[str]:
    if not domain:
        return None
    return domain.lower().strip().removeprefix('www.')


def normalize_name(name: str) -> str:
    return name.lower().strip()


def load_existing_companies(supabase: Client) -> tuple[set[str], set[str]]:
    """Return (existing_domains, existing_names) from DB — both lowercased."""
    existing_domains: set[str] = set()
    existing_names: set[str] = set()

    offset = 0
    page_size = 1000
    while True:
        res = supabase.table('crm_companies') \
            .select('name, domain_name') \
            .range(offset, offset + page_size - 1) \
            .execute()
        if not res.data:
            break
        for row in res.data:
            if row.get('domain_name'):
                existing_domains.add(normalize_domain(row['domain_name']))
            existing_names.add(normalize_name(row['name']))
        if len(res.data) < page_size:
            break
        offset += page_size

    logger.info(f"Existing companies in DB: {len(existing_names)} names, {len(existing_domains)} domains")
    return existing_domains, existing_names


def load_existing_contacts(supabase: Client) -> tuple[set[str], set[str]]:
    """Return (existing_emails, existing_linkedins) from DB."""
    existing_emails: set[str] = set()
    existing_linkedins: set[str] = set()

    offset = 0
    page_size = 1000
    while True:
        res = supabase.table('crm_contacts') \
            .select('email, linkedin_url') \
            .range(offset, offset + page_size - 1) \
            .execute()
        if not res.data:
            break
        for row in res.data:
            if row.get('email'):
                existing_emails.add(row['email'].lower().strip())
            if row.get('linkedin_url'):
                existing_linkedins.add(row['linkedin_url'].lower().strip())
        if len(res.data) < page_size:
            break
        offset += page_size

    return existing_emails, existing_linkedins

# ============================================================
# MAIN IMPORT
# ============================================================

def get_or_create_tag(supabase: Client) -> str:
    res = supabase.table('crm_tags').select('id').eq('label', TAG_LABEL).execute()
    if res.data:
        tag_id = res.data[0]['id']
        logger.info(f"Tag '{TAG_LABEL}' already exists: {tag_id}")
        return tag_id

    res = supabase.table('crm_tags').insert({
        'label': TAG_LABEL,
        'color': TAG_COLOR,
        'category': 'qualification',
    }).execute()
    tag_id = res.data[0]['id']
    logger.info(f"Created tag '{TAG_LABEL}': {tag_id}")
    return tag_id


def get_funnel_column_id(supabase: Client) -> str:
    res = supabase.table('crm_funnel_columns') \
        .select('id') \
        .eq('funnel_id', FUNNEL_ID) \
        .eq('slug', FUNNEL_STAGE) \
        .execute()
    if not res.data:
        raise RuntimeError(f"No funnel column found for funnel {FUNNEL_ID} / slug '{FUNNEL_STAGE}'")
    return res.data[0]['id']


def split_full_name(full_name: str) -> tuple[str, str]:
    parts = full_name.strip().split(' ', 1)
    return parts[0], parts[1] if len(parts) > 1 else ''


def main() -> None:
    logger.info("Loading XLSX...")
    wb = openpyxl.load_workbook(XLSX_PATH)

    exhibitors = read_exhibitors(wb)
    apollo_contacts = read_apollo_contacts(wb)
    logger.info(f"Exhibitors: {len(exhibitors)}, Apollo contacts: {len(apollo_contacts)}")

    supabase: Client = create_client(SUPABASE_URL, SUPABASE_KEY)

    # --- Pre-flight checks ---
    tag_id = get_or_create_tag(supabase)
    funnel_column_id = get_funnel_column_id(supabase)
    logger.info(f"Funnel column id (prospection): {funnel_column_id}")

    # --- Load existing data for dedup ---
    existing_domains, existing_names = load_existing_companies(supabase)
    existing_emails, existing_linkedins = load_existing_contacts(supabase)

    # Build Apollo contacts index by company_name (lowercased) for easy lookup
    apollo_by_company: dict[str, list[ApolloContactRow]] = defaultdict(list)
    for c in apollo_contacts:
        apollo_by_company[normalize_name(c.company_name)].append(c)

    stats = ImportStats()

    # -------------------------------------------------------
    # Process each exhibitor
    # -------------------------------------------------------
    for exhibitor in exhibitors:
        try:
            domain = normalize_domain(exhibitor.domain)
            name_norm = normalize_name(exhibitor.name)

            # Dedup check: domain first, then name
            is_duplicate = (
                (domain and domain in existing_domains)
                or name_norm in existing_names
            )

            if is_duplicate:
                stats.companies_skipped_duplicate += 1
                logger.debug(f"SKIP (duplicate): {exhibitor.name}")
                continue

            country = COUNTRY_ISO.get(exhibitor.country_raw, exhibitor.country_raw or 'XX')

            company_data: dict = {
                'name': exhibitor.name,
                'country': country,
                'lifecycle_stage': 'prospect',
                'owner_id': OWNER_ID,
            }
            if exhibitor.domain:
                company_data['domain_name'] = exhibitor.domain
            if exhibitor.email:
                company_data['email'] = exhibitor.email
            if exhibitor.phone:
                company_data['phone'] = exhibitor.phone
            if exhibitor.products:
                # Store as industry — truncate to avoid overly long strings
                company_data['industry'] = exhibitor.products[:500]

            res = supabase.table('crm_companies').insert(company_data).execute()
            company_id: str = res.data[0]['id']
            stats.companies_created += 1

            # Mark domain/name as known to catch intra-file duplicates
            if domain:
                existing_domains.add(domain)
            existing_names.add(name_norm)

            # --- Tag ---
            supabase.table('crm_entity_tags').insert({
                'tag_id': tag_id,
                'entity_type': 'company',
                'entity_id': company_id,
            }).execute()
            stats.tags_created += 1

            # --- Funnel entry ---
            supabase.table('crm_funnel_entries').insert({
                'crm_company_id': company_id,
                'stage': FUNNEL_STAGE,
                'funnel_id': FUNNEL_ID,
                'funnel_column_id': funnel_column_id,
                'owner_id': OWNER_ID,
                'is_current': True,
            }).execute()
            stats.funnel_entries_created += 1

            # --- Contact from 'Contact principal' column (if present in xlsx) ---
            if exhibitor.contact_name:
                first_name, last_name = split_full_name(exhibitor.contact_name)
                contact_data: dict = {
                    'crm_company_id': company_id,
                    'first_name': first_name,
                    'last_name': last_name,
                    'owner_id': OWNER_ID,
                    'is_decision_maker': True,
                    'lead_status': 'prospect',
                }
                if exhibitor.contact_title:
                    contact_data['title'] = exhibitor.contact_title
                if exhibitor.linkedin:
                    linkedin_norm = exhibitor.linkedin.lower().strip()
                    if linkedin_norm not in existing_linkedins:
                        contact_data['linkedin_url'] = exhibitor.linkedin
                        existing_linkedins.add(linkedin_norm)

                supabase.table('crm_contacts').insert(contact_data).execute()
                stats.contacts_created += 1

            # --- Apollo contacts (IT/PL/UK) ---
            for apollo in apollo_by_company.get(name_norm, []):
                email_norm = apollo.email.lower().strip() if apollo.email else None
                linkedin_norm = apollo.linkedin.lower().strip() if apollo.linkedin else None

                email_duplicate = email_norm and email_norm in existing_emails
                linkedin_duplicate = linkedin_norm and linkedin_norm in existing_linkedins

                if email_duplicate or linkedin_duplicate:
                    stats.contacts_skipped_duplicate += 1
                    logger.debug(f"SKIP contact (duplicate): {apollo.full_name} @ {apollo.company_name}")
                    continue

                first_name, last_name = split_full_name(apollo.full_name)
                contact_data = {
                    'crm_company_id': company_id,
                    'first_name': first_name,
                    'last_name': last_name,
                    'owner_id': OWNER_ID,
                    'is_decision_maker': True,
                    'lead_status': 'prospect',
                }
                if apollo.title:
                    contact_data['title'] = apollo.title
                if apollo.email:
                    contact_data['email'] = apollo.email
                if apollo.linkedin:
                    contact_data['linkedin_url'] = apollo.linkedin
                if apollo.city:
                    contact_data['city'] = apollo.city

                supabase.table('crm_contacts').insert(contact_data).execute()
                stats.contacts_created += 1

                if email_norm:
                    existing_emails.add(email_norm)
                if linkedin_norm:
                    existing_linkedins.add(linkedin_norm)

        except Exception as exc:
            stats.errors.append({'name': exhibitor.name, 'error': str(exc)})
            logger.error(f"Error on '{exhibitor.name}': {exc}")

    # -------------------------------------------------------
    # Summary
    # -------------------------------------------------------
    logger.info("\n" + "=" * 60)
    logger.info("IMPORT COMPLETE — PLMA 2026")
    logger.info("=" * 60)
    logger.info(f"  companies created:          {stats.companies_created}")
    logger.info(f"  companies skipped (dedup):  {stats.companies_skipped_duplicate}")
    logger.info(f"  contacts created:           {stats.contacts_created}")
    logger.info(f"  contacts skipped (dedup):   {stats.contacts_skipped_duplicate}")
    logger.info(f"  funnel entries created:      {stats.funnel_entries_created}")
    logger.info(f"  tags applied:               {stats.tags_created}")
    if stats.errors:
        logger.warning(f"  ERRORS: {len(stats.errors)}")
        for e in stats.errors[:10]:
            logger.warning(f"    {e['name']}: {e['error']}")
    logger.info("Done.")


if __name__ == '__main__':
    main()
