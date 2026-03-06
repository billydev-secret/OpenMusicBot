PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS schema_migrations (
    version INTEGER PRIMARY KEY,
    applied_at TEXT NOT NULL
);

INSERT OR IGNORE INTO schema_migrations (version, applied_at)
VALUES (1, CURRENT_TIMESTAMP);

CREATE TABLE IF NOT EXISTS guild_settings (
    guild_id INTEGER PRIMARY KEY,
    target_playlist_id TEXT,
    paused INTEGER NOT NULL DEFAULT 0 CHECK (paused IN (0, 1)),
    post_summaries INTEGER NOT NULL DEFAULT 1 CHECK (post_summaries IN (0, 1)),
    playlist_synced_at TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS watched_channels (
    guild_id INTEGER NOT NULL,
    channel_id INTEGER NOT NULL,
    added_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (guild_id, channel_id),
    FOREIGN KEY (guild_id) REFERENCES guild_settings (guild_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS spotify_tokens (
    guild_id INTEGER PRIMARY KEY,
    access_token TEXT NOT NULL,
    refresh_token TEXT NOT NULL,
    token_type TEXT NOT NULL DEFAULT 'Bearer',
    scope TEXT,
    expires_at TEXT NOT NULL,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (guild_id) REFERENCES guild_settings (guild_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS spotify_auth_states (
    state TEXT PRIMARY KEY,
    guild_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    expires_at TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (guild_id) REFERENCES guild_settings (guild_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS processed_messages (
    guild_id INTEGER NOT NULL,
    message_id INTEGER NOT NULL,
    channel_id INTEGER NOT NULL,
    status TEXT NOT NULL,
    processed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (guild_id, message_id),
    FOREIGN KEY (guild_id) REFERENCES guild_settings (guild_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS added_tracks (
    guild_id INTEGER NOT NULL,
    track_id TEXT NOT NULL,
    source TEXT NOT NULL,
    message_id INTEGER,
    added_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (guild_id, track_id),
    FOREIGN KEY (guild_id) REFERENCES guild_settings (guild_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS unmatched_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id INTEGER NOT NULL,
    channel_id INTEGER,
    message_id INTEGER,
    source_url TEXT NOT NULL,
    youtube_video_id TEXT,
    youtube_title TEXT,
    youtube_channel TEXT,
    candidate_track_id TEXT,
    candidate_name TEXT,
    candidate_artist TEXT,
    confidence REAL,
    reason TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    reviewed_at TEXT,
    reviewed_by INTEGER,
    FOREIGN KEY (guild_id) REFERENCES guild_settings (guild_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS audit_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id INTEGER NOT NULL,
    actor_user_id INTEGER,
    action TEXT NOT NULL,
    details TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (guild_id) REFERENCES guild_settings (guild_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_watched_channels_guild
    ON watched_channels (guild_id);

CREATE INDEX IF NOT EXISTS idx_processed_messages_guild
    ON processed_messages (guild_id, processed_at DESC);

CREATE INDEX IF NOT EXISTS idx_added_tracks_guild
    ON added_tracks (guild_id, added_at DESC);

CREATE INDEX IF NOT EXISTS idx_unmatched_guild_status
    ON unmatched_items (guild_id, status, created_at DESC);

CREATE INDEX IF NOT EXISTS idx_audit_guild
    ON audit_logs (guild_id, created_at DESC);

CREATE INDEX IF NOT EXISTS idx_spotify_auth_states_expiry
    ON spotify_auth_states (expires_at);
