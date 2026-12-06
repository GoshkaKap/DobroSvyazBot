CREATE TABLE readmission_requests (
    id INTEGER PRIMARY KEY,
    season TEXT NOT NULL REFERENCES seasons(id),
    telegram_id INTEGER NOT NULL REFERENCES users(telegram_id),
    profile TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','approved','denied'))
);
CREATE UNIQUE INDEX readmission_pending_user ON readmission_requests(season,telegram_id) WHERE status='pending';
