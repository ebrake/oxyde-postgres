# **This project has moved and is no longer being maintained**

Development and releases continue in [Sway ORM](https://github.com/ebrake/sway-orm).

## Oxyde for PostgreSQL

Oxyde for PostgreSQL is a PostgreSQL-focused fork of [Oxyde ORM](https://github.com/mr-fatalyst/oxyde): a type-safe, Pydantic-centric asynchronous ORM with a high-performance Rust core designed for clarity, speed, and reliability. It builds on Oxyde's great work and optimizes it for PostgreSQL with bug fixes and PostgreSQL-specific features.

**Requires PostgreSQL 18+ and Python 3.15+.** CI tests PostgreSQL 18 and 19. The Rust core checks the server version when connecting. Both `postgres://` and `postgresql://` connection URLs are supported.

## Features

- Pydantic v2 models with validation, type hints, and serialization.
- Familiar `Model.objects.filter()` queries, joins, relationship prefetch, aggregates, and bulk operations.
- Native PostgreSQL arrays, JSONB, enums, UUIDs, decimals, `RETURNING`, and row locks.
- Array and JSON lookups: `contains`, `contained_by`, and `overlap`.
- Async transactions with nested savepoints and public transaction-depth reporting.
- PostgreSQL `LISTEN`/`NOTIFY` subscriptions on dedicated connections with `db.listen()`.
- Composite primary keys and declarative TimescaleDB hypertables.
- Schema migrations with extension management, PostgreSQL advisory locking, and transactional DDL.
- Rust SQL generation, connection pooling, and native Python rows for ORM reads.
- Atomic get-or-create and scan I/O statistics on PostgreSQL 19.
- Cache-disabled unnamed statements for PostgreSQL/PgBouncer, including cold custom-type decoding without replaying queries.

The fork also includes [typed array and JSON containment](https://github.com/ebrake/oxyde-postgres/blob/main/docs/guide/filtering.md#array-lookups), [NULLS NOT DISTINCT constraints](https://github.com/ebrake/oxyde-postgres/blob/main/docs/guide/models.md#unique-indexes-and-nulls), [Rust migration replay](https://github.com/ebrake/oxyde-postgres/blob/main/docs/guide/migrations.md#schema-replay), [transaction depth](https://github.com/ebrake/oxyde-postgres/blob/main/docs/guide/transactions.md#inspecting-transaction-depth), and [complete generated type stubs](https://github.com/ebrake/oxyde-postgres/blob/main/docs/guide/models.md#generated-type-stubs). The [connection guide](https://github.com/ebrake/oxyde-postgres/blob/main/docs/guide/connections.md#postgresql-settings) explains the patched driver's statement-cache and PgBouncer behavior.

## Recent releases

- **0.7.0** — Composite primary keys, TimescaleDB hypertables, and faster prefetch.
- **0.6.0** — PostgreSQL notifications via `db.listen()` and native Python rows for ORM reads.
- **0.5.0** — Bundled Rust core, scan I/O statistics, and atomic get-or-create on PostgreSQL 19.
- **0.4.0** — Native Python values in projected queries and raw reads.
- **0.3.3** — Automatic migration setup for known PostgreSQL extensions such as pgvector.
- **0.3.2** — Expression and operator-class indexes.
- **0.3.1** — Scalar expressions in queries.

When upgrading to **0.4.0**, remove manual conversions around query results that now arrive as native Python values. Upgrading to **0.3.3** with known extensions adds an `ensure_extension` migration that skips extensions already installed.

Read the full [changelog](https://github.com/ebrake/oxyde-postgres/blob/main/docs/changelog.md).

## Installation

```bash
pip install oxyde-postgres
```

`oxyde-postgres` includes the Python ORM and its Rust extension, `oxyde._oxyde_core`. The ORM import and CLI are both `oxyde`. Use a separate virtual environment from upstream Oxyde because both distributions provide the `oxyde` package.

To build this checkout:

```bash
uv venv --python 3.15
source .venv/bin/activate
uv pip install maturin
make build-core-dev
```

## Quick start

```python
import asyncio
from oxyde import Field, Model, db
from oxyde.db.schema import create_tables


class User(Model):
    id: int | None = Field(default=None, db_pk=True)
    name: str
    email: str = Field(db_unique=True)
    tags: list[str] = Field(default_factory=list)

    class Meta:
        is_table = True


async def main():
    await db.init(default="postgresql://user:password@localhost:5432/app")
    try:
        connection = await db.get_connection()
        await create_tables(connection)
        await User.objects.create(
            name="Alice", email="alice@example.com", tags=["python"]
        )
        users = await User.objects.filter(tags__contains=["python"]).all()
        print(users)
    finally:
        await db.close()


asyncio.run(main())
```

For managed schema changes, run `oxyde init`, `oxyde makemigrations`, and `oxyde migrate`. See the [documentation](https://github.com/ebrake/oxyde-postgres/blob/main/docs/index.md), [connection guide](https://github.com/ebrake/oxyde-postgres/blob/main/docs/guide/connections.md), and [contributor guide](https://github.com/ebrake/oxyde-postgres/blob/main/.github/CONTRIBUTING.md).

## Credit and license

Oxyde for PostgreSQL is based on [Oxyde](https://github.com/mr-fatalyst/oxyde), created by Nikita Ryzhenkov and its contributors. The original MIT [license](https://github.com/ebrake/oxyde-postgres/blob/main/LICENSE) is preserved. The vendored SQLx PostgreSQL driver retains its MIT and Apache-2.0 licenses.
