-- Prévisualisation : entreprises PLMA 2026 sans aucun contact
SELECT co.id, co.name, co.country, co.domain_name
FROM crm_companies co
INNER JOIN crm_entity_tags et ON et.entity_id = co.id AND et.entity_type = 'company'
INNER JOIN crm_tags t ON t.id = et.tag_id AND t.label = 'PLMA 2026'
WHERE NOT EXISTS (
  SELECT 1 FROM crm_contacts c WHERE c.crm_company_id = co.id
)
ORDER BY co.name;

-- Suppression (cascade sur funnel_entries + entity_tags)
-- Lancer le SELECT ci-dessus d'abord pour vérifier le périmètre.
DELETE FROM crm_companies
WHERE id IN (
  SELECT co.id
  FROM crm_companies co
  INNER JOIN crm_entity_tags et ON et.entity_id = co.id AND et.entity_type = 'company'
  INNER JOIN crm_tags t ON t.id = et.tag_id AND t.label = 'PLMA 2026'
  WHERE NOT EXISTS (
    SELECT 1 FROM crm_contacts c WHERE c.crm_company_id = co.id
  )
);
