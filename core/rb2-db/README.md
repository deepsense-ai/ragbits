# rb2-db

Embedded storage for ragbits agent servers. It keeps rows in one [redb](https://github.com/cberner/redb)
file per server process, with tables grouped by the module that owns them. SQLite and PostgreSQL are
available behind the same interface. Imports as `rb2.db`.

`rb2` installs this package and opens the database for you, so most applications never call it. Use
it directly when you write an extension with tables of its own, or a script that reads a project's
record.

## Install

```sh
uv add rb2-db
uv add "rb2-db[postgres]"   # with the PostgreSQL driver
```

Wheels cover CPython 3.10 and later on macOS (Intel and Apple silicon) and on Linux with glibc 2.28
or musl 1.2 (x86_64 and aarch64). There is no Windows wheel. On any other platform pip builds the
source distribution, which needs a Rust toolchain.

## Example

```python
from rb2.db import Database, KeyColumn, ModuleHandle, Schema, apply_schemas

NOTES = ModuleHandle("notes").table("entries", key=("tenant", KeyColumn("number", "int")))

db = Database.open("notes.redb")
apply_schemas(db, {"notes": Schema(version=1, tables=[NOTES])})

with db.write_sync("notes") as view:
    view.put(NOTES, ("acme", 1), {"text": "Call the bank"})
    view.put(NOTES, ("acme", 2), {"text": "Book the room"})

with db.read() as view:
    print(view.get(NOTES, ("acme", 1)))  # {'text': 'Call the bank'}
    for key, value in view.prefix(NOTES, "acme"):
        print(key, value)

db.close()
```

In async code, pass a synchronous function to `await db.awrite(fn, "notes")` or `await db.aread(fn)`.
It runs on a worker thread inside one transaction.

To open another backend, use `Database.open_sqlite(path)` or
`Database.open_postgres(dsn, schema="ragbits")`.

## How it behaves

- **Keys and values.** A key is a tuple of `str`, `int` and `bytes` parts, and rows are stored in key
  order. A value is always a `dict`, stored as msgpack.
- **Namespaces.** A module writes only to its own tables and may read every module's. This guards
  against accidental coupling. It is not a security boundary.
- **Transactions.** Reads are snapshots and do not block. There is one writer at a time.
- **Schema versions.** `apply_schemas` creates the declared tables and runs a module's `upgrade` hook
  on older data. It refuses data written by a newer version.

## Limits

- One process owns a redb or SQLite file. A second one gets `DatabaseLockedError`. Use PostgreSQL to
  share a store between processes.
- Never hold a write transaction across an `await` or a network call, and never open one inside
  another.
- Lookups go by key or key prefix. There are no secondary indexes and no query language.
- Files are created readable by their owner only, but the contents are not encrypted. Pass a
  `ValueCodec` as `codec=` to transform values at rest. Keys stay in plain text.
- A store is never converted from one backend to another in place.

## Documentation

- [Storage configuration](https://ragbits.dev/operate-configure.html#storage)
- [Back up and restore](https://ragbits.dev/operate-backup.html)
- [Tables and erasure in an extension](https://ragbits.dev/extension-reference.html#data-and-erasure)
