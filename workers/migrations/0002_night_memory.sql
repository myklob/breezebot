-- More of what the engine remembers about a night (see WindowState and
-- IndoorEstimate in engine/engine.ts). Columns are only added, so existing
-- rows and the previous version of the Workers both keep working.

-- The hour the last "open" named, if it was still ahead when it was sent.
ALTER TABLE user_state ADD COLUMN opens_at TEXT;
-- The last "close" that was sent, for some of the windows or all of them.
ALTER TABLE user_state ADD COLUMN last_close_cause TEXT;
ALTER TABLE user_state ADD COLUMN last_close_at TEXT;
-- Where the indoor temperature has probably got to since it was typed in,
-- and which reading that was worked out from.
ALTER TABLE user_state ADD COLUMN indoor_estimate_f REAL;
ALTER TABLE user_state ADD COLUMN indoor_estimate_at TEXT;
ALTER TABLE user_state ADD COLUMN indoor_estimate_typed_f REAL;
ALTER TABLE user_state ADD COLUMN indoor_estimate_typed_at TEXT;

-- The hour an "open" named, when it was sent ahead of time.
ALTER TABLE decisions ADD COLUMN open_at TEXT;
