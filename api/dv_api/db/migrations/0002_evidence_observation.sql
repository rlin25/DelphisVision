-- DV-078: Hindsight's current belief (the consolidated observation text) on each evidence row.
ALTER TABLE decision_evidence ADD COLUMN observation text;
