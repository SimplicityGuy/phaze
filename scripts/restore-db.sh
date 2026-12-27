#!/usr/bin/env bash
# Restore a `just backup-db` backup over the phaze database (phaze-r6tvl). Behind `just restore-db`.
#
# Usage: restore-db.sh BACKUP_DIR [CONFIRM]
#   CONFIRM must be the name of the database being replaced. Without it, an interactive terminal is
#   asked to type the name; anything else is refused. PHAZE_RESTORE_CONFIRM is read when CONFIRM is
#   not given.
#
# WHAT IT DOES, IN ORDER. Every step before the swap leaves the live database untouched.
#   1. Checks the backup: SHA256SUMS match, and pg_restore reads the whole dump.
#   2. Asks for the confirmation, then refuses while ANY session is connected to the database: the
#      api, the controller worker and every file-server agent (the SAQ broker) must be stopped.
#   3. Creates the cluster roles from roles.sql that the target does NOT have yet, with their
#      attributes, password and settings. A role that already exists, the superuser included, is
#      left exactly as it is: its password and attributes are never overwritten.
#   4. Restores the dump into a new side database, <db>_restore_<stamp>, that nothing connects to.
#   5. In the side database, deletes every unfinished archive-changing SAQ job (execute_approved_batch,
#      quarantine_companion, write_file_tags, write_cue_sheet) and their scheduling_ledger rows. A
#      backup is an old picture of the archive: replaying a move, a quarantine or a write planned
#      against it could act on files that have changed since. The operator queues again what is
#      still wanted. A tag or CUE write still `queued` there is closed as failed, saying why, because a
#      queued row refuses every new write for its file. Other unfinished jobs only read files or copy
#      them out, and are left alone. It prints each count by kind, and how many junk reviews are left
#      executing for the operator's existing procedure. In the same transaction the agents' token
#      hashes and revocations are taken from the live database (see step 5 below). One transaction.
#      docs/runbook.md ("Restore a backup") has the per-job reasoning.
#   6. Swaps the names in one transaction: <db> becomes <db>_pre_restore_<stamp>, the side database
#      becomes <db>. Postgres itself refuses to rename a database anyone is connected to, so a client
#      that connected after step 2 still stops the swap. The old database is KEPT, and uses its full
#      disk space until the operator drops it (the command is printed at the end).
# Any failure drops the side database; the live database is then exactly as it was.
#
# Container selection and the tools' version: scripts/db-backup-lib.sh.
set -euo pipefail
umask 077

# shellcheck source=scripts/db-backup-lib.sh
source "$(dirname "${BASH_SOURCE[0]}")/db-backup-lib.sh"

die() {
  echo "restore-db: $*" >&2
  exit 1
}

backup="${1:-}"
confirm="${2:-${PHAZE_RESTORE_CONFIRM:-}}"
[[ -n "$backup" ]] || die "usage: restore-db BACKUP_DIR [CONFIRM]"
[[ -d "$backup" ]] || die "$backup is not a directory"
for f in database.dump roles.sql MANIFEST SHA256SUMS; do
  [[ -f "$backup/$f" ]] || die "$backup has no $f -- not a complete backup-db backup"
done

echo "restore-db: checking $backup ..."
(cd "$backup" && sha256_check SHA256SUMS) || die "checksums do not match; the backup is damaged"
resolve_target || die "cannot resolve the database to restore"
pg_exec pg_restore --file=/dev/null <"$backup/database.dump" || die "pg_restore cannot read the dump through to the end"

if [[ -z "$confirm" && -t 0 ]]; then
  read -r -p "This replaces database '$PG_DB' with $backup. Type the database name to continue: " confirm
fi
if [[ "$confirm" != "$PG_DB" ]]; then
  die "refusing: no confirmation. Pass the database name ('$PG_DB') as the confirmation to replace it"
fi

live_sessions() {
  pg_sql postgres "
    SELECT count(*) || '|' || coalesce(string_agg(DISTINCT coalesce(nullif(application_name, ''), '(no name)')
             || ' as ' || usename || ' from ' || coalesce(host(client_addr), 'local socket'), ', '), '')
    FROM pg_stat_activity WHERE datname = '$PG_DB' AND pid <> pg_backend_pid()"
}
refuse_if_live() {
  local sessions
  sessions="$(live_sessions)"
  if [[ "${sessions%%|*}" != "0" ]]; then
    die "refusing: ${sessions%%|*} session(s) are connected to '$PG_DB' (${sessions#*|}). Stop the api, the worker and every agent first (docs/runbook.md, 'Restore a backup')"
  fi
}
refuse_if_live

