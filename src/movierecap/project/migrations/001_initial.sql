CREATE TABLE media_assets (
    id TEXT PRIMARY KEY NOT NULL,
    path TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    duration_us INTEGER NOT NULL CHECK (typeof(duration_us) = 'integer' AND duration_us > 0),
    start_us INTEGER NOT NULL CHECK (typeof(start_us) = 'integer'),
    fps_num INTEGER NOT NULL CHECK (fps_num > 0),
    fps_den INTEGER NOT NULL CHECK (fps_den > 0),
    variable_frame_rate INTEGER NOT NULL CHECK (variable_frame_rate IN (0, 1)),
    tracks TEXT NOT NULL,
    selected_audio_track INTEGER
);

CREATE TABLE film_project (
    id TEXT PRIMARY KEY NOT NULL,
    singleton INTEGER NOT NULL DEFAULT 1 UNIQUE CHECK (singleton = 1),
    title TEXT NOT NULL,
    film_id TEXT REFERENCES media_assets(id)
);

CREATE TABLE recap_versions (
    id TEXT PRIMARY KEY NOT NULL,
    project_id TEXT NOT NULL REFERENCES film_project(id),
    title TEXT NOT NULL,
    source_version_id TEXT REFERENCES recap_versions(id) ON DELETE SET NULL,
    fps_num INTEGER NOT NULL CHECK (fps_num > 0),
    fps_den INTEGER NOT NULL CHECK (fps_den > 0)
);

CREATE TABLE script_blocks (
    version_id TEXT NOT NULL REFERENCES recap_versions(id) ON DELETE CASCADE,
    id TEXT NOT NULL,
    position INTEGER NOT NULL CHECK (position >= 0),
    text TEXT NOT NULL,
    notes TEXT NOT NULL,
    source_intervals TEXT NOT NULL,
    text_version INTEGER NOT NULL CHECK (text_version > 0),
    is_intro INTEGER NOT NULL CHECK (is_intro IN (0, 1)),
    PRIMARY KEY (version_id, id)
);

CREATE TABLE takes (
    version_id TEXT NOT NULL,
    block_id TEXT NOT NULL,
    id TEXT NOT NULL,
    number INTEGER NOT NULL CHECK (number > 0),
    original_path TEXT NOT NULL,
    processed_path TEXT,
    sample_count INTEGER NOT NULL CHECK (typeof(sample_count) = 'integer' AND sample_count >= 0),
    sample_rate INTEGER NOT NULL CHECK (typeof(sample_rate) = 'integer' AND sample_rate > 0),
    selected INTEGER NOT NULL CHECK (selected IN (0, 1)),
    recorded_text TEXT,
    text_version INTEGER CHECK (text_version > 0),
    PRIMARY KEY (version_id, id),
    UNIQUE (version_id, block_id, id),
    UNIQUE (version_id, block_id, number),
    FOREIGN KEY (version_id, block_id) REFERENCES script_blocks(version_id, id) ON DELETE CASCADE
);

CREATE UNIQUE INDEX one_selected_take ON takes (version_id, block_id) WHERE selected = 1;

CREATE TABLE shots (
    id TEXT PRIMARY KEY NOT NULL,
    film_id TEXT NOT NULL REFERENCES media_assets(id),
    start_us INTEGER NOT NULL CHECK (start_us >= 0),
    end_us INTEGER NOT NULL CHECK (end_us > start_us),
    source TEXT NOT NULL,
    thumbnail_path TEXT
);

CREATE TABLE transcript_segments (
    id TEXT PRIMARY KEY NOT NULL,
    film_id TEXT NOT NULL REFERENCES media_assets(id),
    start_us INTEGER NOT NULL CHECK (start_us >= 0),
    end_us INTEGER NOT NULL CHECK (end_us > start_us),
    text TEXT NOT NULL,
    source TEXT NOT NULL
);

CREATE INDEX shots_by_film ON shots (film_id, start_us, id);
CREATE INDEX transcript_by_film ON transcript_segments (film_id, start_us, id);

CREATE TABLE timeline_clips (
    version_id TEXT NOT NULL,
    block_id TEXT NOT NULL,
    id TEXT NOT NULL,
    track TEXT NOT NULL,
    media_id TEXT REFERENCES media_assets(id),
    take_id TEXT,
    source_start_us INTEGER,
    source_end_us INTEGER,
    source_start_sample INTEGER,
    source_end_sample INTEGER,
    start_frame INTEGER NOT NULL CHECK (start_frame >= 0),
    end_frame INTEGER NOT NULL CHECK (end_frame > start_frame),
    locked INTEGER NOT NULL CHECK (locked IN (0, 1)),
    PRIMARY KEY (version_id, id),
    FOREIGN KEY (version_id, block_id) REFERENCES script_blocks(version_id, id) ON DELETE CASCADE,
    FOREIGN KEY (version_id, block_id, take_id) REFERENCES takes(version_id, block_id, id)
        ON DELETE CASCADE,
    CHECK (
        (source_start_us IS NULL AND source_end_us IS NULL AND media_id IS NULL)
        OR (source_start_us IS NOT NULL AND source_end_us IS NOT NULL AND media_id IS NOT NULL
            AND source_start_us >= 0 AND source_end_us > source_start_us)
    ),
    CHECK (
        (source_start_sample IS NULL AND source_end_sample IS NULL AND take_id IS NULL)
        OR (source_start_sample IS NOT NULL AND source_end_sample IS NOT NULL AND take_id IS NOT NULL
            AND source_start_sample >= 0 AND source_end_sample > source_start_sample)
    ),
    CHECK (media_id IS NULL OR take_id IS NULL)
);

CREATE TABLE exports (
    version_id TEXT NOT NULL REFERENCES recap_versions(id) ON DELETE CASCADE,
    id TEXT NOT NULL,
    fps_num INTEGER NOT NULL CHECK (fps_num > 0),
    fps_den INTEGER NOT NULL CHECK (fps_den > 0),
    clips TEXT NOT NULL,
    paths TEXT NOT NULL,
    handle_frames INTEGER NOT NULL CHECK (handle_frames >= 0),
    settings TEXT NOT NULL,
    PRIMARY KEY (version_id, id)
);

CREATE TABLE jobs (
    id TEXT PRIMARY KEY NOT NULL,
    version_id TEXT REFERENCES recap_versions(id) ON DELETE CASCADE,
    operation TEXT NOT NULL,
    inputs TEXT NOT NULL,
    parameters TEXT NOT NULL,
    model_version TEXT,
    progress REAL NOT NULL CHECK (progress BETWEEN 0.0 AND 1.0),
    state TEXT NOT NULL CHECK (
        state IN ('queued', 'running', 'pausing', 'paused', 'done', 'failed', 'cancelled')
    ),
    result TEXT NOT NULL,
    error TEXT
);
