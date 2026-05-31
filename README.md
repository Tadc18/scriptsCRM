# Scripts

## Synchronisation & Import

| Script | Usage | Description |
|--------|-------|-------------|
| `sync_notion.py` | `python3 scripts/sync_notion.py [--dry-run] [--skip-comments] [--force-refresh]` | **Sync unifiée Notion → Supabase**, idempotente, sans doublons. Détecte les nouveautés et les changements, met à jour ce qui doit l'être, et **protège les données modifiées dans le CRM** (cartes déplacées, relances replanifiées). Voir détail ci-dessous. |
| `sync_follow_up_from_notion.py` | `python3 scripts/sync_follow_up_from_notion.py [--dry-run] [--force-refresh]` | **Sync dates de relance Notion → `crm_funnel_entries.follow_up_date`**. Compare par nom d'entreprise, met à jour le funnel entry. Le trigger 077 propage automatiquement vers `crm_companies.to_follow_up_at`. |
| `sync_follow_up_dates.py` | `python3 scripts/sync_follow_up_dates.py [--dry-run] [--force-refresh]` | (ancien) Sync dates de relance Notion → funnel + companies. Remplacé par `sync_follow_up_from_notion.py`. |
| `import_notion.py` | `python3 scripts/import_notion.py` | Import initial prospection depuis Notion (entreprises, contacts, funnel, activités). |
| `import_notion_comments.py` | `python3 scripts/import_notion_comments.py` | Importe les commentaires Notion vers crm_comments. |
| `import_notion_providers.py` | `python3 scripts/import_notion_providers.py --dry-run` | Import/sync fournisseurs depuis Notion. Synchronise contacté, snoozé, caché + commentaires. |
| `import_notion_provider_comments.py` | `python3 scripts/import_notion_provider_comments.py [--dry-run]` | Importe les commentaires Notion de la base fournisseurs avec attribution d'auteur. |
| `import_notion_uk.py` | `python3 scripts/import_notion_uk.py` | Import Notion version UK. |
| `fetch_notion_data.py` | `python3 scripts/fetch_notion_data.py` | Fetch toutes les pages Notion prospection et sauvegarde en `notion_data.json`. |
| `assign_notion_comment_authors.py` | `python3 scripts/assign_notion_comment_authors.py [--dry-run]` | Assigne les auteurs (crm_users) aux commentaires Notion existants via email. |

## `sync_follow_up_from_notion.py` — sync dates de relance

Script dédié pour aligner les dates de relance du CRM sur Notion.

### Flags

| Flag | Effet |
|------|-------|
| `--dry-run` | Affiche les changements sans écrire en base. |
| `--force-refresh` | Re-fetche depuis l'API Notion (sinon utilise le cache local). |

### Fonctionnement

1. Charge les pages Notion (cache `notion_relance_cache.json` ou `notion_data.json`)
2. Indexe les entreprises Notion par nom normalisé
3. Pour chaque funnel entry `is_current=true` du funnel principal, compare `follow_up_date` avec Notion "A relancer le"
4. Si différent → met à jour `crm_funnel_entries.follow_up_date`
5. Le trigger SQL `077_sync_follow_up_to_company` propage vers `crm_companies.to_follow_up_at`

### Workflow normal

```bash
# Prévisualiser
python3 scripts/sync_follow_up_from_notion.py --dry-run

# Appliquer
python3 scripts/sync_follow_up_from_notion.py

# Forcer un refresh Notion (~3-4 min)
python3 scripts/sync_follow_up_from_notion.py --force-refresh --dry-run
```

## `sync_notion.py` — sync complète Notion → CRM

Script unifié qui remplace l'enchaînement historique
`fetch_notion_data.py` → `import_notion.py` → `import_notion_comments.py` →
`backfill_rdv_dates.py` → `backfill_lost_at_stage.py`.

### Flags

| Flag | Effet |
|------|-------|
| `--dry-run` | Simule le sync sans aucune écriture en base. Affiche le résumé. |
| `--skip-comments` | Ne fetche pas les commentaires Notion (gain de ~5 min). Utile pour itérer rapidement. |
| `--force-refresh` | Re-fetche depuis l'API Notion même si `notion_data.json` est présent. |

Sans flag : utilise le cache `notion_data.json` s'il existe, écrit en base.

### Workflow normal

```bash
# 1. Rafraîchir le cache Notion (1-2 min)
python3 scripts/fetch_notion_data.py

# 2. Prévisualiser ce qui changerait (sans toucher la base)
python3 scripts/sync_notion.py --dry-run --skip-comments

# 3. Lancer le sync complet
python3 scripts/sync_notion.py
```

### Tables synchronisées

| Table | Source Notion | Clé de dédup |
|-------|---------------|--------------|
| `crm_companies` | Page entière | `notion_id` (fallback nom unique) |
| `crm_contacts` | Champ `Acheteur` + `name` | `first_name + last_name` par company |
| `crm_funnel_entries` | `Stade de vie` | `crm_company_id + is_current=true` |
| `crm_activities` (RDV + Démo) | `1er RDV`, `RDV Démo` + `CR de Démo` | `type + channel + date + subject` |
| `crm_recordings` | `CR de call (Phatom)` | `crm_company_id + title` (préfixe `Call prospection -`) |
| `crm_test_accounts` | `Test planifié`, `Test effectué` | `crm_company_id` |
| `crm_comments` | API Notion comments | `external_id` |
| `crm_entity_tags` | Tag `Notion` + tags KO | `(entity_type, entity_id, tag_id)` |
| `crm_users` | `NOTION_USERS` (mapping hardcodé) | `email` |

