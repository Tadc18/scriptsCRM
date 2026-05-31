"""
Export Notion funnel data to a formatted .xlsx Excel file.

Usage:
    pip install openpyxl
    python scripts/fetch_notion_data.py   # if not already done
    python scripts/export_notion_xlsx.py

Output: scripts/output/notion_funnel_export.xlsx
"""

import os
import json
import re
from datetime import date
from typing import Any

from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
from openpyxl.utils import get_column_letter

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
INPUT_FILE = os.path.join(SCRIPT_DIR, 'notion_data.json')
OUTPUT_FILE = os.path.join(SCRIPT_DIR, 'output', 'notion_funnel_export.xlsx')

BRAND_PURPLE = '162486'
HEADER_FONT = Font(bold=True, color='FFFFFF', size=11)
HEADER_FILL = PatternFill(start_color=BRAND_PURPLE, end_color=BRAND_PURPLE, fill_type='solid')
HEADER_ALIGNMENT = Alignment(horizontal='center', vertical='center', wrap_text=True)
THIN_BORDER = Border(
    bottom=Side(style='thin', color='CCCCCC'),
)

NOTION_USERS = {
    'a83a8bc6-a68d-4050-a446-36862787fd22': 'William Launay',
    '5ad3f9c7-9420-4d6b-b5e7-8c274aae1415': 'Margaux Jeanjirard',
    '2e6d872b-594c-81e1-bf0e-0002391ecd18': 'Naomi Lawrence',
    'c44fd576-2df4-46bf-9559-dde54e5e7333': 'Tanguy Decottignies',
    '2f4d872b-594c-8173-89b8-00027b268bd2': 'Louis Tilquin',
}

# (notion_key, excel_header, value_type)
COLUMN_CONFIG = [
    ('Nom', 'Nom', 'title'),
    ('Stade de vie', 'Stade de vie', 'select'),
    ('Acheteur', 'Acheteur', 'rich_text'),
    ('Email', 'Email', 'email'),
    ('Phone', 'Téléphone', 'phone'),
    ('CA', 'CA (EUR)', 'number'),
    ('MRR', 'MRR (EUR)', 'number'),
    ('ARR', 'ARR (EUR)', 'formula_number'),
    ('Montant facturé', 'Montant facturé (EUR)', 'number'),
    ('Type de compte', 'Type de compte', 'select'),
    ('Industriel/ Trader', 'Industriel/Trader', 'select'),
    ('Appréciation globale', 'Appréciation', 'select'),
    ('Qui fait la première touche', 'Première touche (qui)', 'people'),
    ('Qui a fait le rdv', 'RDV (qui)', 'people'),
    ('Démonstrateur', 'Démonstrateur', 'people'),
    ('1er RDV', 'Date 1er RDV', 'date'),
    ('RDV Démo', 'Date RDV Démo', 'date'),
    ('Test planifié', 'Date test planifié', 'date'),
    ('Test effectué', 'Test effectué', 'checkbox'),
    ('Date de contrat', 'Date contrat', 'date'),
    ('A relancer le', 'A relancer le', 'date'),
    ('Next step', 'Next step', 'select'),
    ('Offre à soumettre', 'Offre à soumettre', 'multi_select'),
    ('🚨 Raison de l\'échec test', 'Raison échec test', 'select'),
    ('CR de Démo', 'CR de Démo', 'rich_text'),
    ('CR de call (Phatom)', 'CR de call', 'rich_text'),
    ('Suivi des discussions / commentaires', 'Suivi discussions', 'rich_text'),
    ('name', 'Nom contact (alt)', 'rich_text'),
    ('Stade', 'Stade (formule)', 'formula_string'),
]


def get_prop_value(props: dict, key: str, value_type: str) -> Any:
    """Extract a typed value from a Notion property."""
    prop = props.get(key, {})
    t = prop.get('type', '')

    if value_type == 'title':
        ts = prop.get('title', [])
        return ts[0].get('plain_text', '').strip() if ts else ''

    elif value_type == 'rich_text':
        ts = prop.get('rich_text', [])
        return ' '.join(x.get('plain_text', '') for x in ts).strip()

    elif value_type == 'select':
        s = prop.get('select')
        return s.get('name', '') if s else ''

    elif value_type == 'multi_select':
        return ', '.join(o.get('name', '') for o in prop.get('multi_select', []))

    elif value_type == 'email':
        return prop.get('email', '') or ''

    elif value_type == 'phone':
        return prop.get('phone_number', '') or ''

    elif value_type == 'number':
        return prop.get('number')

    elif value_type == 'date':
        d = prop.get('date')
        return d.get('start', '') if d else ''

    elif value_type == 'checkbox':
        return prop.get('checkbox', False)

    elif value_type == 'people':
        people = prop.get('people', [])
        names = []
        for p in people:
            pid = p.get('id', '')
            name = NOTION_USERS.get(pid, p.get('name', ''))
            if name:
                names.append(name)
        return ', '.join(names)

    elif value_type == 'formula_number':
        f = prop.get('formula', {})
        if f.get('type') == 'number':
            return f.get('number')
        return None

    elif value_type == 'formula_string':
        f = prop.get('formula', {})
        if f.get('type') == 'string':
            return f.get('string', '') or ''
        return ''

    return ''


