ALTER TABLE seasons ADD COLUMN series TEXT;
ALTER TABLE seasons ADD COLUMN sequence INTEGER NOT NULL DEFAULT 1;
UPDATE seasons SET series=id;
CREATE UNIQUE INDEX season_series_sequence ON seasons(series,sequence);
