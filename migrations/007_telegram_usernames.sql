ALTER TABLE users ADD COLUMN username TEXT COLLATE NOCASE;
ALTER TABLE users ADD COLUMN username_checked_at INTEGER;
CREATE UNIQUE INDEX users_username ON users(username) WHERE username IS NOT NULL;