### Garanties (idempotence)

- **Aucun doublon** : matching deterministe par clés stables, ré-exécutable à volonté.
- **Détection des changements** : seuls les champs réellement modifiés sont mis à jour.
- **Protections CRM** (priorité au CRM si plus récent que Notion) :
  - `funnel.stage`, `funnel.funnel_column_id`, `funnel.follow_up_date` si `entered_stage_at > Notion last_edited_time`
  - `funnel.follow_up_date` jamais downgradé (CRM date future > Notion date passée)
  - `funnel.test_start_date` non écrasé si CRM en a une et Notion vide
  - `prod_company_status` jamais downgradé (rang `client > test > None`)
  - `test_status` `termine` ou `converti` jamais downgradé en `planifie`
  - `recording.created_by` jamais écrasé si déjà défini
  - Companies `archived_at` totalement skippées
  - **Champs purement CRM jamais touchés** : `funnel.current_outcome`, `funnel.current_step_index`, `funnel.previous_outcome`, `funnel.previous_step_index`, `contact.lead_status`
- **KO tags retirés** quand la carte sort du KO (plus de tags zombies).
- **Body update** : si `CR de Démo` change dans Notion, l'`activities.body` est mis à jour (whitespace-normalized).
- **Validation au démarrage** : si un slug funnel mappé n'existe pas en CRM, le script s'arrête.

### Mapping Notion → CRM (référence)

- `Nom` → `companies.name`
- `Email` / `Phone` → `companies.email` / `companies.phone`
- `MRR` / `ARR` / `CA` / `Montant facturé` → `companies.mrr` / `arr` / `revenue` / `total_billed` + `funnel.amount_estimated = MRR × 12`
- `Stade de vie` → `funnel.stage` + `funnel.funnel_column_id` + `companies.lifecycle_stage`
  - `KO ...` / `no icp` → `funnel.lost_at_stage` + tag KO
- `Type de compte` (`Grand` / `Moyen` / `Petit`) → `companies.account_type`
- `Industriel/ Trader` → `companies.company_category`
- `Appréciation globale` (`OK` / `Bof` / `KO`) → `companies.global_appreciation` + `test_outcome`
- `A relancer le` → `companies.to_follow_up_at` + `funnel.follow_up_date` + `funnel.original_follow_up_date` (à la création)
- `Next step` → `companies.next_step`
- `Suivi des discussions / commentaires` → `companies.discussion_notes`
- `Offre à soumettre` (`PE gratuite` / `Sans engagement`) → `funnel.offer_type` + `companies.offer_to_submit`
- `🚨 Raison de l'échec test` → `companies.loss_reason` + `funnel.loss_reason`
- `Date de contrat` → `companies.contract_signed_at`
- `1er RDV` → `companies.first_rdv_at` + activity `rdv`
- `RDV Démo` → `companies.demo_at` + activity `demo`
- `CR de Démo` → activity `demo.body`
- `CR de call (Phatom)` → `crm_recordings` (titre `Call prospection - {nom}`)
- `Test planifié` / `Test effectué` → `test_accounts.test_status` + `test_start_at`
- `Acheteur` / `name` (parsé) → `crm_contacts`
- `Qui fait la première touche` / `Qui a fait le rdv` → `owner_id`
- `Démonstrateur` → `funnel.secondary_owner_id`

### Champs Notion ignorés (volontairement)

- `Last edited time` (formule auto, métadonnée)
- `Stade` (formule dérivée redondante de `Stade de vie`)

## Sync manuelle (cURL)

```bash
# Sync AOs (BigQuery → Supabase)
curl -X POST http://localhost:3333/api/cron/sync-aos -H "Authorization: Bearer 26f7fe8ee64c28798bb8edcf84d6fb75d2a55f612e62dc55e09939911460eb77"

# Sync Fournisseurs (BigQuery → Supabase)
curl -X POST http://localhost:3333/api/cron/sync-providers -H "Authorization: Bearer 26f7fe8ee64c28798bb8edcf84d6fb75d2a55f612e62dc55e09939911460eb77"
```

## Import PLMA

| Script | Description |
|--------|-------------|
| `import_plma_2026.py` | Import fournisseurs salon PLMA 2026. |
| `import_plma_contacts_only.py` | Import contacts PLMA uniquement (sans créer d'entreprises). |

## Backfill & Maintenance

| Script | Description |
|--------|-------------|
| `backfill_lost_at_stage.py` | Backfill `lost_at_stage` pour les entrées funnel KO. |
| `backfill_rdv_dates.py` | Backfill dates RDV depuis Notion vers funnel entries. |

## Export & Utilitaires

| Script | Description |
|--------|-------------|
| `export_notion_xlsx.py` | Export données Notion en fichier Excel. |
| `list_comment_authors.py` | Liste les auteurs uniques des commentaires Notion. |
| `test_supabase_insert.py` | Test d'insertion Supabase (validation connexion). |
| `test_import_one_per_column.py` | Test import: 1 company par colonne funnel. `--cleanup` pour supprimer. |

## Fichiers SQL (requêtes manuelles)

| Fichier | Description |
|---------|-------------|
| `check_plma_contacts.sql` | Vérifie les contacts PLMA importés. |
| `cleanup_plma_no_contacts.sql` | Nettoyage entreprises PLMA sans contacts. |
| `tag_plma_contacts.sql` | Tag les contacts PLMA. |
