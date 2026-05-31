-- Combien de contacts PLMA ont été créés au total ?
SELECT COUNT(*) AS total_contacts_plma
FROM crm_contacts c
INNER JOIN crm_entity_tags et ON et.entity_id = c.crm_company_id AND et.entity_type = 'company'
INNER JOIN crm_tags t ON t.id = et.tag_id AND t.label = 'PLMA 2026';

-- Combien de sociétés PLMA ont au moins 1 contact ?
SELECT COUNT(DISTINCT co.id) AS companies_with_contact
FROM crm_companies co
INNER JOIN crm_entity_tags et ON et.entity_id = co.id AND et.entity_type = 'company'
INNER JOIN crm_tags t ON t.id = et.tag_id AND t.label = 'PLMA 2026'
WHERE EXISTS (
  SELECT 1 FROM crm_contacts c WHERE c.crm_company_id = co.id
);

-- Détail par pays des sociétés PLMA avec contacts
SELECT co.country, COUNT(DISTINCT co.id) AS companies, COUNT(c.id) AS contacts
FROM crm_companies co
INNER JOIN crm_entity_tags et ON et.entity_id = co.id AND et.entity_type = 'company'
INNER JOIN crm_tags t ON t.id = et.tag_id AND t.label = 'PLMA 2026'
LEFT JOIN crm_contacts c ON c.crm_company_id = co.id
GROUP BY co.country
HAVING COUNT(c.id) > 0
ORDER BY contacts DESC;
