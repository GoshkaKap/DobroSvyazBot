-- Старый этап открытой регистрации становится сезоном с подбором после допуска.
INSERT OR IGNORE INTO roster(season, participant)
SELECT p.season, p.id
FROM participants p JOIN seasons s ON s.id=p.season
WHERE s.state='registration' AND p.admission='approved' AND p.status='inactive';

INSERT OR IGNORE INTO queue(participant, joined, auto_after)
SELECT p.id, COALESCE(p.approved_at, s.registration), COALESCE(p.approved_at, s.registration)
FROM participants p JOIN seasons s ON s.id=p.season
WHERE s.state='registration' AND p.admission='approved' AND p.status='inactive';

UPDATE participants SET status='queued'
WHERE status='inactive' AND id IN (
    SELECT p.id FROM participants p JOIN seasons s ON s.id=p.season
    WHERE s.state='registration' AND p.admission='approved'
);
UPDATE seasons SET state='running' WHERE state='registration';

ALTER TABLE seasons DROP COLUMN registration;
ALTER TABLE seasons DROP COLUMN start;
ALTER TABLE seasons DROP COLUMN end;