stamp="$(date -u +%Y%m%d_%H%M%S)"
side="${PG_DB}_restore_${stamp}"
old="${PG_DB}_pre_restore_${stamp}"
require_identifier "side database" "$side" || exit 1
require_identifier "kept database" "$old" || exit 1

work="$(mktemp -d)"
swapped=0
cleanup() {
  if [[ "$swapped" -ne 1 ]]; then
    pg_sql postgres "DROP DATABASE IF EXISTS $side" >/dev/null 2>&1 || true
    # Roles this run created own nothing once the side database is gone; take them back out too.
    local role
    while IFS= read -r role; do
      [[ -n "$role" ]] && pg_sql postgres "DROP ROLE IF EXISTS $role" >/dev/null 2>&1
    done <"$work/created-ok" 2>/dev/null || true
    echo "restore-db: FAILED -- '$PG_DB' was not changed" >&2
  fi
  rm -rf "$work"
}
trap cleanup EXIT

roles_sql_is_one_statement_per_line "$backup/roles.sql" ||
  die "refusing: roles.sql is not one whole statement per line, so it cannot be filtered safely; read it before creating any role from it by hand"
# Step 3: only the roles the target lacks. quote_ident matches how pg_dumpall writes a role name.
pg_sql postgres "SELECT quote_ident(rolname) FROM pg_roles" >"$work/existing"
awk -v created="$work/created" '
  function role_name(s) {
    if (match(s, /^"([^"]|"")*"/)) return substr(s, 1, RLENGTH)
    match(s, /^[^ ;]+/)
    return substr(s, 1, RLENGTH)
  }
  NR == FNR { existing[$0] = 1; next }
  /^CREATE ROLE / { n = role_name(substr($0, 13)); if (n in existing) next; made[n] = 1; print n > created; print; next }
  /^ALTER ROLE / { n = role_name(substr($0, 12)); if (n in existing) next; print; next }
  /^GRANT / { i = index($0, " TO "); if (i == 0) next; n = role_name(substr($0, i + 4)); if (!(n in made)) next; print; next }
  { print }
' "$work/existing" "$backup/roles.sql" >"$work/roles-missing.sql"
if [[ -s "$work/created" ]]; then
  # Only plain lower-case names are created: they go back into SQL (the report, the failure cleanup).
  while IFS= read -r role; do
    require_identifier "role in the backup" "$role" || die "the backup creates role $role, which is not a plain identifier; refusing"
  done <"$work/created"
  command cp "$work/created" "$work/created-ok"
  pg_script postgres <"$work/roles-missing.sql" >/dev/null
  # A role created here may be one dropped on purpose since the backup: name each, and say which can
  # log in, so the operator can drop again what should stay gone (docs/runbook.md, "After a restore").
  while IFS= read -r role; do
    login="$(pg_sql postgres "SELECT CASE WHEN rolcanlogin THEN 'can log in' ELSE 'cannot log in' END FROM pg_roles WHERE rolname = '$role'")"
    echo "restore-db: created missing role $role ($login)"
  done <"$work/created"
else
  echo "restore-db: every role in the backup already exists; none changed"
fi

# Step 4: the side database, owned by the backup's database owner when that role exists here.
owner="$(sed -n 's/^owner=//p' "$backup/MANIFEST")"
if ! require_identifier "owner" "$owner" 2>/dev/null || [[ -z "$(pg_sql postgres "SELECT 1 FROM pg_roles WHERE rolname = '$owner'")" ]]; then
  owner="$PG_USER"
fi
echo "restore-db: restoring into side database '$side' ..."
pg_sql postgres "CREATE DATABASE $side OWNER $owner TEMPLATE template0" >/dev/null
pg_exec pg_restore -U "$PG_USER" -d "$side" --exit-on-error --single-transaction <"$backup/database.dump"

