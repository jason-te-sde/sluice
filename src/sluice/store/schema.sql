CREATE TABLE IF NOT EXISTS sluice_tasks (task_id text PRIMARY KEY, created_at_ms bigint NOT NULL);
CREATE TABLE IF NOT EXISTS sluice_events (
  task_id text NOT NULL REFERENCES sluice_tasks, seq bigint NOT NULL, event_id text NOT NULL,
  epoch bigint NOT NULL, kind text NOT NULL, body text NOT NULL,
  PRIMARY KEY (task_id, seq), UNIQUE (task_id, event_id));
CREATE TABLE IF NOT EXISTS sluice_leases (
  task_id text PRIMARY KEY REFERENCES sluice_tasks, worker_id text NOT NULL,
  epoch bigint NOT NULL, expires_at_ms bigint NOT NULL);
CREATE TABLE IF NOT EXISTS sluice_approvals (
  approval_id text PRIMARY KEY, task_id text NOT NULL, request_id text NOT NULL,
  plan_hash text NOT NULL,
  approver text NOT NULL, decided_at_ms bigint NOT NULL, expires_at_ms bigint NOT NULL,
  plan text NOT NULL, revoked boolean NOT NULL DEFAULT false);
