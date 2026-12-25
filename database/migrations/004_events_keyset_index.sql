-- Keyset pagination index for the events list ordering:
-- (received_at ASC, producer_id ASC, producer_seq ASC, id ASC) within a run.
-- Replaces events_run, whose trailing id column no longer matches the sort order.
DROP INDEX IF EXISTS afr.events_run;
CREATE INDEX IF NOT EXISTS events_run_keyset
  ON afr.events(project_id, run_id, received_at, producer_id, producer_seq, id);
