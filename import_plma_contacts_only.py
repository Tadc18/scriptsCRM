"""
Rattrapage : crée les contacts Apollo PLMA 2026 manquants.

Le script principal a raté la création des contacts car les sociétés IT/PL/UK
étaient déjà en DB (import Notion) et passaient en mode duplicate-skip.

Ce script :
1. Lit les 3 sheets Apollo (IT/PL/UK) du XLSX
2. Pour chaque contact, trouve la société en DB par domain_name puis par name
3. Crée le contact si non-dupliqué (email ou linkedin)

Usage:
    python scripts/import_plma_contacts_only.py
"""

import os
import logging

import openpyxl
from dotenv import load_dotenv
from supabase import create_client, Client

load_dotenv(os.path.join(os.path.dirname(__file__), '..', 'livequote-crm', '.env.local'))

logging.basicConfig(level=logging.INFO, format='%(levelname)s: %(message)s')
logger = logging.getLogger(__name__)

XLSX_PATH = os.path.join(os.path.dirname(__file__), '..', 'PLMA_2026_exposants_europe_3.xlsx')
OWNER_ID  = '1e2992a8-ffdc-469f-b324-9fd0dc2897d8'  # Tanguy

SUPABASE_URL = os.environ['NEXT_PUBLIC_SUPABASE_URL']
SUPABASE_KEY = os.environ['SUPABASE_SERVICE_ROLE_KEY']

APOLLO_SHEETS = [
    'Contacts Italie Apollo',
    'Contacts Pologne Apollo',
    'Contacts UK Apollo',
]


def normalize(s: str | None) -> str:
    return (s or '').lower().strip()


def split_name(full_name: str) -> tuple[str, str]:
    parts = full_name.strip().split(' ', 1)
    return parts[0], parts[1] if len(parts) > 1 else ''


def find_company_id(supabase: Client, company_name: str, domain: str | None) -> str | None:
    """Look up crm_companies by domain first, then by exact name."""
    if domain:
        res = supabase.table('crm_companies') \
            .select('id') \
            .eq('domain_name', domain) \
            .limit(1) \
            .execute()
        if res.data:
            return res.data[0]['id']

    res = supabase.table('crm_companies') \
        .select('id') \
        .ilike('name', company_name) \
        .limit(1) \
        .execute()
    if res.data:
        return res.data[0]['id']

    return None


def load_existing_contacts(supabase: Client) -> tuple[set[str], set[str]]:
    existing_emails: set[str] = set()
    existing_linkedins: set[str] = set()
    offset = 0
    while True:
        res = supabase.table('crm_contacts') \
            .select('email, linkedin_url') \
            .range(offset, offset + 999) \
            .execute()
        if not res.data:
            break
        for row in res.data:
            if row.get('email'):
                existing_emails.add(normalize(row['email']))
            if row.get('linkedin_url'):
                existing_linkedins.add(normalize(row['linkedin_url']))
        if len(res.data) < 1000:
            break
        offset += 1000
    return existing_emails, existing_linkedins


def main() -> None:
    wb = openpyxl.load_workbook(XLSX_PATH)
    supabase: Client = create_client(SUPABASE_URL, SUPABASE_KEY)

    existing_emails, existing_linkedins = load_existing_contacts(supabase)
    logger.info(f"Existing contacts in DB: {len(existing_emails)} emails, {len(existing_linkedins)} linkedins")

    created = 0
    skipped_no_company = 0
    skipped_duplicate = 0
    errors = []

    for sheet_name in APOLLO_SHEETS:
        if sheet_name not in wb.sheetnames:
            logger.warning(f"Sheet not found: {sheet_name}")
            continue

        ws = wb[sheet_name]
        sheet_rows = list(ws.iter_rows(min_row=2, values_only=True))
        logger.info(f"\nProcessing {sheet_name} ({len(sheet_rows)} rows)...")

        for row in sheet_rows:
            company_name = (row[0] or '').strip()
            domain       = (row[1] or '').strip() or None
            full_name    = (row[2] or '').strip()
            title        = (row[3] or '').strip() or None
            email        = (row[5] or '').strip() or None
            city         = (row[7] or '').strip() or None
            linkedin     = (row[9] or '').strip() or None

            if not company_name or not full_name:
                continue

            # Dedup check
            email_norm    = normalize(email)
            linkedin_norm = normalize(linkedin)

            if (email and email_norm in existing_emails) or \
               (linkedin and linkedin_norm in existing_linkedins):
                skipped_duplicate += 1
                logger.debug(f"SKIP (duplicate contact): {full_name} @ {company_name}")
                continue

            # Find company in DB
            company_id = find_company_id(supabase, company_name, domain)
            if not company_id:
                skipped_no_company += 1
                logger.warning(f"Company not found in DB: '{company_name}' (domain: {domain})")
                continue

            # Create contact
            first_name, last_name = split_name(full_name)
            contact_data: dict = {
                'crm_company_id': company_id,
                'first_name': first_name,
                'last_name': last_name,
                'owner_id': OWNER_ID,
                'is_decision_maker': True,
                'lead_status': 'prospect',
            }
            if title:
                contact_data['title'] = title
            if email:
                contact_data['email'] = email
            if linkedin:
                contact_data['linkedin_url'] = linkedin

            try:
                supabase.table('crm_contacts').insert(contact_data).execute()
                created += 1
                logger.info(f"  Created: {full_name} @ {company_name}")

                if email_norm:
                    existing_emails.add(email_norm)
                if linkedin_norm:
                    existing_linkedins.add(linkedin_norm)

            except Exception as exc:
                errors.append({'name': full_name, 'company': company_name, 'error': str(exc)})
                logger.error(f"  Error on {full_name} @ {company_name}: {exc}")

    logger.info("\n" + "=" * 60)
    logger.info("CONTACTS IMPORT COMPLETE")
    logger.info("=" * 60)
    logger.info(f"  contacts created:           {created}")
    logger.info(f"  skipped (company not found): {skipped_no_company}")
    logger.info(f"  skipped (duplicate):         {skipped_duplicate}")
    if errors:
        logger.warning(f"  ERRORS: {len(errors)}")
        for e in errors:
            logger.warning(f"    {e['name']} @ {e['company']}: {e['error']}")
    logger.info("Done.")


if __name__ == '__main__':
    main()
