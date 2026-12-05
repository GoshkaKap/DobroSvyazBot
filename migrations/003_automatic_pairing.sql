ALTER TABLE seasons ADD COLUMN next_pairing INTEGER;

-- Раньше открытие приёма сразу помечало сезон как запущенный.
-- Если ни одной пары ещё не выдавали, новый старт остаётся за администратором.
UPDATE seasons AS s SET state='preparation'
WHERE s.state='running' AND NOT EXISTS (SELECT 1 FROM pairs p WHERE p.season=s.id);

DELETE FROM queue WHERE participant IN (
    SELECT p.id FROM participants p JOIN seasons s ON s.id=p.season WHERE s.state='preparation'
);
DELETE FROM roster WHERE season IN (SELECT id FROM seasons WHERE state='preparation');
UPDATE participants SET status='inactive'
WHERE status='queued' AND season IN (SELECT id FROM seasons WHERE state='preparation');

-- Анкеты, ожидавшие обычного одобрения, принимаются автоматически.
-- Анкеты, возвращённые администратором на правку, сохраняют свой статус.
UPDATE participants SET admission='approved', approved_at=COALESCE(approved_at, CAST(strftime('%s','now') AS INTEGER))
WHERE admission='pending' AND status NOT IN ('dq','exited');

UPDATE participants AS previous SET status='inactive'
WHERE previous.status='completed' AND previous.season IN (SELECT id FROM seasons WHERE state='running')
AND EXISTS (
    SELECT 1 FROM participants p LEFT JOIN roster r ON r.season=p.season AND r.participant=p.id
    WHERE p.season=previous.season AND p.admission='approved'
    AND p.status NOT IN ('dq','exited','ended') AND r.participant IS NULL
);

INSERT OR IGNORE INTO roster(season, participant)
SELECT p.season,p.id FROM participants p JOIN seasons s ON s.id=p.season
WHERE s.state='running' AND p.admission='approved' AND p.status NOT IN ('dq','exited','ended');

INSERT OR IGNORE INTO queue(participant, joined, auto_after)
SELECT p.id,COALESCE(p.approved_at, CAST(strftime('%s','now') AS INTEGER)),0
FROM participants p JOIN seasons s ON s.id=p.season
WHERE s.state='running' AND p.admission='approved' AND p.status IN ('inactive','queued');

UPDATE participants SET status='queued'
WHERE status='inactive' AND id IN (SELECT participant FROM queue);
