ALTER TABLE readmission_requests ADD COLUMN kind TEXT NOT NULL DEFAULT 'readmission';
ALTER TABLE pairs ADD COLUMN paused_at INTEGER;

UPDATE pairs SET paused_at=CAST(strftime('%s','now') AS INTEGER)
WHERE closed IS NULL AND deadline>CAST(strftime('%s','now') AS INTEGER)
AND EXISTS (SELECT 1 FROM participants p WHERE p.id IN (pairs.a,pairs.b) AND p.admission='changes');
