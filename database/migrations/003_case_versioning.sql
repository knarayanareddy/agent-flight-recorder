-- Case versioning lineage: each case belongs to a family; new versions point to
-- the version they supersede and keep the family id.
ALTER TABLE afr.cases ADD COLUMN IF NOT EXISTS family_id uuid;
ALTER TABLE afr.cases ADD COLUMN IF NOT EXISTS parent_case_id uuid;
UPDATE afr.cases SET family_id = id WHERE family_id IS NULL;
ALTER TABLE afr.cases ALTER COLUMN family_id SET NOT NULL;
ALTER TABLE afr.cases ADD CONSTRAINT cases_family_fk
  FOREIGN KEY (project_id, family_id) REFERENCES afr.cases(project_id, id);
ALTER TABLE afr.cases ADD CONSTRAINT cases_parent_fk
  FOREIGN KEY (project_id, parent_case_id) REFERENCES afr.cases(project_id, id);
ALTER TABLE afr.cases ADD CONSTRAINT cases_family_version_unique
  UNIQUE (project_id, family_id, version);
CREATE INDEX cases_family_latest ON afr.cases(project_id, family_id, version DESC);
