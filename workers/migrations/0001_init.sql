-- BreezeBot hosted backend: initial schema.
--
-- Times are Unix seconds (INTEGER) unless a column says otherwise. The two
-- exceptions are timestamps the engine reads back with their UTC offset
-- (window state, indoor reading, history), which are ISO 8601 TEXT.
--
-- Everything a user owns hangs off users(id) with ON DELETE CASCADE, so
-- deleting the account row removes the lot. D1 enforces foreign keys.

CREATE TABLE users (
    id          TEXT PRIMARY KEY,
    -- Lower-cased and trimmed. One account per address.
    email       TEXT NOT NULL UNIQUE,
    name        TEXT,
    created_at  INTEGER NOT NULL
);

-- A way of signing in. `subject` is the stable user id the provider issues
-- (the `sub` claim) for Google and Apple, and the email address for magic links.
CREATE TABLE identities (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id     TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    provider    TEXT NOT NULL CHECK (provider IN ('google', 'apple', 'magic_link')),
    subject     TEXT NOT NULL,
    created_at  INTEGER NOT NULL,
    UNIQUE (provider, subject)
);
CREATE INDEX identities_user_idx ON identities (user_id);

-- Only the SHA-256 of the cookie value is stored, so a copy of this table
-- cannot be used to sign in as anyone.
CREATE TABLE sessions (
    token_hash  TEXT PRIMARY KEY,
    user_id     TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_at  INTEGER NOT NULL,
    expires_at  INTEGER NOT NULL
);
CREATE INDEX sessions_user_idx ON sessions (user_id);
CREATE INDEX sessions_expires_idx ON sessions (expires_at);

-- Emailed sign-in links. Hash only, 24 hours, single use. Not tied to a
-- user: the address may not have an account yet.
CREATE TABLE magic_links (
    token_hash  TEXT PRIMARY KEY,
    email       TEXT NOT NULL,
    created_at  INTEGER NOT NULL,
    expires_at  INTEGER NOT NULL,
    used_at     INTEGER
);
CREATE INDEX magic_links_expires_idx ON magic_links (expires_at);
CREATE INDEX magic_links_email_idx ON magic_links (email);

-- A pending offer to attach a Google or Apple sign-in to an existing account
-- with the same email. Hash only, 15 minutes, single use.
CREATE TABLE link_requests (
    token_hash  TEXT PRIMARY KEY,
    user_id     TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    provider    TEXT NOT NULL CHECK (provider IN ('google', 'apple')),
    subject     TEXT NOT NULL,
    created_at  INTEGER NOT NULL,
    expires_at  INTEGER NOT NULL,
    used_at     INTEGER
);
CREATE INDEX link_requests_expires_idx ON link_requests (expires_at);

-- The settings document (see Preferences in docs/API.md), one JSON object per user.
-- The version goes up by one on every save. A save names the version it
-- started from, so two saves that overlap cannot silently undo each other.
CREATE TABLE preferences (
    user_id     TEXT PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    document    TEXT NOT NULL,
    version     INTEGER NOT NULL DEFAULT 0,
    updated_at  INTEGER NOT NULL
);

-- What the engine remembers about a house between polls, plus the manually
-- entered indoor temperature.
CREATE TABLE user_state (
    user_id         TEXT PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    -- 1 once a location is saved. The cron job only polls active users.
    -- Kept here, next to last_polled_at, so one index serves that query.
    active          INTEGER NOT NULL DEFAULT 0,
    onboarded       INTEGER NOT NULL DEFAULT 0,
    last_polled_at  INTEGER,
    -- open, close or NULL: the last thing the user was told to do.
    last_action     TEXT,
    last_action_at  TEXT,
    open_windows    TEXT NOT NULL DEFAULT '[]',
    away_since      TEXT,
    indoor_temp_f   REAL,
    indoor_temp_at  TEXT,
    -- Signature of the newest history row, so the cron job can tell a
    -- repeated recommendation from a new one without reading `decisions`.
    last_signature  TEXT
);
CREATE INDEX user_state_poll_idx ON user_state (active, last_polled_at);

-- A browser push endpoint belongs to one account at a time. If someone else
-- signs in on the same browser and subscribes, the row moves to them.
CREATE TABLE push_subscriptions (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id     TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    endpoint    TEXT NOT NULL UNIQUE,
    p256dh      TEXT NOT NULL,
    auth        TEXT NOT NULL,
    created_at  INTEGER NOT NULL
);
CREATE INDEX push_subscriptions_user_idx ON push_subscriptions (user_id);

-- Decision history: one row per change in the recommendation, or per
-- notification sent.
CREATE TABLE decisions (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id     TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    ts          TEXT NOT NULL,
    ts_epoch    INTEGER NOT NULL,
    action      TEXT NOT NULL,
    cause       TEXT,
    title       TEXT,
    reason      TEXT,
    windows     TEXT NOT NULL DEFAULT '[]',
    indoor_f    REAL,
    outdoor_f   REAL,
    notified    INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX decisions_user_ts_idx ON decisions (user_id, ts_epoch);
CREATE INDEX decisions_ts_idx ON decisions (ts_epoch);

-- Fixed-window counters. `key` is a scope name followed by the SHA-256 of the
-- email, IP or user id, so no address is stored in the clear.
CREATE TABLE rate_limits (
    key           TEXT PRIMARY KEY,
    window_start  INTEGER NOT NULL,
    count         INTEGER NOT NULL,
    expires_at    INTEGER NOT NULL
);
CREATE INDEX rate_limits_expires_idx ON rate_limits (expires_at);
