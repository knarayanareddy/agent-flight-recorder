#!/usr/bin/env bash
# Fail-closed PostgreSQL 16 backup/restore check.
#
# Required env:
#   AFR_TEST_DATABASE_URL   source database (libpq URL)
# Optional env:
#   AFR_RESTORE_DATABASE_URL  restore target; defaults to source URL with the
#                              database name replaced by "afr_restore".
#
# Applies every database/migrations/*.sql in sorted order to the source
# database, seeds minimal rows, dumps with pg_dump, restores with pg_restore,
# then compares table sets and row counts, and checks the restored schema
# accepts an insert. Exits 0 only when every check passes.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
MIGRATION_DIR="$ROOT_DIR/database/migrations"

die() {
  printf 'backup_restore_check: ERROR: %s\n' "$*" >&2
  exit 1
}

mask_url() {
  sed -E 's#(://)[^@/]+@#\1***@#' <<<"$1"
}

replace_db_name() {
  local url="$1" newdb="$2"
  if [[ "$url" =~ ^(.*)/[^/?]+(\?.*)?$ ]]; then
    printf '%s/%s%s' "${BASH_REMATCH[1]}" "$newdb" "${BASH_REMATCH[2]:-}"
  else
    return 1
  fi
}

db_name_from_url() {
  local url="${1%%\?*}"
  printf '%s' "${url##*/}"
}

SOURCE_URL="${AFR_TEST_DATABASE_URL:-}"
if [[ -z "$SOURCE_URL" ]]; then
  die "AFR_TEST_DATABASE_URL is not set"
fi

RESTORE_URL="${AFR_RESTORE_DATABASE_URL:-}"
if [[ -z "$RESTORE_URL" ]]; then
  RESTORE_URL="$(replace_db_name "$SOURCE_URL" afr_restore)" \
    || die "cannot derive restore URL from source URL"
fi
RESTORE_DB="$(db_name_from_url "$RESTORE_URL")"
if [[ ! "$RESTORE_DB" =~ ^[A-Za-z0-9_]+$ ]]; then
  die "restore database name must be a simple identifier ([A-Za-z0-9_]+)"
fi

MAINT_URL="$(replace_db_name "$SOURCE_URL" postgres)" \
  || die "cannot derive maintenance URL from source URL"

for tool in psql pg_dump pg_restore; do
  command -v "$tool" >/dev/null 2>&1 || die "required tool not found: $tool"
done

[[ -d "$MIGRATION_DIR" ]] || die "migration directory not found: $MIGRATION_DIR"

if ! psql "$SOURCE_URL" -Atqc 'SELECT 1' >/dev/null 2>&1; then
  die "source database is not reachable: $(mask_url "$SOURCE_URL")"
fi
if ! psql "$MAINT_URL" -Atqc 'SELECT 1' >/dev/null 2>&1; then
  die "maintenance connection is not reachable: $(mask_url "$MAINT_URL")"
fi

mapfile -t MIGRATIONS < <(find "$MIGRATION_DIR" -maxdepth 1 -type f -name '*.sql' | LC_ALL=C sort)
if [[ "${#MIGRATIONS[@]}" -eq 0 ]]; then
  die "no migration files found in $MIGRATION_DIR"
fi

TMP_DIR="$(mktemp -d)"
cleanup() {
  rm -rf "$TMP_DIR"
}
trap cleanup EXIT

DUMP_FILE="$TMP_DIR/afr_backup.dump"

echo "backup_restore_check: resetting source schemas and applying ${#MIGRATIONS[@]} migration(s)"
psql "$SOURCE_URL" -v ON_ERROR_STOP=1 -q -c \
  'DROP SCHEMA IF EXISTS core, afr, skb, evf CASCADE;' \
  >/dev/null || die "failed to reset source schemas"

for migration in "${MIGRATIONS[@]}"; do
  echo "backup_restore_check: applying $(basename "$migration")"
  psql "$SOURCE_URL" -v ON_ERROR_STOP=1 -q -f "$migration" >/dev/null \
    || die "migration failed: $(basename "$migration")"
done

echo "backup_restore_check: seeding source data"
psql "$SOURCE_URL" -v ON_ERROR_STOP=1 -q >/dev/null <<'SQL' || die "seed failed"
SELECT set_config('baseline.organization_id', '00000000-0000-4000-8000-000000000001', false);
SELECT set_config('baseline.project_id', '00000000-0000-4000-8000-000000000100', false);
INSERT INTO core.organizations (id, name) VALUES
  ('00000000-0000-4000-8000-000000000001', 'restore-check-org');
INSERT INTO core.users (id, issuer, subject) VALUES
  ('00000000-0000-4000-8000-000000000002', 'restore-check-idp', 'restore-check-subject');
INSERT INTO core.memberships (organization_id, user_id, org_role) VALUES
  ('00000000-0000-4000-8000-000000000001', '00000000-0000-4000-8000-000000000002', 'admin');
INSERT INTO core.projects (id, organization_id, name) VALUES
  ('00000000-0000-4000-8000-000000000100', '00000000-0000-4000-8000-000000000001', 'restore-check-project');
INSERT INTO afr.runs (id, project_id, state, revision, event_count, completeness, verified_outcome)
VALUES
  ('00000000-0000-4000-8000-000000000300', '00000000-0000-4000-8000-000000000100',
   'recording', 1, 1, '{}', 'unscored');
