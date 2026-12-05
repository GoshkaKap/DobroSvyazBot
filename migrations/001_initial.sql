CREATE TABLE seasons (
    id TEXT PRIMARY KEY, registration INTEGER NOT NULL, start INTEGER NOT NULL, end INTEGER NOT NULL,
    zone TEXT NOT NULL, version TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'preparation'
);
CREATE TABLE banks (
    season TEXT NOT NULL REFERENCES seasons(id), version TEXT NOT NULL, phrases TEXT NOT NULL,
    PRIMARY KEY (season, version)
);
CREATE TABLE users (
    telegram_id INTEGER PRIMARY KEY, created_at INTEGER NOT NULL, deliverable INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE participants (
    id INTEGER PRIMARY KEY, season TEXT NOT NULL REFERENCES seasons(id),
    telegram_id INTEGER NOT NULL REFERENCES users(telegram_id),
    name TEXT NOT NULL, class TEXT NOT NULL, alias TEXT NOT NULL, alias_key TEXT, description TEXT NOT NULL,
    description_key TEXT NOT NULL, admission TEXT NOT NULL, approved_at INTEGER,
    status TEXT NOT NULL DEFAULT 'inactive', absent_until INTEGER, last_skip INTEGER,
    UNIQUE (season, telegram_id), UNIQUE (season, alias_key), UNIQUE (season, description_key)
);
CREATE TABLE roster (
    season TEXT NOT NULL REFERENCES seasons(id), participant INTEGER NOT NULL REFERENCES participants(id),
    PRIMARY KEY (season, participant)
);
CREATE TABLE queue (
    participant INTEGER PRIMARY KEY REFERENCES participants(id), joined INTEGER NOT NULL,
    auto_after INTEGER NOT NULL
);
CREATE TABLE pairs (
    id INTEGER PRIMARY KEY, season TEXT NOT NULL REFERENCES seasons(id),
    a INTEGER NOT NULL REFERENCES participants(id), b INTEGER NOT NULL REFERENCES participants(id),
    created INTEGER NOT NULL, deadline INTEGER NOT NULL, closed INTEGER,
    outcome TEXT, actor INTEGER REFERENCES participants(id), manual INTEGER NOT NULL,
    block_repeat INTEGER NOT NULL DEFAULT 0, repeat_at INTEGER,
    bank_version TEXT NOT NULL,
    FOREIGN KEY (season, bank_version) REFERENCES banks(season, version),
    CHECK (a < b)
);
CREATE INDEX pair_history ON pairs(season, a, b);
CREATE INDEX pair_b_history ON pairs(season, b);
CREATE INDEX pair_deadlines ON pairs(season, deadline) WHERE closed IS NULL;
CREATE TABLE assignments (
    pair INTEGER NOT NULL REFERENCES pairs(id), participant INTEGER NOT NULL REFERENCES participants(id),
    description TEXT NOT NULL, phrase TEXT NOT NULL, options TEXT NOT NULL,
    correct TEXT NOT NULL, answer TEXT, answered INTEGER,
    start_successes INTEGER NOT NULL, start_balance INTEGER NOT NULL, penalty INTEGER NOT NULL,
    PRIMARY KEY (pair, participant)
);
CREATE INDEX assignment_history ON assignments(participant, pair);
CREATE TABLE active_slots (
    participant INTEGER PRIMARY KEY REFERENCES participants(id), pair INTEGER NOT NULL REFERENCES pairs(id)
);
CREATE TABLE ledger (
    pair INTEGER NOT NULL, participant INTEGER NOT NULL, delta INTEGER NOT NULL, happened INTEGER NOT NULL,
    PRIMARY KEY (pair, participant), FOREIGN KEY (pair, participant) REFERENCES assignments(pair, participant)
);
CREATE TABLE final_ranking (
    season TEXT NOT NULL REFERENCES seasons(id), participant INTEGER NOT NULL REFERENCES participants(id),
    alias TEXT NOT NULL, balance INTEGER NOT NULL, place INTEGER NOT NULL, completed INTEGER NOT NULL,
    PRIMARY KEY (season, participant)
);
CREATE TABLE audit (
    id INTEGER PRIMARY KEY, season TEXT NOT NULL REFERENCES seasons(id), admin INTEGER NOT NULL,
    action TEXT NOT NULL, target INTEGER NOT NULL, reason TEXT NOT NULL, happened INTEGER NOT NULL,
    result TEXT NOT NULL
);
CREATE TABLE outbox (
    id INTEGER PRIMARY KEY, season TEXT NOT NULL REFERENCES seasons(id), kind TEXT NOT NULL,
    recipient INTEGER NOT NULL REFERENCES users(telegram_id), object_id INTEGER NOT NULL,
    event_key TEXT NOT NULL UNIQUE, payload TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending',
    retries INTEGER NOT NULL DEFAULT 0, next_attempt INTEGER NOT NULL,
    admin INTEGER, error TEXT, delivered_at INTEGER, part INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX outbox_delivery ON outbox(status, next_attempt, id);
CREATE TABLE updates (
    id INTEGER PRIMARY KEY, processed INTEGER NOT NULL, status TEXT NOT NULL DEFAULT 'processed'
);
CREATE TABLE dialogs (
    season TEXT NOT NULL REFERENCES seasons(id), user INTEGER NOT NULL REFERENCES users(telegram_id),
    step TEXT NOT NULL, data TEXT NOT NULL, nonce TEXT NOT NULL, PRIMARY KEY (season, user)
);
CREATE TABLE limits (
    user INTEGER NOT NULL, kind TEXT NOT NULL, bucket INTEGER NOT NULL, hits INTEGER NOT NULL,
    PRIMARY KEY (user, kind)
);
