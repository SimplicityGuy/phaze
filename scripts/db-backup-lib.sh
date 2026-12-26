# shellcheck shell=bash
# Shared helpers for scripts/backup-db.sh and scripts/restore-db.sh (phaze-r6tvl). Sourced, never run.
#
# WHERE THE POSTGRES TOOLS RUN
#
# Every pg_dump, pg_dumpall, pg_restore and psql call runs INSIDE the postgres container, so the
# client tools are always the server's own major version: a host still on postgres:18 dumps with 18,
# one on 19 with 19, and nothing on the host needs a Postgres client installed. The scripts connect
# over the container's unix socket as the cluster superuser (POSTGRES_USER), which the official image
# trusts locally; they take no host, port or DSN.
#
# Which container:
#   PHAZE_DB_CONTAINER   a container name or id, reached with `docker exec -i`. Tests use this for
#                        their throwaway containers.
#   (unset)              the `postgres` service of PHAZE_COMPOSE_FILE (default docker-compose.yml),
#                        reached with `docker compose exec -T` (no TTY, so binary dumps stay intact).
#   PHAZE_DB_NAME        the database (default: the container's POSTGRES_DB).

# pg_exec CMD...: run CMD inside the postgres container; stdin and stdout pass through.
pg_exec() {
  if [[ -n "${PHAZE_DB_CONTAINER:-}" ]]; then
    docker exec -i "$PHAZE_DB_CONTAINER" "$@"
  else
    docker compose -f "${PHAZE_COMPOSE_FILE:-docker-compose.yml}" exec -T postgres "$@"
  fi
}

# require_identifier NAME VALUE: refuse anything that is not a plain lower-case SQL identifier, so a
# value can be written into SQL unquoted without any chance of injection.
require_identifier() {
  if [[ ! "$2" =~ ^[a-z_][a-z0-9_]{0,62}$ ]]; then
    echo "$1 '$2' is not a plain lower-case Postgres identifier; refusing" >&2
    return 1
  fi
}

# resolve_target: set PG_USER and PG_DB from the container's environment (PHAZE_DB_NAME wins).
resolve_target() {
  PG_USER="$(pg_exec printenv POSTGRES_USER)" || {
    echo "could not read POSTGRES_USER from the postgres container -- is it running?" >&2
    return 1
  }
  PG_DB="${PHAZE_DB_NAME:-$(pg_exec printenv POSTGRES_DB)}"
  require_identifier "POSTGRES_USER" "$PG_USER" || return 1
  require_identifier "database" "$PG_DB" || return 1
}

# Every psql session runs as the cluster superuser inside a database whose objects the application
# (or a backup) created, so its search_path is pinned to pg_catalog: a function or operator someone
# planted in `public` can never shadow a built-in and run with superuser rights (CVE-2018-1058).
# Application tables are therefore always written schema-qualified, `public.<table>`.
PSQL_SAFE_PATH="-c search_path=pg_catalog"

# pg_sql DB SQL: run SQL in DB, unaligned and tuples-only, stopping on the first error.
pg_sql() {
  pg_exec env PGOPTIONS="$PSQL_SAFE_PATH" psql -X -q -v ON_ERROR_STOP=1 -U "$PG_USER" -d "$1" -tA -c "$2"
}

# pg_script DB: run the SQL script on stdin in DB, the same way.
pg_script() {
  pg_exec env PGOPTIONS="$PSQL_SAFE_PATH" psql -X -q -v ON_ERROR_STOP=1 -U "$PG_USER" -d "$1" -tA
}

# sha256_of FILE...: `<hash>  <name>` lines, the format both sha256sum and `shasum -a 256` read with -c.
sha256_of() {
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum "$@"
  else
    shasum -a 256 "$@"
  fi
}

sha256_check() {
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum -c --quiet "$1"
  else
    shasum -a 256 -c --quiet "$1"
  fi
}

# The jobs that change the archive: a move (execute_approved_batch), a junk quarantine move
# (quarantine_companion), a tag write (write_file_tags) and a CUE sheet write (write_cue_sheet).
# restore-db deletes every unfinished one of them, and their scheduling_ledger rows, from the
# restored database before anything can see it; docs/runbook.md ("Back up before every apply")
# says why. backup-db counts them, so a backup taken mid-apply says so.
# shellcheck disable=SC2034 # read by the scripts that source this file
ARCHIVE_CHANGING_JOBS="'execute_approved_batch', 'quarantine_companion', 'write_file_tags', 'write_cue_sheet'"
# SAQ 0.26.5's unfinished statuses (saq.job.Status); aborted, failed and complete are terminal.
# shellcheck disable=SC2034 # read by the scripts that source this file
UNFINISHED_JOB_STATUSES="'new', 'queued', 'active', 'aborting'"

# roles_sql_is_one_statement_per_line FILE: restore-db filters roles.sql line by line, so every line
# must be exactly one whole statement of a kind pg_dumpall --roles-only writes, with no quoted name or
# literal running onto the next line. An ordinary role can set its own session defaults
# (ALTER ROLE self SET ...), so a value holding a newline could otherwise smuggle a statement past the
# filter, to be run as the superuser. Fails closed: any line it does not recognise is refused.
roles_sql_is_one_statement_per_line() {
  awk '
    function bad(why) { printf "roles.sql line %d: %s\n", NR, why > "/dev/stderr"; failed = 1 }
    {
      line = $0; q = 0
      for (i = 1; i <= length(line); i++) {
        ch = substr(line, i, 1)
        if (q == 0 && ch == "-" && substr(line, i + 1, 1) == "-") break
        if (q == 0 && ch == "\047") q = 1; else if (q == 1 && ch == "\047") q = 0
        else if (q == 0 && ch == "\"") q = 2; else if (q == 2 && ch == "\"") q = 0
      }
      if (q != 0) { bad("a quoted name or value runs onto the next line"); next }
      if (line ~ /^$/ || line ~ /^--/ || line ~ /^\\(un)?restrict [A-Za-z0-9]+$/) next
      if (line ~ /^(SET|CREATE ROLE|ALTER ROLE|GRANT) .*;$/) next
      bad("not a statement pg_dumpall --roles-only writes")
    }
    END { exit failed }
  ' "$1"
}