# Step 5: no archive-changing job from the backup may run again on its own, and none blocks a new one.
# Deleting the job alone is not enough: a tag or CUE write the backup shows as `queued` would refuse
# every new write for its file (services/tag_writer.py, uq_cue_write_log_one_queued_per_file) while
# waiting for a callback that can no longer come, so those rows are closed as failed, saying why.
#
# The agents table is the one place the database holds credentials (token_hash, revoked_at). A backup
# would bring back a token rotated since, or an agent revoked since, so they are taken from the LIVE
# database: its token hash and its revocation win, and an agent the live database no longer has is
# revoked. With no live agents table to compare (a fresh host), the restored agents that can still
# log in are listed for the operator to review.
# table_exists DB TABLE: true/false from a query that SUCCEEDED; a failed probe stops the restore,
# so an unreadable database is never mistaken for one that lacks the table.
table_exists() {
  local out
  out="$(pg_sql "$1" "SELECT to_regclass('public.$2')")" || die "cannot check for table $2 in database $1"
  [[ -n "$out" ]]
}
has_table() { table_exists "$side" "$1"; }
backup_stamp="$(sed -n 's/^created_utc=//p' "$backup/MANIFEST")"
[[ "$backup_stamp" =~ ^[0-9]{8}T[0-9]{6}Z$ ]] || backup_stamp="an unknown time"
reason="cancelled by restore-db (backup taken $backup_stamp): whether the agent wrote it after the backup is unknown; check the file"
# A table the backup does not have (an older schema, or no worker ever started) has nothing to change.
none="SELECT NULL::text AS f WHERE false"
jobs_sql="$none" ledger_sql="$none" tags_sql="$none" cues_sql="$none" junk_sql="$none"
synced_sql="$none" revoked_sql="$none" review_sql="$none"
if has_table saq_jobs; then
  jobs_sql="DELETE FROM public.saq_jobs WHERE status IN ($UNFINISHED_JOB_STATUSES)
              AND convert_from(job, 'UTF8')::jsonb->>'function' IN ($ARCHIVE_CHANGING_JOBS)
            RETURNING convert_from(job, 'UTF8')::jsonb->>'function' AS f"
fi
if has_table scheduling_ledger; then
  ledger_sql="DELETE FROM public.scheduling_ledger WHERE function IN ($ARCHIVE_CHANGING_JOBS) RETURNING function::text AS f"
fi
if has_table tag_write_log; then
  tags_sql="UPDATE public.tag_write_log SET status = 'failed', error_message = '$reason', written_at = now()
              WHERE status = 'queued' RETURNING 'tag'::text AS f"
fi
if has_table cue_write_log; then
  cues_sql="UPDATE public.cue_write_log SET status = 'failed', error_message = '$reason', written_at = now()
              WHERE status = 'queued' RETURNING 'cue'::text AS f"
fi
if has_table companion_junk_review; then
  junk_sql="SELECT 'junk'::text AS f FROM public.companion_junk_review WHERE status = 'executing'"
fi
: >"$work/live-agents.tsv"
agents_line="'agents: the backup has no agents table'"
if has_table agents; then
  live_db="$(pg_sql postgres "SELECT 1 FROM pg_database WHERE datname = '$PG_DB'")" || die "cannot check for the live database"
  if [[ -n "$live_db" ]] && table_exists "$PG_DB" agents; then
    pg_sql "$PG_DB" "COPY (SELECT id, token_hash, revoked_at, created_at FROM public.agents) TO STDOUT" >"$work/live-agents.tsv" ||
      die "cannot read the live agents table"
  fi
  # The live database is the authority on revocation only when it is a continuation of the backup:
  # it holds at least one of the backup's agent ROWS, the same id created at the same instant. An id
  # alone is not enough, because the operator chooses ids: after a lost volume the natural step is to
  # register the same host again under the same id, which gives a new created_at (nothing rewrites
  # it; agent_bootstrap's dev-agent upsert sets token_hash, scan_roots, revoked_at and updated_at
  # only). A live database that is new, empty or rebuilt therefore revokes nobody, and the agents
  # that can still log in are listed for review, exactly as on a fresh host with no live database.
  # The live token is taken by id either way: a host registered again now holds the new token.
  lineage="EXISTS (SELECT 1 FROM public.agents AS b JOIN pg_temp.live_agents AS l ON l.id = b.id AND l.created_at = b.created_at)"
  synced_sql="UPDATE public.agents AS a SET token_hash = l.token_hash, revoked_at = coalesce(a.revoked_at, l.revoked_at)
                FROM pg_temp.live_agents AS l
                WHERE a.id = l.id AND (a.token_hash IS DISTINCT FROM l.token_hash OR (a.revoked_at IS NULL AND l.revoked_at IS NOT NULL))
                RETURNING a.id::text AS f"
  revoked_sql="UPDATE public.agents SET revoked_at = now()
                 WHERE revoked_at IS NULL AND id NOT IN (SELECT id FROM pg_temp.live_agents) AND $lineage
                 RETURNING id::text AS f"
  review_sql="SELECT id::text AS f FROM public.agents WHERE revoked_at IS NULL AND token_hash IS NOT NULL AND NOT $lineage"
  agents_line="CASE WHEN $lineage
      THEN 'agents: ' || (SELECT count(*) FROM s) || ' given the live token or revocation; revoked because the live database no longer has them: '
           || coalesce((SELECT string_agg(f, ', ' ORDER BY f) FROM v), 'none')
      ELSE 'agents: the live database is not a continuation of the backup (none, new, empty or rebuilt), so no agent was revoked; '
           || (SELECT count(*) FROM s) || ' registered again given the live token; review these, which can still log in: '
           || coalesce((SELECT string_agg(f, ', ' ORDER BY f) FROM w), 'none') END"
