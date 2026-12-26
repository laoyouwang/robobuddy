-- RoboBuddy gateway schema v2 (doc/07 v2.1 §7, P4 assets & delivery)
-- P4 adds generation metadata + delivery state to assets:
--   log_id          upload_logs.id backfilled ok=1 when generation succeeds (07 §7.1 step 4/5d)
--   style_tags      JSON array of style tags chosen for this version (AV-04)
--   superseded_at   when a newer ready version replaced this row (7-day file retention, 07 §7.1)
--   deliver_fails   consecutive asset_ack ok=false count (>=2 -> stop pushing, 07 §7.2)
--   delivered_at    last completed pack transfer (asset_ack ok=true)

ALTER TABLE assets ADD COLUMN log_id INTEGER;
ALTER TABLE assets ADD COLUMN style_tags TEXT;
ALTER TABLE assets ADD COLUMN superseded_at TEXT;
ALTER TABLE assets ADD COLUMN deliver_fails INTEGER NOT NULL DEFAULT 0;
ALTER TABLE assets ADD COLUMN delivered_at TEXT;