INSERT INTO afr.events
  (id, project_id, run_id, producer_id, producer_seq, event_type, observed_at,
   payload_sha256, envelope)
VALUES
  ('00000000-0000-4000-8000-000000000400', '00000000-0000-4000-8000-000000000100',
   '00000000-0000-4000-8000-000000000300', 'restore-check', 0, 'run.started', now(),
   'sha', '{}'::jsonb);
INSERT INTO afr.cases
  (id, project_id, run_id, version, run_revision, manifest_sha256, definition, family_id)
VALUES
  ('00000000-0000-4000-8000-000000000500', '00000000-0000-4000-8000-000000000100',
   '00000000-0000-4000-8000-000000000300', 1, 1,
   'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa',
   '{"run_id":"00000000-0000-4000-8000-000000000300","run_revision":1,"name":"restore-check","mode":"recorded","checks":[{"kind":"json_equals","path":"/ok","expected":true}],"fixture_artifact_ids":[]}'::jsonb,
   '00000000-0000-4000-8000-000000000500');
SQL

echo "backup_restore_check: recreating restore database '$RESTORE_DB'"
psql "$MAINT_URL" -v ON_ERROR_STOP=1 -q -c \
  "DROP DATABASE IF EXISTS \"$RESTORE_DB\" WITH (FORCE);" >/dev/null \
  || die "failed to drop restore database"
psql "$MAINT_URL" -v ON_ERROR_STOP=1 -q -c \
  "CREATE DATABASE \"$RESTORE_DB\";" >/dev/null \
  || die "failed to create restore database"

echo "backup_restore_check: dumping source"
pg_dump "$SOURCE_URL" --format=custom --no-owner --no-privileges \
  --file="$DUMP_FILE" >/dev/null || die "pg_dump failed"

echo "backup_restore_check: restoring into '$RESTORE_DB'"
pg_restore --no-owner --no-privileges --exit-on-error \
  --dbname="$RESTORE_URL" "$DUMP_FILE" >/dev/null || die "pg_restore failed"

TABLES_SQL="SELECT table_schema || '.' || table_name
  FROM information_schema.tables
  WHERE table_schema IN ('core', 'afr', 'skb', 'evf')
    AND table_type = 'BASE TABLE'
  ORDER BY 1;"

psql "$SOURCE_URL" -Atqc "$TABLES_SQL" >"$TMP_DIR/source_tables.txt" \
  || die "failed to list source tables"
psql "$RESTORE_URL" -Atqc "$TABLES_SQL" >"$TMP_DIR/restore_tables.txt" \
  || die "failed to list restore tables"
if ! diff -u "$TMP_DIR/source_tables.txt" "$TMP_DIR/restore_tables.txt" >"$TMP_DIR/tables.diff"; then
  cat "$TMP_DIR/tables.diff" >&2
  die "restored schema table set differs from source"
fi
TABLE_COUNT="$(wc -l <"$TMP_DIR/restore_tables.txt" | tr -d ' ')"
if [[ "$TABLE_COUNT" -eq 0 ]]; then
  die "no tables found in source or restore database"
fi

declare -A SOURCE_COUNTS=()
declare -A RESTORE_COUNTS=()
for table in core.projects afr.runs afr.events afr.cases; do
  src_count="$(psql "$SOURCE_URL" -Atqc "SELECT count(*) FROM $table;" 2>/dev/null)" \
    || die "failed to count source $table"
  dst_count="$(psql "$RESTORE_URL" -Atqc "SELECT count(*) FROM $table;" 2>/dev/null)" \
    || die "failed to count restore $table"
  [[ "$src_count" =~ ^[0-9]+$ && "$dst_count" =~ ^[0-9]+$ ]] \
    || die "non-numeric row count for $table"
  if [[ "$src_count" -eq 0 ]]; then
    die "source $table is empty; seed missing"
  fi
  if [[ "$src_count" != "$dst_count" ]]; then
    die "row count mismatch for $table: source=$src_count restore=$dst_count"
  fi
  SOURCE_COUNTS["$table"]="$src_count"
  RESTORE_COUNTS["$table"]="$dst_count"
done

echo "backup_restore_check: verifying restored schema accepts an insert"
psql "$RESTORE_URL" -v ON_ERROR_STOP=1 -q >/dev/null <<'SQL' || die "restored schema rejected a test insert"
BEGIN;
SELECT set_config('baseline.project_id', '00000000-0000-4000-8000-000000000100', true);
INSERT INTO afr.runs (id, project_id, state)
VALUES ('00000000-0000-4000-8000-000000000301', '00000000-0000-4000-8000-000000000100', 'recording');
ROLLBACK;
SQL

printf '{"ok":true,"tables":%s,"counts":{"core.projects":%s,"afr.runs":%s,"afr.events":%s,"afr.cases":%s},"insert_check":"passed"}\n' \
  "$TABLE_COUNT" \
  "${SOURCE_COUNTS[core.projects]}" \
  "${SOURCE_COUNTS[afr.runs]}" \
  "${SOURCE_COUNTS[afr.events]}" \
  "${SOURCE_COUNTS[afr.cases]}"
