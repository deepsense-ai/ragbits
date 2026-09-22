"""``python -m rb2.analytics seed`` — write synthetic conversations into a scratch database.

Seeding only. There is deliberately no report subcommand: ``rb2.history.aggregate.print_report``
already prints tenant-wide usage and cost from the same tables, and the analytics the panel exists
for are the panel's job. A second printer would be a third place for the same numbers to disagree.

Run this against a **scratch** file, not the server's. redb allows one process per database file, so a
second process opening the live one fails with ``DatabaseLockedError`` — and the seeder writes
synthetic rows that have no business in real history either way.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from rb2.db import Database

from .seed import seed


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m rb2.analytics", description=__doc__)
    parser.add_argument("--db", type=Path, required=True, help="path to a scratch redb file")
    sub = parser.add_subparsers(dest="command", required=True)

    seed_parser = sub.add_parser("seed", help="write synthetic annotated conversations with spend")
    seed_parser.add_argument("--tenant", default="demo-tenant")
    seed_parser.add_argument("--conversations", type=int, default=400)
    seed_parser.add_argument("--days", type=int, default=45)
    seed_parser.add_argument("--seed", type=int, default=20260805, help="deterministic run id")
    seed_parser.add_argument("--agent", action="append", dest="agents", help="agent name to seed (repeatable)")

    args = parser.parse_args(argv)

    from rb2.history.tables import CORE_SCHEMA
    from rb2.ext.record import CORE_SCHEMA

    # No explicit close: the handle has no `close()` — redb releases the file lock when the object is
    # collected at interpreter exit, and this process does nothing else afterwards.
    db = Database.open(args.db)
    apply_schemas(db, {"core": CORE_SCHEMA})
    stats = seed(
        db,
        tenant_id=args.tenant,
        conversations=args.conversations,
        days=args.days,
        seed_value=args.seed,
        agents=args.agents,
    )
    json.dump(stats.as_dict(), sys.stdout, indent=2)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
