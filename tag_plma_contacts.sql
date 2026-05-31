-- Ajoute le tag "PLMA 2026" sur tous les contacts dont la société a ce tag
INSERT INTO crm_entity_tags (tag_id, entity_type, entity_id)
SELECT
  t.id,
  'contact',
  c.id
FROM crm_contacts c
INNER JOIN crm_entity_tags et ON et.entity_id = c.crm_company_id AND et.entity_type = 'company'
INNER JOIN crm_tags t ON t.id = et.tag_id AND t.label = 'PLMA 2026'
WHERE NOT EXISTS (
  SELECT 1 FROM crm_entity_tags et2
  WHERE et2.entity_id = c.id
    AND et2.entity_type = 'contact'
    AND et2.tag_id = t.id
);