def extract_row(entry: dict) -> list[Any]:
    """Extract one row of values from a Notion page entry."""
    props = entry.get('properties', {})
    row = []
    for notion_key, _, value_type in COLUMN_CONFIG:
        val = get_prop_value(props, notion_key, value_type)
        if value_type == 'checkbox':
            val = 'Oui' if val else 'Non'
        elif val is None:
            val = ''
        row.append(val)
    return row


def sanitize_sheet_name(name: str) -> str:
    """Make a sheet name Excel-safe (max 31 chars, no special chars)."""
    name = re.sub(r'[\[\]:*?/\\]', '', name)
    return name[:31]


def write_sheet(ws, rows: list[list[Any]]) -> None:
    """Write rows to a worksheet with full formatting."""
    headers = [h for _, h, _ in COLUMN_CONFIG]

    # Write header row
    for col_idx, header in enumerate(headers, 1):
        cell = ws.cell(row=1, column=col_idx, value=header)
        cell.font = HEADER_FONT
        cell.fill = HEADER_FILL
        cell.alignment = HEADER_ALIGNMENT

    # Write data rows
    for row_idx, row_data in enumerate(rows, 2):
        for col_idx, value in enumerate(row_data, 1):
            cell = ws.cell(row=row_idx, column=col_idx, value=value)
            cell.border = THIN_BORDER
            cell.alignment = Alignment(vertical='top', wrap_text=False)

            # Format dates
            _, _, value_type = COLUMN_CONFIG[col_idx - 1]
            if value_type == 'date' and value:
                cell.number_format = 'YYYY-MM-DD'
            elif value_type in ('number', 'formula_number') and isinstance(value, (int, float)):
                cell.number_format = '#,##0'

    # Auto-fit column widths
    for col_idx in range(1, len(headers) + 1):
        max_width = len(headers[col_idx - 1])
        for row_idx in range(2, min(len(rows) + 2, 50)):
            cell_value = ws.cell(row=row_idx, column=col_idx).value
            if cell_value:
                max_width = max(max_width, min(len(str(cell_value)), 50))
        ws.column_dimensions[get_column_letter(col_idx)].width = max_width + 2

    # Freeze header row
    ws.freeze_panes = 'A2'

    # Auto-filter
    if rows:
        ws.auto_filter.ref = f'A1:{get_column_letter(len(headers))}{len(rows) + 1}'


def main():
    if not os.path.exists(INPUT_FILE):
        print(f"ERROR: {INPUT_FILE} not found.")
        print("Run 'python scripts/fetch_notion_data.py' first.")
        return

    with open(INPUT_FILE, 'r', encoding='utf-8') as f:
        entries = json.load(f)

    print(f"Loaded {len(entries)} entries from {INPUT_FILE}")

    # Filter entries with a name
    valid_entries = []
    for e in entries:
        props = e.get('properties', {})
        nom = get_prop_value(props, 'Nom', 'title')
        if nom:
            valid_entries.append(e)

    print(f"Valid entries (with name): {len(valid_entries)}")

    # Extract all rows
    all_rows = [extract_row(e) for e in valid_entries]

    # Group by Stade de vie (column index 1)
    groups: dict[str, list[list[Any]]] = {}
    for row in all_rows:
        stade = row[1] or '(sans stade)'
        groups.setdefault(stade, []).append(row)

    print(f"Stade groups: {len(groups)}")
    for stade, rows in sorted(groups.items(), key=lambda x: -len(x[1])):
        print(f"  {stade}: {len(rows)} entries")

    # Create workbook
    wb = Workbook()

    # Sheet "Tous"
    ws_all = wb.active
    ws_all.title = 'Tous'
    write_sheet(ws_all, all_rows)
    print(f"\nSheet 'Tous': {len(all_rows)} rows")

    # One sheet per stade
    stade_order = [
        'En cours de prospection',
        'A relancer bad Timing',
        'Pass découverte 3 mois',
        '1er RDV planifié',
        'RDV Démo/Test à venir',
        'Test calé / en cours',
        'Offre avril',
        'Négo après test',
        'Validé signé',
        'Live',
        'KO 1er call',
        'KO après 1er RDV',
        'KO après RDV démo',
        'KO après Test',
        'KO après Ppale',
        'no icp',
    ]

    # Add stades in order, then any remaining
    added = set()
    for stade in stade_order:
        if stade in groups:
            sheet_name = sanitize_sheet_name(stade)
            ws = wb.create_sheet(title=sheet_name)
            write_sheet(ws, groups[stade])
            added.add(stade)
            print(f"  Sheet '{sheet_name}': {len(groups[stade])} rows")

    for stade, rows in sorted(groups.items(), key=lambda x: -len(x[1])):
        if stade not in added:
            sheet_name = sanitize_sheet_name(stade)
            ws = wb.create_sheet(title=sheet_name)
            write_sheet(ws, rows)
            print(f"  Sheet '{sheet_name}': {len(rows)} rows")

    # Save
    os.makedirs(os.path.dirname(OUTPUT_FILE), exist_ok=True)
    wb.save(OUTPUT_FILE)
    print(f"\n✅ Export saved to: {OUTPUT_FILE}")


if __name__ == '__main__':
    main()
