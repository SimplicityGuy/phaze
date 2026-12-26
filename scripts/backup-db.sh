#!/usr/bin/env bash
# Back up the phaze database and its cluster roles (phaze-r6tvl). Behind `just backup-db`.
#
# WHY: once a file is applied, its original path lives only in Postgres (files.original_path,
# execution_log.source_path). Lose the database and nothing on disk says where a file came from.
# docs/runbook.md ("Back up before every apply") makes this the step before every Execute.
#
# WHAT IT WRITES: one new directory, $PHAZE_BACKUP_DIR/<db>_<UTC stamp>/ (default ./backups/),
# mode 0700, holding mode-0600 files:
#   database.dump  pg_dump custom format (compressed; schema, data, owners and grants)
#   roles.sql      pg_dumpall --roles-only. analytics_ro and any other cluster role live outside
#                  the database, so a plain dump omits them. It holds PASSWORD HASHES.
#   MANIFEST       database, owner, server and tool versions, and unfinished archive-changing jobs
#   SHA256SUMS     checksums of the three files above, written last; restore-db checks them
# Both files hold real archive names and paths. Keep the directory off any shared or synced folder.
#
# NEVER A FILE THAT LOOKS GOOD AFTER A FAILURE: everything is written into <name>.partial/ first.
# Only after pg_restore has read the whole dump back (every data block, not only the table of
# contents) and the checksums are written is it renamed to <name>/. Any failure removes the partial
# directory. A name that already exists is refused, never overwritten.
#
# Container selection and the tools' version: scripts/db-backup-lib.sh.
set -euo pipefail
umask 077

# shellcheck source=scripts/db-backup-lib.sh
source "$(dirname "${BASH_SOURCE[0]}")/db-backup-lib.sh"

die() {
  echo "backup-db: $*" >&2
  exit 1
}

resolve_target || die "cannot resolve the database to back up"

backup_root="${PHAZE_BACKUP_DIR:-backups}"
if [[ ! -d "$backup_root" ]]; then
  # Only the backup root itself is made private; -m with -p would apply to the deepest directory only anyway.
  mkdir -p -- "$(dirname -- "$backup_root")" && mkdir -m 700 -- "$backup_root" || die "cannot create $backup_root"
fi

stamp="$(date -u +%Y%m%dT%H%M%SZ)"
name="${PG_DB}_${stamp}"
final="$backup_root/$name"
partial="$final.partial"

if [[ -e "$final" ]]; then die "$final already exists; refusing to overwrite a backup"; fi
# mkdir without -p fails if the path exists, so two runs in the same second cannot share it.
mkdir -m 700 "$partial" 2>/dev/null || die "$partial already exists (another backup is running?); refusing"

done_ok=0
cleanup() {
  if [[ "$done_ok" -ne 1 ]]; then
    rm -rf "$partial"
    echo "backup-db: FAILED -- no backup was written (removed $partial)" >&2
  fi
}
trap cleanup EXIT

echo "backup-db: dumping database '$PG_DB' ..."
pg_exec pg_dump -U "$PG_USER" -d "$PG_DB" --format=custom >"$partial/database.dump"
echo "backup-db: dumping cluster roles ..."
pg_exec pg_dumpall -U "$PG_USER" --roles-only >"$partial/roles.sql"

echo "backup-db: verifying the dump reads back in full ..."
pg_exec pg_restore --list <"$partial/database.dump" >/dev/null || die "pg_restore cannot read the table of contents"
pg_exec pg_restore --file=/dev/null <"$partial/database.dump" || die "pg_restore cannot read the dump through to the end"
grep -Eq '^CREATE ROLE ' "$partial/roles.sql" || die "roles.sql holds no CREATE ROLE statement"
# A role setting holding a newline is kept (it is the cluster's real state), but restore-db will
# refuse this backup's roles, so say so now rather than on the day of a restore.
if ! roles_sql_is_one_statement_per_line "$partial/roles.sql"; then
  echo "backup-db: WARNING: a role name or setting spans lines; restore-db will refuse this backup until it is fixed" >&2
fi
if ! grep -Eq '^CREATE ROLE "?analytics_ro"?;' "$partial/roles.sql"; then
  echo "backup-db: WARNING: this cluster has no analytics_ro role, so the backup has none either" >&2
fi

owner="$(pg_sql postgres "SELECT pg_get_userbyid(datdba) FROM pg_database WHERE datname = '$PG_DB'")"
server_version="$(pg_sql postgres "SHOW server_version")"
dump_version="$(pg_exec pg_dump --version)"
unfinished="$(pg_sql "$PG_DB" "
  SELECT CASE WHEN to_regclass('public.saq_jobs') IS NULL THEN 0 ELSE (
    SELECT count(*) FROM public.saq_jobs
    WHERE status IN ($UNFINISHED_JOB_STATUSES)
      AND convert_from(job, 'UTF8')::jsonb->>'function' IN ($ARCHIVE_CHANGING_JOBS)) END")"
{
  echo "database=$PG_DB"
  echo "owner=$owner"
  echo "created_utc=$stamp"
  echo "server_version=$server_version"
  echo "pg_dump=$dump_version"
  echo "unfinished_archive_changing_jobs=$unfinished"
} >"$partial/MANIFEST"
if [[ "$unfinished" != "0" ]]; then
  echo "backup-db: WARNING: $unfinished archive-changing job(s) were unfinished at backup time;" \
    "a restore deletes them (docs/runbook.md, 'Back up before every apply')" >&2
fi

(cd "$partial" && sha256_of database.dump roles.sql MANIFEST >SHA256SUMS)
chmod 600 "$partial"/*

if [[ -e "$final" ]]; then die "$final appeared while dumping; refusing to overwrite it"; fi
mv "$partial" "$final"
done_ok=1
echo "backup-db: OK $final ($(wc -c <"$final/database.dump" | tr -d ' ') bytes of dump)"