fi
# One transaction: all of it happens, or (on any error) none of it, and the trap then drops the side
# database. Each kind is listed even at 0, so the operator sees what was checked.
by_kind="SELECT string_agg(k || '=' || (SELECT count(*) FROM %s WHERE f = k), ', ' ORDER BY k)
           FROM unnest(ARRAY[$ARCHIVE_CHANGING_JOBS]) AS k"
{
  echo "BEGIN;"
  echo "CREATE TEMP TABLE live_agents (id text PRIMARY KEY, token_hash text, revoked_at timestamptz, created_at timestamptz) ON COMMIT DROP;"
  echo "COPY pg_temp.live_agents FROM STDIN;"
  command cat "$work/live-agents.tsv"
  echo '\.'
  # shellcheck disable=SC2059 # by_kind is a format template on purpose
  echo "WITH j AS ($jobs_sql), l AS ($ledger_sql), t AS ($tags_sql), c AS ($cues_sql), r AS ($junk_sql),
             s AS ($synced_sql), v AS ($revoked_sql), w AS ($review_sql)
  SELECT 'unfinished job(s): ' || ($(printf "$by_kind" j)) || E'\n'
      || 'ledger row(s): ' || ($(printf "$by_kind" l)) || E'\n'
      || 'queued tag write(s) closed as failed: ' || (SELECT count(*) FROM t) || E'\n'
      || 'queued CUE write(s) closed as failed: ' || (SELECT count(*) FROM c) || E'\n'
      || 'junk review(s) left executing: ' || (SELECT count(*) FROM r) || E'\n'
      || $agents_line;"
  echo "COMMIT;"
} >"$work/cleanup.sql"
summary="$(pg_script "$side" <"$work/cleanup.sql")"
echo "restore-db: in the restored database, removed or closed the backup's unfinished archive-changing work:"
while IFS= read -r line; do echo "restore-db:   $line"; done <<<"$summary"
echo "restore-db: queue again only what is still wanted, after checking the files (docs/runbook.md, 'After a restore')."

# Step 6: the swap. Re-check first for a clear message; the rename refuses on its own regardless.
refuse_if_live
if [[ -n "$(pg_sql postgres "SELECT 1 FROM pg_database WHERE datname = '$PG_DB'")" ]]; then
  pg_sql postgres "BEGIN; ALTER DATABASE $PG_DB RENAME TO $old; ALTER DATABASE $side RENAME TO $PG_DB; COMMIT;" >/dev/null
  kept="$old"
else
  pg_sql postgres "ALTER DATABASE $side RENAME TO $PG_DB" >/dev/null
  kept=""
fi
swapped=1

echo "restore-db: OK -- '$PG_DB' now holds $backup"
if [[ -n "$kept" ]]; then
  echo "restore-db: the previous database is kept as '$kept' and still uses its disk space."
  echo "restore-db: once satisfied, drop it: docker compose exec postgres dropdb -U $PG_USER $kept"
fi
echo "restore-db: before executing anything, follow docs/runbook.md 'After a restore'."
