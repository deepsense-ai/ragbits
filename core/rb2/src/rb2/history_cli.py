"""CLI: `python -m rb2.history <command>`.

Commands:
  init-db          create/upgrade the embedded database's core schema, idempotent
  report [--tenant] print the token-usage report aggregated across all SDKs
  purge            apply a consumer-set retention policy (see history/retention.py); schedule it
                   yourself (cron/k8s) — the framework never expires data on its own
  stats            what the file holds: size on disk, per-table row counts, format versions
  compact          return the file's free space to the filesystem (nothing else ever does)
  dump             print rows of one table — the `psql SELECT` of last resort
  backfill         reconstruct the aggregate's turn envelopes from an existing database and write
                   them as a bundle (history/backfill.py) — how a pre-aggregate deployment migrates
  reprice          stamp llm_calls rows that carry no cost with the registry's price (history/reprice.py);
                   --all re-stamps every row, for a price correction meant to apply backwards

The last three are the operator surface Postgres used to provide (`\\l+`, `VACUUM FULL`, `psql`)
and the embedded file does not. Every one of them takes the database exclusively, so a running
agent server makes them refuse rather than answer from a half-read file: stop the agent first.
"""

from __future__ import annotations

import argparse
from pathlib import Path

from rb2.db import DatabaseLockedError, apply_schemas
from rb2.db.schema import META_TABLE
from rb2.history.aggregate import print_report
from rb2.history.backfill import JsonlSink, OutboxSink, backfill
from rb2.history.config import aggregate_target, default_tenant
from rb2.history.db import open_database, resolve_db_path
from rb2.history.reprice import reprice
from rb2.history.retention import RetentionPolicy, purge
from rb2.history.tables import CORE_SCHEMA

#: How much of a value to show per field in ``dump`` without ``--full``. A transcript row holds
#: whole model replies; the point of a dump is usually the shape and the keys, not the prose.
DUMP_FIELD_CHARS = 60

