CREATE TABLE queued_pairs (
    id INTEGER PRIMARY KEY,
    season TEXT NOT NULL REFERENCES seasons(id),
    a INTEGER NOT NULL REFERENCES participants(id),
    b INTEGER NOT NULL REFERENCES participants(id),
    admin INTEGER NOT NULL,
    UNIQUE (season, a),
    UNIQUE (season, b),
    CHECK (a < b)
);

WITH places AS (
    SELECT season, participant, DENSE_RANK() OVER (PARTITION BY season ORDER BY balance DESC) AS place
    FROM final_ranking
)
UPDATE final_ranking
SET place = (SELECT p.place FROM places p
             WHERE p.season=final_ranking.season AND p.participant=final_ranking.participant);
