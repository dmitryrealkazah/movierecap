CREATE TABLE script_imports (
    version_id TEXT PRIMARY KEY NOT NULL REFERENCES recap_versions(id) ON DELETE CASCADE,
    path TEXT NOT NULL,
    markdown TEXT NOT NULL,
    revision INTEGER NOT NULL CHECK (revision > 0)
);

ALTER TABLE script_blocks ADD COLUMN archived INTEGER NOT NULL DEFAULT 0 CHECK (archived IN (0, 1));
ALTER TABLE script_blocks ADD COLUMN imported TEXT;
