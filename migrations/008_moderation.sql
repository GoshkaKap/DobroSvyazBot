ALTER TABLE participants ADD COLUMN moderation_version INTEGER NOT NULL DEFAULT 1;
ALTER TABLE participants ADD COLUMN moderation_approved INTEGER NOT NULL DEFAULT 0;