#: Cap on ``compact`` passes — it is iterative (see the command), and a bound keeps a pathological
#: file from turning an operator's one-shot command into an open-ended rewrite loop.
MAX_COMPACT_PASSES = 5


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="python -m rb2.history", description="Multi-SDK conversation-history PoC")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("init-db", help="Create/upgrade the core schema in the embedded database")
    p_report = sub.add_parser("report", help="Print the token-usage report for a tenant")
    p_report.add_argument("--tenant", default=None)
    p_purge = sub.add_parser("purge", help="Apply a retention policy (nothing expires unless you ask)")
    p_purge.add_argument(
        "--replay-ttl-days",
        type=int,
        default=None,
        help="delete agui_events/messages of conversations inactive this long",
    )
    p_purge.add_argument(
        "--memory-idle-days",
        type=int,
        default=None,
        help="delete agent memory (journal + claude_sessions) after this inactivity",
    )
    p_purge.add_argument(
        "--journal-idle-days",
        type=int,
        default=None,
        help=(
            "prune the memory journal of conversations inactive this long: the rows behind the "
            "newest checkpoints go, the conversation stays resumable, and rewind gets shorter"
        ),
    )
    p_purge.add_argument(
        "--journal-keep-checkpoints",
        type=int,
        default=None,
        metavar="K",
        help="how many newest checkpoints a prune keeps (default 1 = the live window only)",
    )
    p_purge.add_argument("--tenant", default=None, help="limit to one tenant (default: all)")
    p_purge.add_argument("--dry-run", action="store_true", help="report what would be deleted, delete nothing")
    sub.add_parser("stats", help="Size on disk, row counts per table, and each module's format version and owner")
    p_restamp = sub.add_parser(
        "restamp-owner",
        help="Accept the installed distribution as the owner of one module id's rows (stop the agent first)",
    )
    p_restamp.add_argument("module_id", help='the module id the boot error named, e.g. "calendar"')
    sub.add_parser("compact", help="Reclaim the file's free space (deleted rows keep their bytes until this runs)")
    p_dump = sub.add_parser("dump", help="Print rows of one table")
    p_dump.add_argument("table", help='full table name, e.g. "core/conversations" (see `stats`)')
    p_dump.add_argument(
        "--prefix",
        action="append",
        default=[],
        metavar="PART",
        help="leading key component to scan under, repeatable (e.g. --prefix acme --prefix conv-1). "
        "Integer-looking parts are matched as integers, which is what sequence components are",
    )
    p_dump.add_argument("--limit", type=int, default=20, help="rows to print (default 20)")
    p_dump.add_argument("--reverse", action="store_true", help="newest/highest keys first")
    p_dump.add_argument("--full", action="store_true", help="print whole values instead of truncating fields")
    p_backfill = sub.add_parser(
        "backfill",
        help="Reconstruct turn envelopes from the file for the aggregate store (stop the agent first)",
    )
    p_backfill.add_argument("--out", default=None, metavar="BUNDLE.jsonl", help="write a bundle (blobs go beside it)")
    p_backfill.add_argument(
        "--to-outbox",
        action="store_true",
        help="enqueue into this file's replication outbox instead; the drain ships it when the agent starts",
    )
    p_backfill.add_argument("--tenant", default=None, help="limit to one tenant (default: all)")
    p_backfill.add_argument("--dry-run", action="store_true", help="walk and count, write nothing")
    p_reprice = sub.add_parser(
        "reprice",
        help="Stamp llm_calls rows written before write-time pricing, or left unpriced, with today's registry",
    )
    p_reprice.add_argument("--tenant", default=None, help="tenant to visit (default: the configured one)")
    p_reprice.add_argument("--all", action="store_true", help="re-stamp priced rows too (a price correction)")
    args = parser.parse_args(argv)

    if args.command == "backfill" and bool(args.out) == args.to_outbox:
        parser.error("backfill: pass exactly one of --out BUNDLE.jsonl or --to-outbox")

    if args.command == "purge":
        if args.journal_keep_checkpoints is not None:
            # Refused rather than ignored: a K on its own prunes nothing, and silently accepting
            # it is how an operator ends up believing a retention policy is running.
            if args.journal_idle_days is None:
                parser.error("purge: --journal-keep-checkpoints only means something with --journal-idle-days")
            if args.journal_keep_checkpoints < 1:
                parser.error("purge: --journal-keep-checkpoints must be at least 1 (reads start at a checkpoint)")
        if (
            args.journal_idle_days is not None
            and args.memory_idle_days is not None
            and args.journal_idle_days >= args.memory_idle_days
        ):
            # Same refusal as above, same reason: a longer idle time is an earlier cutoff, so
            # every conversation the prune would reach has already lost its whole journal.
            parser.error(
                f"purge: --journal-idle-days ({args.journal_idle_days}) must be shorter than "
                f"--memory-idle-days ({args.memory_idle_days}) — the prune is what happens on the "
                "way to losing the whole class, so at or above that age it would never run"
            )
        policy = RetentionPolicy(
            replay_ttl_days=args.replay_ttl_days,
            memory_idle_days=args.memory_idle_days,
            journal_idle_days=args.journal_idle_days,
            journal_keep_checkpoints=args.journal_keep_checkpoints or 1,
        )
        if not policy.enabled():
            parser.error(
                "purge: set --replay-ttl-days, --memory-idle-days and/or --journal-idle-days (retention is opt-in)"
            )
        if aggregate_target() is not None and policy.memory_idle_days is not None:
            parser.error(
                "purge: with an aggregate configured a purge is eviction, and agent memory is not "
                "evictable — drop --memory-idle-days (the aggregate keeps its own retention)"
            )
        if aggregate_target() is not None and policy.journal_idle_days is not None:
            parser.error(
                "purge: with an aggregate configured a purge is eviction, and pruning the journal "
                "locally only makes the next read fetch those rows back — drop --journal-idle-days"
            )

    path = resolve_db_path()
    try:
        db = open_database(path)
    except DatabaseLockedError as exc:
        # Only the CLI translates to SystemExit — a clean message, no traceback. In-process
        # callers (serve routes, background loops) get the normal exception instead.
        raise SystemExit(str(exc)) from exc

    if args.command == "init-db":
        actions = apply_schemas(db, {"core": CORE_SCHEMA})
        print(f"database: {path}")
        print("schema: " + ", ".join(f"{module}={action}" for module, action in actions.items()))
    elif args.command == "report":
        print_report(db, args.tenant or default_tenant())
    elif args.command == "reprice":
        report = reprice(db, args.tenant or default_tenant(), all_rows=args.all)
        print(f"visited {report.visited} llm_calls rows: {report.stamped} priced, {report.unpriced} left unpriced")
    elif args.command == "purge":
        # With an aggregate configured the purge is eviction (ADR 0033): nothing is queued,
        # and only acknowledged conversations go (ADR 0027).
        local_only = aggregate_target() is not None
        report = purge(db, policy, tenant_id=args.tenant, dry_run=args.dry_run, local_only=local_only)
        verb = "evict" if local_only else "purge"
        prefix = f"would {verb}" if args.dry_run else f"{verb}ed"
        print(
            f"{prefix}: replay of {report['replay_conversations']}, memory of "
            f"{report['memory_conversations']} and journal of {report['journal_conversations']} "
            "conversation(s)"
        )
        if not args.dry_run:
            deleted = {k: v for k, v in report.items() if not k.endswith("_conversations") and v}
            print("deleted rows: " + (", ".join(f"{k}={v}" for k, v in deleted.items()) or "none"))
    elif args.command == "stats":
        with db.read() as view:
            tables = view.tables()
            counts = {name: view.count(name) for name in tables}
            versions = dict(
                sorted(
                    (key[1], f"v{row['version']}" + (f" ({row['owner']})" if row.get("owner") else ""))
                    for key, row in view.prefix(META_TABLE)
                )
            )
        print(f"database: {path}")
        print(f"on disk:  {_mb(path.stat().st_size)}")
        print("formats:  " + (", ".join(f"{module}={version}" for module, version in versions.items()) or "none"))
        width = max((len(name) for name in tables), default=5)
        print()
        for name in tables:
            print(f"  {name:<{width}}  {counts[name]:>12,} rows")
        print(f"  {'total':<{width}}  {sum(counts.values()):>12,} rows")
    elif args.command == "compact":
        before = size = path.stat().st_size
        passes = 0
        converged = False
        # redb reclaims incrementally, and its return value is not a reliable "done": measured on
        # a 320 MB file left by a bulk delete, one pass reached 11 MB and five reached 0.6 MB —
        # while already reporting no progress on the second. Repeat until the file stops
        # shrinking, and trust the file size rather than the flag.
        while passes < MAX_COMPACT_PASSES and not converged:
            db.compact()
            passes += 1
            after = path.stat().st_size
            converged = after >= size
            size = min(size, after)
        print(f"database: {path}")
        print(
            f"compacted: {_mb(before)} -> {_mb(size)} "
            f"({_mb(before - size)} returned to the filesystem in {passes} pass(es))"
        )
        if not converged:
            print(f"stopped at the {MAX_COMPACT_PASSES}-pass cap while still shrinking — run it again for more")
    elif args.command == "restamp-owner":
        # The one-shot a SchemaOwnerError names (ADR 0020): the installed set says who owns
        # the id now; the stamp is rewritten to agree. Same upward edge as backfill — the owner of
        # a module id is a fact about the server's installed distributions.
        from rb2.core.schemas import schema_owners
        from rb2.db import restamp_owner

        owner = schema_owners().get(args.module_id)
        if owner is None:
            raise SystemExit(f"no installed distribution declares a schema for module {args.module_id!r}")
        previous = restamp_owner(db, args.module_id, owner)
        print(f"module {args.module_id!r}: owner {previous!r} -> {owner!r}")
    elif args.command == "backfill":
        # Command composition sits above storage and extension discovery. Backfill uses the
        # same channel-neutral schema collector as the server.
        from rb2.core.schemas import installed_schemas

        sink = OutboxSink(db) if args.to_outbox else JsonlSink(Path(args.out))
        try:
            report = backfill(db, sink, schemas=installed_schemas(), tenant=args.tenant, dry_run=args.dry_run)
        finally:
            sink.close()
        verb = "would write" if args.dry_run else ("enqueued" if args.to_outbox else "wrote")
        print(f"database: {path}")
        print(
            f"{verb}: {report.envelopes:,} envelope(s) — {report.turn_envelopes:,} turn, "
            f"{report.snapshot_envelopes:,} snapshot, {report.chunk_envelopes:,} chunk — "
            f"{report.rows:,} row(s), {report.blobs:,} blob(s), {report.conversations:,} conversation(s) "
            f"across {len(report.tenants)} tenant(s)"
        )
        if report.orphan_conversations:
            print(f"orphans:  {report.orphan_conversations:,} conversation(s) with no core/conversations row")
        if report.missing_tables:
            print("not in file: " + ", ".join(report.missing_tables))
        if not args.dry_run:
            print(f"bundle:   {sink.path} (+ {sink.blob_dir} for blob bytes)")
    elif args.command == "dump":
        parts = tuple(_key_part(part) for part in args.prefix)
        with db.read() as view:
            if args.table not in view.tables():
                # A missing table reads as empty everywhere else in the API (that is what makes a
                # not-yet-written table usable). For a human at a terminal that would turn a typo
                # into "no rows", so here it is an error naming the fix.
                raise SystemExit(f"no table {args.table!r} in {path} — `stats` lists the ones there are")
            total = view.count(args.table)
            rows = view.prefix(args.table, *parts, reverse=args.reverse, limit=args.limit)
        under = f" under {parts}" if parts else ""
        print(f"{args.table}: showing {len(rows)} of {total:,} rows{under}")
        for key, row in rows:
            print(f"  {key}")
            for field, value in row.items():
                shown = repr(value)
                if not args.full and len(shown) > DUMP_FIELD_CHARS:
                    shown = f"{shown[:DUMP_FIELD_CHARS]}… ({len(shown)} chars)"
                print(f"      {field} = {shown}")


def _mb(size: int) -> str:
    return f"{size / 1_000_000:,.1f} MB"


def _key_part(text: str) -> int | str:
    """One ``--prefix`` value. ``int:`` marks an integer key component (sequence numbers, turn
    indices, epoch-microsecond index keys); anything else is a string — guessing from the digits
    would silently fail to match a numeric conversation id."""
    return int(text[4:]) if text.startswith("int:") else text


if __name__ == "__main__":
    main()
