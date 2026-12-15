---
title: Backup and recovery
eyebrow: Operate
lede: Recover the project record and the launcher registry together. Rehearse a restore with the original release before testing an upgrade on a separate copy.
---

## Identify the recovery set

Read the effective [storage configuration](operate-configure.html#storage) and the environment of the running deployment. Record the backup time, application revision, launcher version, dependency lockfile, enabled extensions and configuration. Retain the matching binaries or images.

| Backend | Project record, including extension data | Launcher registry, including accounts and signing key |
| --- | --- | --- |
| redb | `state/ragbits.redb` | `state/registry.redb` |
| SQLite | `state/ragbits.sqlite` and any SQLite sidecar files | `state/registry.redb` |
| PostgreSQL | `[storage] schema`, default `ragbits` | `launcher_schema`, default the record schema plus `_launcher` |

File paths above start at the deployment home (`RAGBITS_HOME` or the project's `.ragbits`). A configured `[storage] path` overrides only the record location. A standalone Python server has no launcher registry and can use a different file. Check `RAGBITS_DB_PATH`, then `RAGBITS_STATE_DIR`, then the working directory's `.ragbits/ragbits.redb` or `.ragbits/ragbits.sqlite`.

- Retain the original `RAGBITS_STATE_KEY` separately if the signing key is encrypted. Without it the launcher cannot start. Preserve any other decryption keys in your secret manager, including `RAGBITS_MEMORY_KEY` and `RAGBITS_CONNECTION_ENCRYPTION_KEY` where used.
- Include application files, external stores and provider volumes on their own backup schedules. Coordinate recovery points with the database. Verify where remote hosts actually write their records.
- Encrypt backups, restrict access and store a verified copy off the deployment machine. The registry can contain a plaintext signing key and active sessions. Apply your [retention policy](retention.html) to backups too.

## Stop writes

Drain requests and let active turns finish. For a local daemon, run `ragbits down` from the deployment directory. For a foreground launcher, press Ctrl-C. Stop service managers from restarting processes and confirm the launcher and all writers have exited. Stopping only the project leaves the registry open. A remote provider can keep workloads running after the launcher exits. Quiesce those workloads and background jobs separately.

## redb and SQLite

Use an offline copy. A live file copy can miss committed SQLite writes or capture an inconsistent database. Keep any `-wal`, `-shm` and `-journal` files with the SQLite database. Never mix sidecars from different snapshots.

These shell examples use the default launcher paths. Run them in order in the project directory with a fresh, private backup directory outside the project. Set `record=ragbits.sqlite` for SQLite. For a custom path, copy the actual file and its sidecars separately and restore them to the configured location.

```bash
umask 077
state="${RAGBITS_HOME:-.ragbits}/state"
record=ragbits.redb
backup=$(mktemp -d "$HOME/ragbits-backup.XXXXXXXX") || exit 1
(
  set -e
  cd "$state"
  test -s "$record" && test -s registry.redb || exit 1
  cp -p "$record" registry.redb "$backup/"
  for suffix in -wal -shm -journal; do
    if test -f "$record$suffix"; then cp -p "$record$suffix" "$backup/"; fi
  done
  cd "$backup"
  shasum -a 256 ./* > SHA256SUMS
)
```

Check for errors before resuming service. Save the directory path and transfer the directory to protected storage. For a restore drill, use the recovered backup directory as `backup`. Check the hashes and stage a fresh deployment home. Keep the original home untouched.

```bash
restore=$(mktemp -d "$HOME/ragbits-restore.XXXXXXXX") || exit 1
(
  set -e
  cd "$backup"
  shasum -a 256 -c SHA256SUMS
  mkdir -p "$restore/state"
  cp -p "$record"* registry.redb "$restore/state/"
)
```

Before starting the restored deployment, check the record offline in the matching project environment. Set `backend=sqlite` for SQLite. A wrong path can create an empty store, so check the file first.

```bash
backend=redb
file="$restore/state/$record"
test -s "$file" && RAGBITS_DB_BACKEND="$backend" RAGBITS_DB_PATH="$file" \
  uv run python -m rb2.history stats
```

Compare table counts and format versions with the source. For SQLite also run `sqlite3 "$file" 'PRAGMA integrity_check;'` and expect `ok`. Use the staged home as `RAGBITS_HOME` on the isolated host. Review absolute paths, config overrides and environment files before startup. For production recovery keep the failed files aside and switch to the verified set while all writers are stopped.

## PostgreSQL

Use PostgreSQL tooling or your database provider's snapshot and point-in-time recovery service. Capture both schemas at the same point. For a **dedicated database**, the following example dumps the whole database in one snapshot. Set `PGHOST`, `PGPORT` and `PGUSER` for the source and use a protected password file if needed. Replace `helpdesk` with the actual database name. Use compatible PostgreSQL client tools and a new archive path.

```bash
umask 077
pg_dump --format=custom --file=helpdesk.dump --dbname=helpdesk
pg_restore --list helpdesk.dump
```

Check the archive listing for both schemas. On an isolated recovery server, select the target connection settings and provision the required roles, permissions and dependencies. A single database dump excludes cluster-wide roles. Restore into a **new** database.

```bash
createdb --template=template0 helpdesk_restore &&
  pg_restore --exit-on-error --single-transaction --dbname=helpdesk_restore helpdesk.dump
```

For a shared database, coordinate with its administrator to recover both schemas and their dependencies without overwriting other deployments. If hosts use a separate database, recover that database too. Point the launcher and all hosts at the restored databases via their own `RAGBITS_DB_DSN` settings and verify the schema names. The file-based `rb2.history` commands do not maintain PostgreSQL.

## Validate recovery

1. Start the original release with the restored configuration, secrets and data on an isolated network. Disable external deliveries and scheduled actions. Keep the test copy away from production providers and replication targets.
2. For a local daemon with default ports, run `ragbits up -d`, then `curl -fsS http://127.0.0.1:8000/ragbits/readyz`. Check [host readiness](operate-health.html) and logs as well. A healthy empty database can pass a probe.
3. Sign in as an existing operator and verify roles. Open a known conversation, check an attachment and extension data, then write a test turn and confirm it survives a restart. Review restored sessions, revoked credentials and erasure requests made since the backup before reopening access.
4. Record the recovery time and the last confirmed turn. Reconcile later writes and any external actions separately. Restoring a database cannot undo a tool call or recover writes made after the snapshot.

## Upgrade and roll back

Take a fresh backup before changing releases. On a second restored copy, install the candidate launcher, application and locked dependencies. Start one host first. At startup the server creates declared tables and applies available module upgrades in a transaction. A newer stored format, missing upgrade hook or conflicting module owner can block startup. Inspect the error and restore compatible packages. Avoid editing version stamps or accepting a different owner just to bypass a failure.

Repeat the recovery checks before upgrading production. Use [weighted rollouts](operate-rollouts.html) only when both releases can use the same stored formats. Otherwise schedule downtime and stop all old writers first. If the upgrade fails, stop the candidate, preserve the failed state for diagnosis and restore the pre-upgrade data with the matching old release. There is no general in-place downgrade.

**Changing engines is a separate operation.** Switching `backend` does not convert the record. An empty PostgreSQL launcher store can import an existing `state/registry.redb` once and rename it to `registry.redb.imported`. That import covers launcher state only. Use a clean home for a PostgreSQL recovery drill. Neither `rb2.history init-db` nor a replication backfill restores a deployment or imports a v1 application database.

<div class="next">
  <a href="operate-rollouts.html"><small>Previous</small>Revisions and rollouts</a>
  <a class="fwd" href="operate-access.html"><small>Next</small>Operator access →</a>
</div>
