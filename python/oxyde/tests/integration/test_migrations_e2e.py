"""End-to-end migration tests against real databases via testcontainers.

Each test:
    1. Builds one or two migration files in tmp_path.
    2. Applies them against a fresh DB (PostgreSQL 18).
    3. Inspects the resulting schema via information_schema and pg_catalog.

Table names are suffixed with a per-test UUID so parallel test runs against the
PostgreSQL server do not collide.
"""

from __future__ import annotations

import uuid
from enum import Enum
from pathlib import Path

import pytest
import pytest_asyncio

from oxyde import AsyncDatabase, Coalesce, Field, Index, Lower, Model, disconnect_all
from oxyde.core.wrapper import ForeignKeyViolationError
from oxyde.db.schema import create_tables
from oxyde.exceptions import FieldLookupError, UniqueViolationError
from oxyde.migrations import (
    apply_migrations,
    extract_current_schema,
    generate_migration_file,
    rollback_migrations,
)
from oxyde.models.registry import clear_registry, register_table
from oxyde.queries.raw import execute_raw


@pytest_asyncio.fixture(params=["postgres"])
async def empty_db(request, postgres_database_url):
    """Fresh DB with no tables — unlike `db` fixture that seeds ALL_MODELS."""
    url = postgres_database_url
    db_name = f"mig_{request.param}_{uuid.uuid4().hex[:8]}"
    database = AsyncDatabase(url, name=db_name, overwrite=True)
    await database.connect()

    clear_registry()

    yield database, request.param
    await disconnect_all()


async def _table_exists(db_name: str, table: str, dialect: str) -> bool:
    rows = await execute_raw(
        "SELECT 1 FROM information_schema.tables WHERE table_name = $1",
        [table],
        using=db_name,
    )
    return bool(rows)


async def _column_exists(db_name: str, table: str, column: str, dialect: str) -> bool:
    rows = await execute_raw(
        "SELECT 1 FROM information_schema.columns "
        "WHERE table_name = $1 AND column_name = $2",
        [table, column],
        using=db_name,
    )
    return bool(rows)


async def _fk_exists(db_name: str, fk_name: str, dialect: str) -> bool:
    """Check if a named FK constraint exists. PostgreSQL."""
    rows = await execute_raw(
        "SELECT 1 FROM pg_constraint WHERE conname = $1",
        [fk_name],
        using=db_name,
    )
    return bool(rows)


async def _index_exists(db_name: str, index_name: str, dialect: str) -> bool:
    rows = await execute_raw(
        "SELECT 1 FROM pg_indexes WHERE indexname = $1",
        [index_name],
        using=db_name,
    )
    return bool(rows)


def _write_migration(
    tmp_path: Path,
    old_models: list[type[Model]],
    new_models: list[type[Model]],
    dialect: str,
    name: str,
) -> Path:
    import json

    from oxyde.core import migration_compute_diff

    clear_registry()
    for m in old_models:
        register_table(m, overwrite=True)
    old = extract_current_schema(dialect=dialect)

    clear_registry()
    for m in new_models:
        register_table(m, overwrite=True)
    new = extract_current_schema(dialect=dialect)

    ops_json = migration_compute_diff(json.dumps(old), json.dumps(new))
    ops = json.loads(ops_json)
    return generate_migration_file(ops, migrations_dir=tmp_path, name=name)


def _diff_ops(
    old_model: type[Model],
    new_model: type[Model],
    dialect: str,
    only: str | None = None,
) -> list[dict]:
    """Ops the core diffs between two single-model schemas (as makemigrations).

    Kept out of the test bodies: `test_schema_replay` replays only the
    assignments and `_write_migration` calls of each fixture, without a
    database.
    """
    import json

    from oxyde.core import migration_compute_diff

    schemas = []
    for current in (old_model, new_model):
        clear_registry()
        register_table(current, overwrite=True)
        schemas.append(extract_current_schema(dialect=dialect))
    ops = json.loads(
        migration_compute_diff(json.dumps(schemas[0]), json.dumps(schemas[1]))
    )
    return ops if only is None else [op for op in ops if op["type"] == only]


async def _assert_relations_exist(db_name: str, expected: set[str]) -> None:
    """Every name is a relation (table, index or sequence) in the schema."""
    wanted = sorted(expected)
    placeholders = ", ".join(f"${i}" for i in range(1, len(wanted) + 1))
    rows = await execute_raw(
        f"SELECT relname FROM pg_class WHERE relname IN ({placeholders})",
        wanted,
        using=db_name,
    )
    names = {row["relname"] for row in rows}
    assert expected <= names, (expected - names, names)


# Two versions of one enum (same name, so the same PostgreSQL type) for the
# "member added" migration. Module level, so model annotations resolve.
_StatusV1 = Enum("Status", {"A": "a", "B": "b"})
_StatusV2 = Enum("Status", {"A": "a", "B": "b", "C": "c"})


class TestNullsDistinctE2E:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "mode", ["column", "index", "partial_index", "default", "explicit_true"]
    )
    async def test_create_tables_null_uniqueness(self, empty_db, mode):
        database, _ = empty_db

        class Contact(Model):
            id: int | None = Field(default=None, db_pk=True)
            email: str | None = Field(
                default=None,
                db_unique=mode in ("column", "default", "explicit_true"),
                db_nulls_distinct=False
                if mode == "column"
                else True
                if mode == "explicit_true"
                else None,
            )

            class Meta:
                is_table = True
                table_name = "null_contacts"
                indexes = (
                    [
                        Index(
                            ["email"],
                            unique=True,
                            nulls_distinct=False,
                            method="btree",
                            where="email IS NULL" if mode == "partial_index" else None,
                        )
                    ]
                    if mode in ("index", "partial_index")
                    else []
                )

        await create_tables(database)
        await Contact.objects.create(email=None, using=database.name)
        if mode in ("column", "index", "partial_index"):
            with pytest.raises(UniqueViolationError):
                await Contact.objects.create(email=None, using=database.name)
            assert await Contact.objects.count(using=database.name) == 1
        else:
            await Contact.objects.create(email=None, using=database.name)
            assert await Contact.objects.count(using=database.name) == 2

    @pytest.mark.asyncio
    @pytest.mark.parametrize("kind", ["column", "index"])
    @pytest.mark.parametrize("enabled", [True, False])
    async def test_toggle_forward_and_reverse(self, empty_db, tmp_path, kind, enabled):
        database, dialect = empty_db
        tbl = f"contacts_{uuid.uuid4().hex[:8]}"
        index_name = f"{tbl}_email_key" if kind == "column" else f"{tbl}_email_idx"

        class Before(Model):
            id: int | None = Field(default=None, db_pk=True)
            email: str | None = Field(
                default=None,
                db_unique=kind == "column",
                db_nulls_distinct=False if kind == "column" and not enabled else None,
            )

            class Meta:
                is_table = True
                table_name = tbl
                indexes = (
                    [
                        Index(
                            ["email"],
                            unique=True,
                            nulls_distinct=None if enabled else False,
                        )
                    ]
                    if kind == "index"
                    else []
                )

        class After(Model):
            id: int | None = Field(default=None, db_pk=True)
            email: str | None = Field(
                default=None,
                db_unique=kind == "column",
                db_nulls_distinct=False if kind == "column" and enabled else None,
            )

            class Meta:
                is_table = True
                table_name = tbl
                indexes = (
                    [
                        Index(
                            ["email"],
                            unique=True,
                            nulls_distinct=False if enabled else None,
                        )
                    ]
                    if kind == "index"
                    else []
                )

        _write_migration(tmp_path, [], [Before], dialect, "initial")
        await apply_migrations(migrations_dir=str(tmp_path), db_alias=database.name)
        _write_migration(tmp_path, [Before], [After], dialect, "toggle_nulls")
        await apply_migrations(migrations_dir=str(tmp_path), db_alias=database.name)

        async def assert_null_behavior(expected):
            rows = await execute_raw(
                "SELECT i.indnullsnotdistinct AS enabled FROM pg_index i "
                "JOIN pg_class c ON c.oid = i.indexrelid WHERE c.relname = $1",
                [index_name],
                using=database.name,
            )
            assert rows == [{"enabled": expected}]
            await After.objects.create(email=None, using=database.name)
            if expected:
                with pytest.raises(UniqueViolationError):
                    await After.objects.create(email=None, using=database.name)
            else:
                await After.objects.create(email=None, using=database.name)
            await After.objects.filter(email__isnull=True).delete(using=database.name)

        await assert_null_behavior(enabled)
        await rollback_migrations(
            steps=1, migrations_dir=str(tmp_path), db_alias=database.name
        )
        await assert_null_behavior(not enabled)


class TestCreateTableE2E:
    @pytest.mark.asyncio
    async def test_create_and_drop_table(self, empty_db, tmp_path):
        database, dialect = empty_db
        suffix = uuid.uuid4().hex[:8]
        tbl = f"users_{suffix}"

        class UserV1(Model):
            id: int | None = Field(default=None, db_pk=True)
            email: str = Field(max_length=255)

            class Meta:
                is_table = True
                table_name = tbl

        _write_migration(tmp_path, [], [UserV1], dialect, f"create_{suffix}")
        await apply_migrations(migrations_dir=str(tmp_path), db_alias=database.name)
        assert await _table_exists(database.name, tbl, dialect)

        _write_migration(tmp_path, [UserV1], [], dialect, f"drop_{suffix}")
        await apply_migrations(migrations_dir=str(tmp_path), db_alias=database.name)
        assert not await _table_exists(database.name, tbl, dialect)


class TestAddDropColumnE2E:
    @pytest.mark.asyncio
    async def test_add_column(self, empty_db, tmp_path):
        database, dialect = empty_db
        suffix = uuid.uuid4().hex[:8]
        tbl = f"users_{suffix}"

        class UserV1(Model):
            id: int | None = Field(default=None, db_pk=True)
            email: str = Field(max_length=255)

            class Meta:
                is_table = True
                table_name = tbl

        class UserV2(Model):
            id: int | None = Field(default=None, db_pk=True)
            email: str = Field(max_length=255)
            nickname: str | None = Field(default=None, db_nullable=True, max_length=100)

            class Meta:
                is_table = True
                table_name = tbl

        _write_migration(tmp_path, [], [UserV1], dialect, f"create_{suffix}")
        _write_migration(tmp_path, [UserV1], [UserV2], dialect, f"add_nick_{suffix}")

        await apply_migrations(migrations_dir=str(tmp_path), db_alias=database.name)
        assert await _column_exists(database.name, tbl, "nickname", dialect)

    @pytest.mark.asyncio
    async def test_drop_column(self, empty_db, tmp_path):
        database, dialect = empty_db
        suffix = uuid.uuid4().hex[:8]
        tbl = f"users_{suffix}"

        class UserV1(Model):
            id: int | None = Field(default=None, db_pk=True)
            email: str = Field(max_length=255)
            deprecated: str | None = Field(
                default=None, db_nullable=True, max_length=100
            )

            class Meta:
                is_table = True
                table_name = tbl

        class UserV2(Model):
            id: int | None = Field(default=None, db_pk=True)
            email: str = Field(max_length=255)

            class Meta:
                is_table = True
                table_name = tbl

        _write_migration(tmp_path, [], [UserV1], dialect, f"create_{suffix}")
        _write_migration(
            tmp_path, [UserV1], [UserV2], dialect, f"drop_deprecated_{suffix}"
        )

        pass

        await apply_migrations(migrations_dir=str(tmp_path), db_alias=database.name)
        assert not await _column_exists(database.name, tbl, "deprecated", dialect)
        assert await _column_exists(database.name, tbl, "email", dialect)


class TestIndexE2E:
    @pytest.mark.asyncio
    async def test_create_and_drop_index(self, empty_db, tmp_path):
        database, dialect = empty_db
        suffix = uuid.uuid4().hex[:8]
        tbl = f"users_{suffix}"
        idx_name = f"idx_{tbl}_email"

        class UserV1(Model):
            id: int | None = Field(default=None, db_pk=True)
            email: str = Field(max_length=255)

            class Meta:
                is_table = True
                table_name = tbl

        class UserV2(Model):
            id: int | None = Field(default=None, db_pk=True)
            email: str = Field(max_length=255)

            class Meta:
                is_table = True
                table_name = tbl
                indexes = [Index(fields=["email"], name=idx_name)]

        _write_migration(tmp_path, [], [UserV1], dialect, f"create_{suffix}")
        _write_migration(tmp_path, [UserV1], [UserV2], dialect, f"add_idx_{suffix}")
        _write_migration(tmp_path, [UserV2], [UserV1], dialect, f"drop_idx_{suffix}")

        # Apply first two — index should exist
        await apply_migrations(
            migrations_dir=str(tmp_path),
            db_alias=database.name,
            target="0002",
        )
        assert await _index_exists(database.name, idx_name, dialect)

        # Apply the third — index gone
        await apply_migrations(migrations_dir=str(tmp_path), db_alias=database.name)
        assert not await _index_exists(database.name, idx_name, dialect)


class TestExpressionIndexE2E:
    """Expression / operator-class indexes against a real PostgreSQL.

    PostgreSQL stores a normalized expression (``lower((email)::text)``), so the
    catalog text is only checked for fragments. The EXPLAIN checks are the real
    proof: a naturally written query must pick the index.
    """

    @staticmethod
    async def _indexdef(db_name: str, index_name: str) -> str:
        rows = await execute_raw(
            "SELECT indexdef FROM pg_indexes WHERE indexname = $1",
            [index_name],
            using=db_name,
        )
        return rows[0]["indexdef"]

    @staticmethod
    async def _plan(db_name: str, query: str) -> str:
        from oxyde import atomic

        # SET LOCAL needs the transaction's connection; it discourages seq scans
        # so the empty table still shows whether the index is usable.
        async with atomic(using=db_name):
            await execute_raw("SET LOCAL enable_seqscan = off", using=db_name)
            rows = await execute_raw(f"EXPLAIN {query}", using=db_name)
        return "\n".join(str(next(iter(row.values()))) for row in rows)

    @classmethod
    async def _assert_plan_uses(cls, db_name: str, query: str, index_name: str) -> None:
        plan = await cls._plan(db_name, query)
        assert index_name in plan, plan

    @staticmethod
    def _assert_no_pending_diff(
        tmp_path: Path, model: type[Model], dialect: str
    ) -> None:
        import json

        from oxyde.core import migration_compute_diff
        from oxyde.migrations.replay import replay_migrations

        clear_registry()
        register_table(model, overwrite=True)
        current = extract_current_schema(dialect=dialect)
        replayed = replay_migrations(str(tmp_path))
        assert (
            json.loads(
                migration_compute_diff(json.dumps(replayed), json.dumps(current))
            )
            == []
        )

    @pytest.mark.asyncio
    async def test_indexes_are_created_used_and_dropped(self, empty_db, tmp_path):
        database, dialect = empty_db
        suffix = uuid.uuid4().hex[:8]
        tbl = f"accounts_{suffix}"
        ix_lower = f"ux_{suffix}_email_lower"
        ix_qty = f"ix_{suffix}_qty_default"
        ix_name = f"ix_{suffix}_name_pattern"

        class V1(Model):
            id: int | None = Field(default=None, db_pk=True)
            email: str = Field(max_length=255, db_column="email_address")
            name: str = Field(max_length=100)
            qty: int = 0

            class Meta:
                is_table = True
                table_name = tbl

        class V2(Model):
            id: int | None = Field(default=None, db_pk=True)
            email: str = Field(max_length=255, db_column="email_address")
            name: str = Field(max_length=100)
            qty: int = 0

            class Meta:
                is_table = True
                table_name = tbl
                indexes = [
                    Index((Lower("email"),), unique=True, name=ix_lower),
                    Index((Coalesce("qty", 1),), name=ix_qty),
                    Index(("name",), opclasses=("text_pattern_ops",), name=ix_name),
                ]

        _write_migration(tmp_path, [], [V1], dialect, f"create_{suffix}")
        _write_migration(tmp_path, [V1], [V2], dialect, f"add_idx_{suffix}")
        await apply_migrations(migrations_dir=str(tmp_path), db_alias=database.name)

        assert "lower(" in await self._indexdef(database.name, ix_lower)
        assert "COALESCE(" in await self._indexdef(database.name, ix_qty)
        assert "text_pattern_ops" in await self._indexdef(database.name, ix_name)

        await self._assert_plan_uses(
            database.name,
            f"SELECT * FROM {tbl} WHERE lower(email_address) = 'x'",
            ix_lower,
        )
        await self._assert_plan_uses(
            database.name, f"SELECT * FROM {tbl} WHERE COALESCE(qty, 1) = 5", ix_qty
        )
        await self._assert_plan_uses(
            database.name, f"SELECT * FROM {tbl} WHERE name LIKE 'abc%'", ix_name
        )

        # The unique expression index enforces case-insensitive uniqueness.
        await execute_raw(
            f"INSERT INTO {tbl} (email_address, name) VALUES ($1, $2)",
            ["A@x.io", "a"],
            using=database.name,
        )
        # execute_raw surfaces the core's own exception type, so match the message.
        with pytest.raises(Exception, match="duplicate key value violates unique"):
            await execute_raw(
                f"INSERT INTO {tbl} (email_address, name) VALUES ($1, $2)",
                ["a@X.io", "b"],
                using=database.name,
            )

        # No pending changes: a new diff against the replayed history is empty.
        self._assert_no_pending_diff(tmp_path, V2, dialect)

        # Downgrade drops them.
        await rollback_migrations(
            migrations_dir=str(tmp_path), db_alias=database.name, steps=1
        )
        for name in (ix_lower, ix_qty, ix_name):
            assert not await _index_exists(database.name, name, dialect)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("inline", [True, False])
    @pytest.mark.parametrize("fallback", [[1, 2], []])
    async def test_array_and_binary_literals_survive_generation_and_replay(
        self, empty_db, tmp_path, inline, fallback
    ):
        database, dialect = empty_db
        suffix = uuid.uuid4().hex[:8]
        tbl = f"literals_{suffix}"
        ix_tags, ix_data = f"ix_tags_{suffix}", f"ix_data_{suffix}"
        binary = b"\x00\xff'\\fallback" if fallback else b""

        class V1(Model):
            id: int | None = Field(default=None, db_pk=True)
            tags: list[int] | None = Field(default=None, db_column="tag_ids")
            data: bytes | None = None

            class Meta:
                is_table = True
                table_name = tbl

        class V2(Model):
            id: int | None = Field(default=None, db_pk=True)
            tags: list[int] | None = Field(default=None, db_column="tag_ids")
            data: bytes | None = None

            class Meta:
                is_table = True
                table_name = tbl
                indexes = [
                    Index((Coalesce("tags", fallback),), name=ix_tags),
                    Index((Coalesce("data", binary),), name=ix_data),
                ]

        if inline:
            _write_migration(tmp_path, [], [V2], dialect, f"create_{suffix}")
        else:
            _write_migration(tmp_path, [], [V1], dialect, f"create_{suffix}")
            _write_migration(tmp_path, [V1], [V2], dialect, f"indexes_{suffix}")
        await apply_migrations(migrations_dir=str(tmp_path), db_alias=database.name)
        self._assert_no_pending_diff(tmp_path, V2, dialect)

        array_sql = "ARRAY[1,2]::bigint[]" if fallback else "'{}'::bigint[]"
        binary_sql = f"'\\x{binary.hex()}'::bytea"
        await self._assert_plan_uses(
            database.name,
            f"SELECT * FROM {tbl} WHERE COALESCE(tag_ids, {array_sql}) = {array_sql}",
            ix_tags,
        )
        await self._assert_plan_uses(
            database.name,
            f"SELECT * FROM {tbl} WHERE COALESCE(data, {binary_sql}) = {binary_sql}",
            ix_data,
        )
        await rollback_migrations(
            migrations_dir=str(tmp_path), db_alias=database.name, steps=1
        )
        assert not await _index_exists(database.name, ix_tags, dialect)
        assert not await _index_exists(database.name, ix_data, dialect)

    @pytest.mark.asyncio
    async def test_unique_opclass_index_precedes_a_new_foreign_key(
        self, empty_db, tmp_path
    ):
        database, dialect = empty_db
        suffix = uuid.uuid4().hex[:8]
        parent_table, child_table = f"parent_{suffix}", f"child_{suffix}"
        ix_code = f"ux_code_{suffix}"

        class ParentV1(Model):
            id: int | None = Field(default=None, db_pk=True)
            code: str

            class Meta:
                is_table = True
                table_name = parent_table

        class ParentV2(Model):
            id: int | None = Field(default=None, db_pk=True)
            code: str

            class Meta:
                is_table = True
                table_name = parent_table
                indexes = [
                    Index(
                        ("code",),
                        unique=True,
                        opclasses=("text_pattern_ops",),
                        name=ix_code,
                    )
                ]

        class Child(Model):
            id: int | None = Field(default=None, db_pk=True)
            parent: ParentV2 = Field(db_fk="code")

            class Meta:
                is_table = True
                table_name = child_table

        _write_migration(tmp_path, [], [ParentV1], dialect, f"create_{suffix}")
        _write_migration(
            tmp_path, [ParentV1], [ParentV2, Child], dialect, f"child_{suffix}"
        )
        await apply_migrations(migrations_dir=str(tmp_path), db_alias=database.name)
        assert await _fk_exists(database.name, f"fk_{child_table}_parent_code", dialect)
        await rollback_migrations(
            migrations_dir=str(tmp_path), db_alias=database.name, steps=1
        )
        assert not await _table_exists(database.name, child_table, dialect)
        assert not await _index_exists(database.name, ix_code, dialect)

    @pytest.mark.asyncio
    async def test_enum_member_added_keeps_expression_indexes(self, empty_db, tmp_path):
        database, dialect = empty_db
        suffix = uuid.uuid4().hex[:8]
        tbl = f"tagged_{suffix}"
        ix_status = f"ix_{suffix}_status"
        ix_tags = f"ix_{suffix}_tags"

        class V1(Model):
            id: int | None = Field(default=None, db_pk=True)
            status: _StatusV1 | None = None
            tags: list[_StatusV1] | None = None

            class Meta:
                is_table = True
                table_name = tbl
                indexes = [
                    Index((Coalesce("status", _StatusV1("a")),), name=ix_status),
                    Index((Coalesce("tags", []),), name=ix_tags),
                ]

        class V2(Model):
            id: int | None = Field(default=None, db_pk=True)
            status: _StatusV2 | None = None
            tags: list[_StatusV2] | None = None

            class Meta:
                is_table = True
                table_name = tbl
                indexes = [
                    Index((Coalesce("status", _StatusV2("a")),), name=ix_status),
                    Index((Coalesce("tags", []),), name=ix_tags),
                ]

        v1, v2 = V1, V2

        ops = _diff_ops(v1, v2, dialect)
        # The enum grew. The indexes did not change: no drop/create pair.
        assert [op["type"] for op in ops] == ["add_enum_value"]

        _write_migration(tmp_path, [], [v1], dialect, f"create_{suffix}")
        _write_migration(tmp_path, [v1], [v2], dialect, f"add_member_{suffix}")
        await apply_migrations(migrations_dir=str(tmp_path), db_alias=database.name)
        assert await _index_exists(database.name, ix_status, dialect)
        assert await _index_exists(database.name, ix_tags, dialect)
        self._assert_no_pending_diff(tmp_path, v2, dialect)

    @pytest.mark.asyncio
    async def test_dropping_a_column_needs_no_separate_index_drop(
        self, empty_db, tmp_path
    ):
        database, dialect = empty_db
        suffix = uuid.uuid4().hex[:8]
        tbl = f"people_{suffix}"
        ix_lower = f"ix_{suffix}_email_lower"

        class V1(Model):
            id: int | None = Field(default=None, db_pk=True)
            email: str = Field(max_length=255)
            name: str = Field(max_length=100)

            class Meta:
                is_table = True
                table_name = tbl
                indexes = [Index((Lower("email"),), name=ix_lower)]

        class V2(Model):
            id: int | None = Field(default=None, db_pk=True)
            name: str = Field(max_length=100)

            class Meta:
                is_table = True
                table_name = tbl

        _write_migration(tmp_path, [], [V1], dialect, f"create_{suffix}")
        await apply_migrations(migrations_dir=str(tmp_path), db_alias=database.name)
        assert await _index_exists(database.name, ix_lower, dialect)

        # A migration written by hand drops the column and nothing else.
        column_only = _diff_ops(V1, V2, dialect, only="drop_column")
        assert len(column_only) == 1
        generate_migration_file(
            column_only, migrations_dir=tmp_path, name=f"drop_email_{suffix}"
        )
        await apply_migrations(migrations_dir=str(tmp_path), db_alias=database.name)

        # PostgreSQL dropped the index together with the column ...
        assert not await _column_exists(database.name, tbl, "email", dialect)
        assert not await _index_exists(database.name, ix_lower, dialect)
        # ... and the replayed state agrees, so nothing is left to diff.
        self._assert_no_pending_diff(tmp_path, V2, dialect)

    @pytest.mark.asyncio
    async def test_implicit_relation_names_match_what_postgres_creates(
        self, empty_db, tmp_path
    ):
        database, dialect = empty_db
        tbl = "a" * 60

        class Long(Model):
            id: int | None = Field(default=None, db_pk=True)
            code: str = Field(max_length=20, db_unique=True)

            class Meta:
                is_table = True
                table_name = tbl

        _write_migration(tmp_path, [], [Long], dialect, "create_long")
        await apply_migrations(migrations_dir=str(tmp_path), db_alias=database.name)

        # PostgreSQL shortens the longer name and keeps the suffix.
        await _assert_relations_exist(
            database.name,
            {"a" * 58 + "_pkey", "a" * 54 + "_code_key", "a" * 56 + "_id_seq"},
        )

        # So an explicit index with one of those names is caught before migrate.
        for taken in ("a" * 58 + "_pkey", "a" * 54 + "_code_key", "a" * 56 + "_id_seq"):

            class Clash(Model):
                id: int | None = Field(default=None, db_pk=True)
                code: str = Field(max_length=20, db_unique=True)

                class Meta:
                    is_table = True
                    table_name = tbl
                    indexes = [Index(("code",), name=taken)]

            clear_registry()
            register_table(Clash, overwrite=True)
            with pytest.raises(ValueError, match="clashes with"):
                extract_current_schema(dialect=dialect)

    @pytest.mark.asyncio
    async def test_alter_unique_finds_the_constraint_create_table_made(
        self, empty_db, tmp_path
    ):
        database, dialect = empty_db
        tbl = "a" * 60
        # What PostgreSQL names an inline UNIQUE here: the longer name is
        # shortened and the `_key` suffix is kept.
        constraint = "a" * 54 + "_code_key"

        class V1(Model):
            id: int | None = Field(default=None, db_pk=True)
            code: str = Field(max_length=20, db_unique=True)

            class Meta:
                is_table = True
                table_name = tbl

        class V2(Model):
            id: int | None = Field(default=None, db_pk=True)
            code: str = Field(max_length=20)

            class Meta:
                is_table = True
                table_name = tbl

        class V3(Model):
            id: int | None = Field(default=None, db_pk=True)
            code: str = Field(max_length=20, db_unique=True)

            class Meta:
                is_table = True
                table_name = tbl

        _write_migration(tmp_path, [], [V1], dialect, "create_long_unique")
        _write_migration(tmp_path, [V1], [V2], dialect, "drop_unique")
        _write_migration(tmp_path, [V2], [V3], dialect, "add_unique")

        # The drop must name the constraint CREATE TABLE made, or this fails
        # with "constraint ... does not exist".
        await apply_migrations(migrations_dir=str(tmp_path), db_alias=database.name)
        # The add then recreated it under the same name PostgreSQL chose.
        await _assert_relations_exist(database.name, {constraint})


class TestDropForeignKeyBugRegressionE2E:
    """The exact scenario from the bug report, driven end-to-end against a real DB.

    PostgreSQL supports ALTER TABLE DROP CONSTRAINT.
    """

    @pytest.mark.asyncio
    async def test_remove_fk_keep_column(self, empty_db, tmp_path):
        database, dialect = empty_db
        suffix = uuid.uuid4().hex[:8]
        authors = f"authors_{suffix}"
        books = f"books_{suffix}"
        fk_name = f"fk_{books}_author_id"

        class AuthorV1(Model):
            id: int | None = Field(default=None, db_pk=True)
            name: str = Field(max_length=100)

            class Meta:
                is_table = True
                table_name = authors

        class BookV1(Model):
            id: int | None = Field(default=None, db_pk=True)
            title: str = Field(max_length=200)
            author: AuthorV1 | None = Field(default=None, db_on_delete="CASCADE")

            class Meta:
                is_table = True
                table_name = books

        class AuthorV2(Model):
            id: int | None = Field(default=None, db_pk=True)
            name: str = Field(max_length=100)

            class Meta:
                is_table = True
                table_name = authors

        class BookV2(Model):
            id: int | None = Field(default=None, db_pk=True)
            title: str = Field(max_length=200)
            author_id: int | None = Field(default=None, db_nullable=True)

            class Meta:
                is_table = True
                table_name = books

        _write_migration(tmp_path, [], [AuthorV1, BookV1], dialect, f"initial_{suffix}")
        _write_migration(
            tmp_path,
            [AuthorV1, BookV1],
            [AuthorV2, BookV2],
            dialect,
            f"drop_fk_{suffix}",
        )

        # First migration creates tables + FK
        await apply_migrations(
            migrations_dir=str(tmp_path),
            db_alias=database.name,
            target="0001",
        )
        assert await _fk_exists(database.name, fk_name, dialect)

        # Second migration drops the FK — this is where the bug manifested
        await apply_migrations(migrations_dir=str(tmp_path), db_alias=database.name)
        assert not await _fk_exists(database.name, fk_name, dialect)
        assert await _column_exists(database.name, books, "author_id", dialect)


class TestUpgradeDowngradeSymmetryE2E:
    @pytest.mark.asyncio
    async def test_rollback_restores_state(self, empty_db, tmp_path):
        database, dialect = empty_db
        suffix = uuid.uuid4().hex[:8]
        tbl = f"users_{suffix}"

        class UserV1(Model):
            id: int | None = Field(default=None, db_pk=True)
            email: str = Field(max_length=255)

            class Meta:
                is_table = True
                table_name = tbl

        class UserV2(Model):
            id: int | None = Field(default=None, db_pk=True)
            email: str = Field(max_length=255)
            nickname: str | None = Field(default=None, db_nullable=True, max_length=100)

            class Meta:
                is_table = True
                table_name = tbl

        _write_migration(tmp_path, [], [UserV1], dialect, f"create_{suffix}")
        _write_migration(tmp_path, [UserV1], [UserV2], dialect, f"add_nick_{suffix}")

        await apply_migrations(migrations_dir=str(tmp_path), db_alias=database.name)
        assert await _column_exists(database.name, tbl, "nickname", dialect)

        await rollback_migrations(
            steps=1, migrations_dir=str(tmp_path), db_alias=database.name
        )
        assert not await _column_exists(database.name, tbl, "nickname", dialect)
        assert await _column_exists(database.name, tbl, "email", dialect)


class TestIndexNamesAndRenamesE2E:
    """PostgreSQL's identifier truncation and column renames under indexes."""

    @pytest.mark.asyncio
    async def test_overlong_index_name_is_created_and_dropped_by_full_name(
        self, empty_db, tmp_path
    ):
        # PostgreSQL truncates identifiers to 63 bytes in every statement, so a
        # DROP INDEX by the full name must hit the truncated index. This is the
        # premise for accepting long names (the Rust check only rejects names
        # that collide after truncation).
        database, dialect = empty_db
        suffix = uuid.uuid4().hex[:8]
        tbl = f"long_{suffix}"
        full_name = f"ix_{suffix}_" + "x" * 70
        stored_name = full_name.encode()[:63].decode()

        class V1(Model):
            id: int | None = Field(default=None, db_pk=True)
            email: str = Field(max_length=255)

            class Meta:
                is_table = True
                table_name = tbl

        class V2(Model):
            id: int | None = Field(default=None, db_pk=True)
            email: str = Field(max_length=255)

            class Meta:
                is_table = True
                table_name = tbl
                indexes = [Index((Lower("email"),), name=full_name)]

        _write_migration(tmp_path, [], [V1], dialect, f"create_{suffix}")
        _write_migration(tmp_path, [V1], [V2], dialect, f"add_long_{suffix}")
        await apply_migrations(migrations_dir=str(tmp_path), db_alias=database.name)
        assert await _index_exists(database.name, stored_name, dialect)

        await rollback_migrations(
            migrations_dir=str(tmp_path), db_alias=database.name, steps=1
        )
        assert not await _index_exists(database.name, stored_name, dialect)

    @pytest.mark.asyncio
    async def test_rename_column_keeps_expression_index_in_sync(
        self, empty_db, tmp_path
    ):
        database, dialect = empty_db
        suffix = uuid.uuid4().hex[:8]
        tbl = f"ren_{suffix}"
        ix = f"ix_{suffix}_lower"

        class Before(Model):
            id: int | None = Field(default=None, db_pk=True)
            email: str = Field(max_length=255)

            class Meta:
                is_table = True
                table_name = tbl
                indexes = [Index((Lower("email"),), name=ix)]

        class After(Model):
            id: int | None = Field(default=None, db_pk=True)
            mail: str = Field(max_length=255)

            class Meta:
                is_table = True
                table_name = tbl
                indexes = [Index((Lower("mail"),), name=ix)]

        _write_migration(tmp_path, [], [Before], dialect, f"create_{suffix}")
        # Hand-written rename, as a user would author it: no index operations.
        generate_migration_file(
            [
                {
                    "type": "rename_column",
                    "table": tbl,
                    "old_name": "email",
                    "new_name": "mail",
                }
            ],
            migrations_dir=tmp_path,
            name=f"rename_{suffix}",
        )
        await apply_migrations(migrations_dir=str(tmp_path), db_alias=database.name)
        assert await _index_exists(database.name, ix, dialect)

        # Replay follows the rename into the expression, so the next
        # makemigrations sees no change (no spurious DROP/CREATE INDEX).
        TestExpressionIndexE2E._assert_no_pending_diff(tmp_path, After, dialect)


class TestDeclaredExtensions:
    @pytest.mark.asyncio
    async def test_extension_migrates_survives_rollback_and_can_be_explicitly_dropped(
        self, empty_db, tmp_path
    ):
        database, dialect = empty_db
        tbl = f"extension_docs_{uuid.uuid4().hex[:8]}"
        idx = f"{tbl}_title_trgm"

        class Document(Model):
            id: int | None = Field(default=None, db_pk=True)
            title: str

            class Meta:
                is_table = True
                table_name = tbl
                extensions = ("pg_trgm",)
                indexes = [
                    Index(
                        ("title",),
                        method="gin",
                        opclasses=("gin_trgm_ops",),
                        name=idx,
                    )
                ]

        _write_migration(tmp_path, [], [Document], dialect, "extensions")
        await apply_migrations(str(tmp_path), database.name)
        assert await execute_raw(
            "SELECT 1 FROM pg_extension WHERE extname = 'pg_trgm'", using=database.name
        )
        assert await _index_exists(database.name, idx, dialect)
        await Document.objects.create(title="PostgreSQL extensions", using=database.name)
        assert await Document.objects.count(using=database.name) == 1

        await rollback_migrations(
            steps=1, migrations_dir=str(tmp_path), db_alias=database.name
        )
        assert not await _table_exists(database.name, tbl, dialect)
        assert await execute_raw(
            "SELECT 1 FROM pg_extension WHERE extname = 'pg_trgm'", using=database.name
        )

        # Uninstalling requires an explicit handwritten migration.
        manual = tmp_path / "manual"
        manual.mkdir()
        (manual / "0001_drop_extension.py").write_text(
            "depends_on = None\n\ndef upgrade(ctx):\n    ctx.drop_extension('pg_trgm')\n"
            "\ndef downgrade(ctx):\n    ctx.ensure_extension('pg_trgm')\n"
        )
        await apply_migrations(str(manual), database.name)
        assert not await execute_raw(
            "SELECT 1 FROM pg_extension WHERE extname = 'pg_trgm'", using=database.name
        )


@pytest.mark.asyncio
async def test_same_name_fk_delete_rule_changes_and_rolls_back(
    empty_db, tmp_path, monkeypatch
):
    from types import SimpleNamespace

    from typer.testing import CliRunner

    from oxyde.cli import migrations as cli

    db, dialect = empty_db

    class Parent(Model):
        id: int = Field(db_pk=True)

        class Meta:
            is_table = True
            table_name = "fk_parents"

    def child_model(on_delete):
        class Child(Model):
            id: int = Field(db_pk=True)
            parent: Parent | None = Field(default=None, db_on_delete=on_delete)

            class Meta:
                is_table = True
                table_name = "fk_children"

        return Child

    _write_migration(tmp_path, [], [Parent, child_model("CASCADE")], dialect, "initial")
    await apply_migrations(str(tmp_path), db_alias=db.name)

    async def delete_rule():
        [row] = await execute_raw(
            "SELECT delete_rule FROM information_schema.referential_constraints "
            "WHERE constraint_schema = current_schema() AND constraint_name = $1",
            ["fk_fk_children_parent_id"],
            client=db,
        )
        return row["delete_rule"]

    assert await delete_rule() == "CASCADE"
    child_model("SET NULL")
    monkeypatch.setattr("oxyde.codegen.write_stubs", lambda _: None)
    monkeypatch.setattr(cli, "import_models", lambda _: 2)
    monkeypatch.setattr(
        cli,
        "load_config_or_exit",
        lambda: SimpleNamespace(models=[], migrations_dir=tmp_path, dialect=dialect),
    )
    result = CliRunner().invoke(
        cli.app, ["makemigrations", "--name", "change_delete_rule"]
    )
    assert result.exit_code == 0, result.output
    assert "Found 2 operation(s)" in result.output
    await apply_migrations(str(tmp_path), db_alias=db.name)
    assert await delete_rule() == "SET NULL"
    await rollback_migrations(1, str(tmp_path), db_alias=db.name)
    assert await delete_rule() == "CASCADE"


@pytest.mark.asyncio
async def test_composite_key_generated_upgrade_and_downgrade(empty_db, tmp_path):
    db, dialect = empty_db

    class Original(Model):
        id: int | None = Field(default=None, db_pk=True)
        part: int | None = None

        class Meta:
            is_table = True
            table_name = "events"

    class Composite(Model):
        id: int | None = Field(default=None, db_pk=True)
        part: int | None = None

        class Meta:
            is_table = True
            table_name = "events"
            primary_key = ("part", "id")

    _write_migration(tmp_path, [], [Original], dialect, "initial")
    await apply_migrations(str(tmp_path), db_alias=db.name)
    await execute_raw(
        'ALTER TABLE events RENAME CONSTRAINT events_pkey TO "custom pk"', client=db
    )
    first = await Original.objects.create(part=1, using=db.name)

    async def catalog():
        return (
            await execute_raw(
                "SELECT c.oid::bigint AS oid, ARRAY(SELECT a.attname::text FROM unnest(c.conkey) "
                "WITH ORDINALITY k(num,pos) JOIN pg_attribute a ON a.attrelid=c.conrelid "
                "AND a.attnum=k.num ORDER BY pos) AS cols, "
                "pg_get_serial_sequence('events','id')::regclass::oid::bigint AS seq, "
                "(SELECT pg_get_expr(d.adbin, d.adrelid) FROM pg_attrdef d JOIN pg_attribute a "
                "ON a.attrelid=d.adrelid AND a.attnum=d.adnum WHERE d.adrelid=c.conrelid "
                "AND a.attname='id') AS id_default, "
                "(SELECT attnotnull FROM pg_attribute WHERE attrelid=c.conrelid AND attname='part') AS required "
                "FROM pg_constraint c WHERE c.conrelid='events'::regclass AND c.contype='p'",
                client=db,
            )
        )[0]

    before = await catalog()
    migration = _write_migration(
        tmp_path, [Original], [Composite], dialect, "composite"
    )
    await apply_migrations(str(tmp_path), db_alias=db.name)
    after = await catalog()
    assert after["cols"] == ["part", "id"] and after["required"]
    assert after["seq"] == before["seq"]
    assert after["id_default"] == before["id_default"]
    second = await Composite.objects.create(part=1, using=db.name)
    assert second.id is not None and first.id is not None and second.id > first.id

    from oxyde.migrations.context import MigrationContext
    from oxyde.migrations.utils import load_migration_module

    ctx = MigrationContext(mode="execute")
    module = load_migration_module(migration)
    assert module is not None
    module.upgrade(ctx)
    for stmt in ctx._sql_statements:
        await execute_raw(stmt, client=db)
    assert (await catalog())["oid"] == after["oid"]
    await Composite.objects.create(id=first.id, part=2, using=db.name)
    with pytest.raises(UniqueViolationError):
        await Composite.objects.create(id=first.id, part=2, using=db.name)

    with pytest.raises(Exception, match="unique|duplicat"):
        await rollback_migrations(1, str(tmp_path), db_alias=db.name)
    assert (await catalog())["oid"] == after["oid"]
    await execute_raw("DELETE FROM events WHERE part=2", client=db)
    await rollback_migrations(1, str(tmp_path), db_alias=db.name)
    restored = await catalog()
    assert restored["cols"] == ["id"] and not restored["required"]
    assert restored["seq"] == before["seq"]
    assert restored["id_default"] == before["id_default"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "composite_first,single_unique,explicit_index",
    [(False, True, False), (True, True, False), (True, False, False), (True, False, True)],
)
async def test_retained_foreign_key_survives_primary_key_change_and_rollback(
    empty_db, tmp_path, composite_first, single_unique, explicit_index
):
    db, dialect = empty_db

    class Reading(Model):
        id: int = Field(db_pk=True, db_unique=single_unique)
        observed_at: int

        class Meta:
            is_table = True
            table_name = "readings"

    class Alert(Model):
        id: int = Field(db_pk=True)
        reading: Reading

        class Meta:
            is_table = True
            table_name = "alerts"

    class CompositeReading(Model):
        id: int = Field(db_pk=True, db_unique=not explicit_index)
        observed_at: int

        class Meta:
            is_table = True
            table_name = "readings"
            primary_key = ("id", "observed_at")
            indexes = [Index(("id",), unique=True, name="explicit_reading_id")] if explicit_index else []

    class CompositeAlert(Model):
        id: int = Field(db_pk=True)
        reading: CompositeReading

        class Meta:
            is_table = True
            table_name = "alerts"

    single: list[type[Model]] = [Reading, Alert]
    composite: list[type[Model]] = [CompositeReading, CompositeAlert]
    before, after = (composite, single) if composite_first else (single, composite)
    indexes = ("readings_pkey", "explicit_reading_id" if explicit_index else "readings_id_key")
    previous_index, next_index = indexes[::-1] if composite_first else indexes
    _write_migration(tmp_path, [], before, dialect, "initial")
    await apply_migrations(str(tmp_path), db_alias=db.name)
    await execute_raw("INSERT INTO readings VALUES (1, 10)", client=db)
    await execute_raw("INSERT INTO alerts VALUES (1, 1)", client=db)

    async def referenced_index():
        rows = await execute_raw(
            "SELECT conindid::regclass::text AS index_name FROM pg_constraint "
            "WHERE conrelid = 'alerts'::regclass AND contype = 'f'",
            client=db,
        )
        return rows[0]["index_name"]

    assert await referenced_index() == previous_index
    _write_migration(tmp_path, before, after, dialect, "replace_key")
    await apply_migrations(str(tmp_path), db_alias=db.name)
    assert await referenced_index() == next_index
    with pytest.raises(ForeignKeyViolationError):
        await execute_raw("INSERT INTO alerts VALUES (2, 999)", client=db)

    await rollback_migrations(1, str(tmp_path), db_alias=db.name)
    assert await referenced_index() == previous_index
    assert await execute_raw("SELECT reading_id FROM alerts", client=db) == [
        {"reading_id": 1}
    ]
    with pytest.raises(ForeignKeyViolationError):
        await execute_raw("INSERT INTO alerts VALUES (2, 999)", client=db)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "history,legacy_policy",
    [
        ("fresh", None),
        ("clear", None),
        ("clear", True),
        ("retain", None),
        ("retain", False),
        ("retain", True),
        ("flip_policy", False),
        ("flip_policy", True),
    ],
)
async def test_legacy_scalar_unique_matches_fresh_composite_schema(
    empty_db, tmp_path, history, legacy_policy
):
    db, dialect = empty_db

    flip_policy = history == "flip_policy"

    def model(composite, unique, nulls_not_distinct=False):
        class Reading(Model):
            # A table-level scalar key permits a NULL policy on its field.
            id: int = Field(
                db_pk=not flip_policy,
                db_unique=unique,
                db_nulls_distinct=False if nulls_not_distinct else None,
            )
            part: int

            class Meta:
                is_table = True
                table_name = "readings"
                primary_key = ("id", "part") if composite else ("id",)

        return Reading

    final = model(True, False)
    current = final if history == "fresh" else model(False, True)
    _write_migration(tmp_path, [], [current], dialect, "initial")
    await apply_migrations(str(tmp_path), db_alias=db.name)
    await execute_raw("CREATE INDEX keep_readings_part ON readings (part)", client=db)
    index_oid = "SELECT 'keep_readings_part'::regclass::oid::bigint AS oid"
    unrelated = await execute_raw(index_oid, client=db)
    if legacy_policy is not None:
        # Pre-composite-key ALTER installed this even on the scalar PK. Its
        # live policy can differ after a metadata-only change on that PK.
        clause = "UNIQUE NULLS NOT DISTINCT" if legacy_policy else "UNIQUE"
        await execute_raw(
            f"ALTER TABLE readings ADD CONSTRAINT readings_id_key {clause} (id)",
            client=db,
        )

    async def unique_policies():
        return await execute_raw(
            "SELECT i.indnullsnotdistinct AS policy FROM pg_constraint c "
            "JOIN pg_index i ON i.indexrelid=c.conindid "
            "WHERE c.conrelid='readings'::regclass AND c.contype='u'",
            client=db,
        )

    if flip_policy:
        changed = model(False, True, nulls_not_distinct=True)
        _write_migration(tmp_path, [current], [changed], dialect, "update_policy")
        await apply_migrations(str(tmp_path), db_alias=db.name)
        assert await unique_policies() == [{"policy": legacy_policy}]
        current = changed
    if history == "retain" or flip_policy:
        retained = model(True, True, nulls_not_distinct=flip_policy)
        _write_migration(tmp_path, [current], [retained], dialect, "retain")
        await apply_migrations(str(tmp_path), db_alias=db.name)
        assert await unique_policies() == [{"policy": flip_policy}]
        assert await execute_raw(index_oid, client=db) == unrelated
        current = retained
    if history != "fresh":
        _write_migration(tmp_path, [current], [final], dialect, "clear_unique")
        await apply_migrations(str(tmp_path), db_alias=db.name)
    assert await unique_policies() == []
    assert await execute_raw(index_oid, client=db) == unrelated
    await execute_raw("INSERT INTO readings VALUES (1, 1), (1, 2)", client=db)
    with pytest.raises(UniqueViolationError):
        await final.objects.create(id=1, part=2, using=db.name)


@pytest.mark.asyncio
async def test_clearing_legacy_scalar_unique_rebinds_retained_fk(empty_db, tmp_path):
    db, dialect = empty_db

    class Reading(Model):
        id: int = Field(db_pk=True, db_unique=True)

        class Meta:
            is_table = True
            table_name = "readings"

    class Plain(Model):
        id: int = Field(db_pk=True)

        class Meta:
            is_table = True
            table_name = "readings"

    class Alert(Model):
        reading: Reading

        class Meta:
            is_table = True
            table_name = "alerts"

    class PlainAlert(Model):
        reading: Plain

        class Meta:
            is_table = True
            table_name = "alerts"

    _write_migration(tmp_path, [], [Reading], dialect, "initial")
    await apply_migrations(str(tmp_path), db_alias=db.name)
    # Make the redundant index older than the PK so PostgreSQL uses it for the FK.
    for statement in [
        "ALTER TABLE readings ADD CONSTRAINT readings_id_key UNIQUE (id)",
        "ALTER TABLE readings DROP CONSTRAINT readings_pkey",
        "ALTER TABLE readings ADD PRIMARY KEY (id)",
    ]:
        await execute_raw(statement, client=db)
    _write_migration(tmp_path, [Reading], [Reading, Alert], dialect, "add_fk")
    await apply_migrations(str(tmp_path), db_alias=db.name)
    backing = (
        "SELECT conindid::regclass::text AS idx FROM pg_constraint "
        "WHERE conrelid='alerts'::regclass AND contype='f'"
    )
    assert await execute_raw(backing, client=db) == [{"idx": "readings_id_key"}]
    _write_migration(
        tmp_path, [Reading, Alert], [Plain, PlainAlert], dialect, "clear_unique"
    )
    await apply_migrations(str(tmp_path), db_alias=db.name)
    assert await execute_raw(backing, client=db) == [{"idx": "readings_pkey"}]


@pytest.mark.asyncio
async def test_self_foreign_key_survives_primary_key_change_and_rollback(
    empty_db, tmp_path
):
    db, dialect = empty_db

    class Node(Model):
        id: int = Field(db_pk=True, db_unique=True)
        tenant_id: int
        parent: Node | None = None

        class Meta:
            is_table = True
            table_name = "nodes"

    class CompositeNode(Model):
        id: int = Field(db_pk=True, db_unique=True)
        tenant_id: int
        parent: CompositeNode | None = None

        class Meta:
            is_table = True
            table_name = "nodes"
            primary_key = ("id", "tenant_id")

    _write_migration(tmp_path, [], [Node], dialect, "initial")
    await apply_migrations(str(tmp_path), db_alias=db.name)
    await execute_raw("INSERT INTO nodes VALUES (1, 7, NULL), (2, 7, 1)", client=db)

    _write_migration(tmp_path, [Node], [CompositeNode], dialect, "composite")
    await apply_migrations(str(tmp_path), db_alias=db.name)
    with pytest.raises(ForeignKeyViolationError):
        await execute_raw("INSERT INTO nodes VALUES (3, 7, 999)", client=db)

    await rollback_migrations(1, str(tmp_path), db_alias=db.name)
    assert await execute_raw("SELECT parent_id FROM nodes WHERE id = 2", client=db) == [
        {"parent_id": 1}
    ]
    with pytest.raises(ForeignKeyViolationError):
        await execute_raw("INSERT INTO nodes VALUES (3, 7, 999)", client=db)


@pytest.mark.asyncio
@pytest.mark.parametrize("default", [None, 42])
async def test_generated_serial_to_integer_migration_can_roll_back(
    empty_db, tmp_path, default
):
    db, dialect = empty_db

    class SerialReading(Model):
        id: int = Field(db_pk=True)

        class Meta:
            is_table = True
            table_name = "readings"

    class IntegerReading(Model):
        id: int = Field(
            db_pk=True, db_type="INTEGER", db_default=str(default) if default else None
        )

        class Meta:
            is_table = True
            table_name = "readings"

    _write_migration(tmp_path, [], [SerialReading], dialect, "initial")
    await apply_migrations(str(tmp_path), db_alias=db.name)
    sequence = "SELECT pg_get_serial_sequence('readings', 'id')::regclass::oid::bigint"
    owned = await execute_raw(sequence, client=db)
    insert = "INSERT INTO readings DEFAULT VALUES RETURNING id, pg_typeof(id)::text AS typ"
    assert await execute_raw(insert, client=db) == [{"id": 1, "typ": "bigint"}]
    _write_migration(tmp_path, [SerialReading], [IntegerReading], dialect, "integer")
    await apply_migrations(str(tmp_path), db_alias=db.name)
    assert await execute_raw(insert, client=db) == [{"id": default or 2, "typ": "integer"}]

    await rollback_migrations(1, str(tmp_path), db_alias=db.name)
    assert await execute_raw(sequence, client=db) == owned
    next_id = 2 if default else 3
    assert await execute_raw(insert, client=db) == [{"id": next_id, "typ": "bigint"}]
    assert await execute_raw(insert, client=db) == [{"id": next_id + 1, "typ": "bigint"}]


@pytest.mark.asyncio
async def test_generated_serial_widening_increases_sequence_range(empty_db, tmp_path):
    db, dialect = empty_db

    class SmallReading(Model):
        id: int = Field(db_pk=True, db_type="SMALLSERIAL")

        class Meta:
            is_table = True
            table_name = "readings"

    class BigReading(Model):
        id: int = Field(db_pk=True, db_type="BIGSERIAL")

        class Meta:
            is_table = True
            table_name = "readings"

    _write_migration(tmp_path, [], [SmallReading], dialect, "initial")
    await apply_migrations(str(tmp_path), db_alias=db.name)
    await execute_raw(
        "SELECT setval(pg_get_serial_sequence('readings', 'id'), 32767)",
        client=db,
    )

    _write_migration(tmp_path, [SmallReading], [BigReading], dialect, "widen")
    await apply_migrations(str(tmp_path), db_alias=db.name)
    assert await execute_raw(
        "INSERT INTO readings DEFAULT VALUES RETURNING id", client=db
    ) == [{"id": 32768}]


@pytest.mark.asyncio
@pytest.mark.parametrize("new_type", ["INTEGER", "SERIAL"])
async def test_historical_serial_alteration_keeps_owned_sequence(
    empty_db, tmp_path, new_type
):
    from oxyde.migrations.replay import replay_migrations

    db, dialect = empty_db

    class Reading(Model):
        id: int = Field(db_pk=True)

        class Meta:
            is_table = True
            table_name = "readings"

    initial = _write_migration(tmp_path, [], [Reading], dialect, "initial")
    await apply_migrations(str(tmp_path), db_alias=db.name)
    sequence = "SELECT pg_get_serial_sequence('readings', 'id')::regclass::oid::bigint"
    original = await execute_raw(sequence, client=db)
    await execute_raw("INSERT INTO readings DEFAULT VALUES", client=db)

    (tmp_path / "0002_resize.py").write_text(
        f"depends_on = {initial.stem!r}\n\ndef upgrade(ctx):\n"
        f"    ctx.alter_column('readings', 'id', db_type={new_type!r})\n"
    )
    replayed = replay_migrations(str(tmp_path))
    assert replayed["tables"]["readings"]["fields"][0]["db_type"] == new_type
    await apply_migrations(str(tmp_path), db_alias=db.name)
    assert await execute_raw(sequence, client=db) == original
    assert await execute_raw(
        "INSERT INTO readings DEFAULT VALUES RETURNING id, pg_typeof(id)::text AS typ",
        client=db,
    ) == [{"id": 2, "typ": "integer"}]


def test_manual_key_operation_identifiers_and_fk_dependencies(postgres_database_url):
    import json
    import psycopg2
    from oxyde.core import migration_to_sql

    def ddl(table, columns):
        op = {"type": "alter_primary_key", "table": table, "new": columns}
        return migration_to_sql(json.dumps([op]), "postgres")[0]

    with psycopg2.connect(postgres_database_url) as conn, conn.cursor() as cur:
        cur.execute(
            'CREATE TABLE "events" (id bigint CONSTRAINT "old $$%" PRIMARY KEY, part int)'
        )
        cur.execute("CREATE TABLE children (ref bigint REFERENCES events(id))")
        cur.execute("ALTER TABLE events ADD UNIQUE (id)")
        cur.execute("SAVEPOINT fk_guard")
        with pytest.raises(psycopg2.DatabaseError) as dependency_error:
            cur.execute(ddl("events", ["id", "part"]))
        assert dependency_error.value.pgcode == "2BP01"
        cur.execute("ROLLBACK TO SAVEPOINT fk_guard")
        cur.execute("ALTER TABLE children DROP CONSTRAINT children_ref_fkey")
        cur.execute(ddl("events", ["id", "part"]))
        cur.execute("ALTER TABLE children ADD FOREIGN KEY (ref) REFERENCES events(id)")
        cur.execute("ALTER TABLE children DROP CONSTRAINT children_ref_fkey")
        cur.execute(ddl("events", ["id"]))
        cur.execute("ALTER TABLE children ADD FOREIGN KEY (ref) REFERENCES events(id)")
        cur.execute('CREATE TABLE "odd\'""$$%" ("a""q" int, "b%" int)')
        cur.execute(ddl("odd'\"$$%", ['a"q', "b%"]))
        cur.execute(ddl("odd'\"$$%", ['a"q', "b%"]))


def test_reapplying_long_primary_key_keeps_its_oid_and_uses_a_free_name(
    postgres_database_url,
):
    import json
    import psycopg2
    from psycopg2 import sql
    from oxyde.core import migration_to_sql

    column = "x" * 62 + "élement"
    op = {"type": "alter_primary_key", "table": "events", "new": [column, "part"]}
    ddl = migration_to_sql(json.dumps([op]), "postgres")[0]
    pk = "SELECT oid, conname FROM pg_constraint WHERE conrelid='events'::regclass AND contype='p'"
    with psycopg2.connect(postgres_database_url) as conn, conn.cursor() as cur:
        cur.execute(
            sql.SQL("CREATE TABLE events ({} int, part int, CONSTRAINT events_pkey CHECK (part > 0))")
            .format(sql.Identifier(column))
        )
        cur.execute(ddl)
        cur.execute(pk)
        original = cur.fetchone()
        assert original[1] == "events_pkey1"
        cur.execute(
            sql.SQL("CREATE TABLE child (ref int, part int, FOREIGN KEY (ref, part) REFERENCES events ({}, part))")
            .format(sql.Identifier(column))
        )
        cur.execute(ddl)
        cur.execute(pk)
        assert cur.fetchone() == original
        cur.execute("DROP TABLE child")
        op["new"].reverse()
        cur.execute(migration_to_sql(json.dumps([op]), "postgres")[0])
        cur.execute(pk)
        assert cur.fetchone()[0] != original[0]


@pytest.mark.parametrize("rename,collision,policy,old_effects", [
    (False, False, False, False), (True, False, True, True),
    (True, True, False, False), (True, True, True, False)
])
def test_declared_singleton_uniqueness_survives_key_replacement(
    postgres_database_url, rename, collision, policy, old_effects
):
    import psycopg2
    from oxyde.migrations.context import MigrationContext

    fields = [
        {
            "name": name,
            "column_type": {"kind": "big_integer"},
            "nullable": True,
            "primary_key": name == "id",
            "unique": name == "id",
            "nulls_not_distinct": name == "id" and policy,
        }
        for name in ["id", "part"]
    ]
    ctx = MigrationContext(mode="execute")
    ctx.create_table("samples", fields)
    ctx.alter_primary_key("samples", ["id", "part"])
    if rename:
        ctx.rename_table("samples", "renamed")
        ctx.rename_column("renamed", "id", "new_id")
        ctx.alter_primary_key(
            "renamed", ["new_id"],
            _effects={"drop_unique": ["new_id"], "relax_nullability": ["part"]} if old_effects else None,
        )
    else:
        ctx.alter_primary_key("samples", ["id"])
    create, promote, *restore = ctx._sql_statements
    with psycopg2.connect(postgres_database_url) as conn, conn.cursor() as cur:
        cur.execute(create)
        if collision:
            cur.execute("CREATE TABLE samples_id_key (other int)")
        cur.execute(promote)
        cur.execute("INSERT INTO samples VALUES (5, 1)")
        cur.execute("SAVEPOINT duplicate_scalar")
        with pytest.raises(psycopg2.IntegrityError) as duplicate:
            cur.execute("INSERT INTO samples VALUES (5, 2)")
        tracked = duplicate.value.diag.constraint_name
        assert (tracked != "samples_id_key") == collision
        cur.execute("ROLLBACK TO SAVEPOINT duplicate_scalar")
        for statement in restore[:-1]:
            cur.execute(statement)
        table, column = ("renamed", "new_id") if rename else ("samples", "id")
        cur.execute(f"CREATE UNIQUE INDEX independent_idx ON {table} ({column})")
        if collision:
            cur.execute(f'ALTER TABLE {table} RENAME CONSTRAINT "{tracked}" TO renamed_unique')
            clause = "UNIQUE" if policy else "UNIQUE NULLS NOT DISTINCT"
            cur.execute(f"ALTER TABLE {table} ADD CONSTRAINT opposite_policy {clause} ({column})")
        cur.execute(restore[-1])
        cur.execute(
            "SELECT conname FROM pg_constraint WHERE conrelid=%s::regclass AND contype IN ('u', 'p')",
            (table,),
        )
        remaining = {row[0] for row in cur.fetchall()}
        assert remaining == ({f"{table}_pkey", "opposite_policy"} if collision else {f"{table}_pkey"})
        if collision:
            cur.execute("SELECT relkind FROM pg_class WHERE oid='samples_id_key'::regclass")
            assert cur.fetchone() == ("r",)
        cur.execute("SELECT to_regclass('independent_idx') IS NOT NULL")
        assert cur.fetchone() == (True,)
        cur.execute(f"INSERT INTO {table} VALUES (6, NULL)")


@pytest.mark.parametrize("mode", ["ALWAYS", "BY DEFAULT"])
def test_manual_pk_preserves_sql_identity_nullability(postgres_database_url, mode):
    import psycopg2
    from oxyde.migrations.context import MigrationContext

    fields = [
        {
            "name": name,
            "column_type": {"kind": "big_integer"},
            "db_type": db_type,
            "primary_key": False,
            "nullable": True,
            "unique": False,
        }
        for name, db_type in [
            ("id", f"bigint GENERATED {mode} AS IDENTITY"),
            ("part", None),
        ]
    ]
    ctx = MigrationContext(mode="execute")
    ctx.create_table("samples", fields)
    initial_state = ctx._get_schema_state().to_snapshot()
    ctx.alter_primary_key("samples", ["id", "part"])
    ctx.alter_primary_key("samples", ["part"])
    ctx.drop_primary_key("samples")
    assert ctx._get_schema_state().to_snapshot() == initial_state
    with psycopg2.connect(postgres_database_url) as conn, conn.cursor() as cur:
        create, *changes = ctx._sql_statements
        cur.execute(create)
        sequence_oid_sql = (
            "SELECT pg_get_serial_sequence('samples', 'id')::regclass::oid"
        )
        cur.execute(sequence_oid_sql)
        initial_oid = cur.fetchone()[0]
        for statement in changes:
            cur.execute(statement)
            cur.execute(sequence_oid_sql)
            assert cur.fetchone()[0] == initial_oid
        cur.execute(
            "SELECT attname, attnotnull FROM pg_attribute WHERE attrelid='samples'::regclass AND attnum > 0"
        )
        assert dict(cur.fetchall()) == {"id": True, "part": False}
        cur.execute("INSERT INTO samples DEFAULT VALUES RETURNING id")
        assert cur.fetchone() == (1,)


@pytest.mark.parametrize("replace", [False, True])
@pytest.mark.parametrize("db_type", [None, "bigint NOT NULL CHECK (a > 0)"])
def test_dropping_primary_key_member_respects_survivor_nullability(
    postgres_database_url, db_type, replace
):
    import psycopg2
    from oxyde.migrations.context import MigrationContext

    fields = [
        {
            "name": n,
            "column_type": {"kind": "big_integer"},
            "nullable": True,
            "primary_key": False,
            "unique": False,
        }
        for n in ("a", "b")
    ]
    fields[0]["db_type"] = db_type
    ctx = MigrationContext(mode="execute")
    ctx.create_table("drop_member", fields, primary_key=["a", "b"])
    if replace:
        ctx.alter_primary_key("drop_member", ["b"])
    else:
        ctx.drop_column("drop_member", "b")
    state = ctx._get_schema_state().tables["drop_member"]
    assert state.get("primary_key") == (["b"] if replace else None)
    assert state["fields"][0]["nullable"]
    with psycopg2.connect(postgres_database_url) as conn, conn.cursor() as cur:
        for statement in ctx._sql_statements:
            cur.execute(statement)
        cur.execute(
            "SELECT attnotnull FROM pg_attribute "
            "WHERE attrelid='drop_member'::regclass AND attname='a'"
        )
        assert cur.fetchone() == (db_type is not None,)
        insert = (
            "INSERT INTO drop_member (a, b) VALUES (NULL, 1)"
            if replace
            else "INSERT INTO drop_member (a) VALUES (NULL)"
        )
        if db_type is None:
            cur.execute(insert)
        else:
            cur.execute("SAVEPOINT nullability")
            with pytest.raises(psycopg2.errors.NotNullViolation):
                cur.execute(insert)
            cur.execute("ROLLBACK TO SAVEPOINT nullability")


@pytest.mark.parametrize("local_member", [True, False])
def test_drop_column_preserves_postgres_self_fk_dependencies(
    postgres_database_url, local_member
):
    import psycopg2
    from oxyde.migrations.context import MigrationContext

    fields = [
        {
            "name": n,
            "column_type": {"kind": "big_integer"},
            "nullable": True,
            "primary_key": False,
            "unique": False,
        }
        for n in ("a", "b", "p", "q")
    ]
    ctx = MigrationContext(mode="execute")
    ctx.create_table("nodes", fields, primary_key=["a", "b"])
    ctx.drop_column("nodes", "b")
    create, *drop = ctx._sql_statements
    with psycopg2.connect(postgres_database_url) as conn, conn.cursor() as cur:
        cur.execute(create)
        columns = "p, b" if local_member else "p, q"
        cur.execute(
            f"ALTER TABLE nodes ADD FOREIGN KEY ({columns}) REFERENCES nodes (a,b)"
        )
        if local_member:
            for statement in drop:
                cur.execute(statement)
        else:
            cur.execute("SAVEPOINT before_drop")
            with pytest.raises(psycopg2.DatabaseError) as blocked:
                cur.execute(drop[0])
            assert blocked.value.pgcode == "2BP01"
            cur.execute("ROLLBACK TO SAVEPOINT before_drop")
        cur.execute(
            "SELECT contype FROM pg_constraint WHERE conrelid='nodes'::regclass "
            "AND contype IN ('p','f') ORDER BY contype"
        )
        assert cur.fetchall() == ([] if local_member else [("f",), ("p",)])
        cur.execute(
            "SELECT attnotnull FROM pg_attribute WHERE attrelid='nodes'::regclass AND attname='a'"
        )
        assert cur.fetchone() == (not local_member,)


class _CompositeParent(Model):
    id: int = Field(db_pk=True)
    segment: int
    code: str = Field(default="", db_unique=True, db_column="external_code")
    children: list[_CompositeChild] = Field(db_reverse_fk="parent_code")
    tags: list[_NaturalTag] = Field(db_m2m=True, db_through="_CompositeLink")

    class Meta:
        is_table = True
        table_name = "composite_parent"
        primary_key = ("id", "segment")


class _CompositeChild(Model):
    id: int = Field(db_pk=True)
    parent: _CompositeParent | None = Field(
        default=None, db_fk="code", db_nullable=False
    )

    class Meta:
        is_table = True
        table_name = "composite_child"


class _NaturalTag(Model):
    group: int
    number: int
    code: str = Field(db_unique=True, db_column="tag_code")

    class Meta:
        is_table = True
        table_name = "natural_tag"
        primary_key = ("group", "number")


class _CompositeLink(Model):
    parent: _CompositeParent | None = Field(
        default=None, db_fk="code", db_column="parent_link", db_nullable=False
    )
    tag: _NaturalTag | None = Field(
        default=None, db_fk="code", db_column="tag_link", db_nullable=False
    )

    class Meta:
        is_table = True
        table_name = "composite_link"
        primary_key = ("parent_link", "tag_link")


@pytest.mark.asyncio
async def test_composite_fk_join_and_reverse_prefetch(empty_db):
    db, _ = empty_db

    class BytesOnlyClient:
        async def execute(self, ir):
            return await db.execute(ir)

    for model in [_CompositeParent, _CompositeChild, _NaturalTag, _CompositeLink]:
        register_table(model, overwrite=True)
    await create_tables(db)
    await execute_raw(
        "INSERT INTO composite_parent VALUES (7,1,'alpha'),(7,2,'beta')", client=db
    )
    await execute_raw(
        "INSERT INTO composite_child VALUES (1,'alpha'),(2,'beta')", client=db
    )
    await execute_raw(
        "INSERT INTO natural_tag VALUES (1,2,'first'),(1,3,'second')", client=db
    )
    await execute_raw(
        "INSERT INTO composite_link VALUES ('alpha','second'),('beta','first')",
        client=db,
    )
    for client in (db, BytesOnlyClient()):
        joined = _CompositeChild.objects.join("parent").order_by("id")
        rows = await joined.all(client=client)
        assert [
            (row.id, row.parent.segment if row.parent else None) for row in rows
        ] == [(1, 1), (2, 2)]
        projected = await joined.values().all(client=client)
        assert [row["parent__segment"] for row in projected] == [1, 2]
        parents = (
            await _CompositeParent.objects.prefetch("children")
            .order_by("segment")
            .all(client=client)
        )
        assert [[child.id for child in row.children] for row in parents] == [[1], [2]]
        tagged = (
            await _CompositeParent.objects.prefetch("tags")
            .order_by("segment")
            .all(client=client)
        )
        assert [[tag.number for tag in row.tags] for row in tagged] == [[3], [2]]
        for relation in ("children", "tags"):
            with pytest.raises(FieldLookupError, match="requires selecting 'code'"):
                await (
                    _CompositeParent.objects.prefetch(relation)
                    .select("id", "segment")
                    .all(client=client)
                )


@pytest.mark.asyncio
@pytest.mark.requires_pg19
async def test_composite_get_or_create_atomic(empty_db):
    db, _ = empty_db
    register_table(_CompositeParent, overwrite=True)
    register_table(_NaturalTag, overwrite=True)
    await create_tables(db)
    for expected in (True, False):
        tag, was_created = await _NaturalTag.objects.get_or_create_atomic(
            conflict=["group", "number"], group=4, number=2, code="tag", using=db.name
        )
        assert was_created is expected and tag.code == "tag"
        assert _NaturalTag._db_meta.pk_field is None
    initial, created = await _CompositeParent.objects.get_or_create_atomic(
        conflict=["segment", "id"], id=1, segment=2, code="a", using=db.name
    )
    assert created and initial.code == "a"
    for target, segment, code in [(["id", "segment"], 2, "b"), (["code"], 3, "a")]:
        old, created = await _CompositeParent.objects.get_or_create_atomic(
            conflict=target, id=1, segment=segment, code=code, using=db.name
        )
        assert not created and old.segment == 2 and old.code == "a"


def test_key_catalog_lookup_uses_relation_oid_and_handles_name_collisions(
    postgres_database_url,
):
    import json
    import psycopg2
    from oxyde.core import migration_to_sql

    with psycopg2.connect(postgres_database_url) as conn, conn.cursor() as cur:
        cur.execute("CREATE TABLE events(id int PRIMARY KEY)")
        cur.execute("ALTER TABLE events RENAME TO archive")
        cur.execute("CREATE TABLE events(id int PRIMARY KEY, part int)")
        # The scratch schema also contains an unrelated key with the same table name.
        # The temporary relation takes precedence in the search path.
        cur.execute("CREATE TEMP TABLE events(id int, part int, PRIMARY KEY(part))")
        statement = migration_to_sql(
            json.dumps(
                [
                    {
                        "type": "alter_primary_key",
                        "table": "events",
                        "new": ["id", "part"],
                    }
                ]
            ),
            "postgres",
        )[0]
        cur.execute(statement)
        cur.execute(
            "SELECT array_length(conkey, 1) FROM pg_constraint WHERE conrelid='pg_temp.events'::regclass AND contype='p'"
        )
        assert cur.fetchone() == (2,)
        cur.execute("DROP TABLE pg_temp.events")
        cur.execute("INSERT INTO events VALUES (1, NULL)")
        cur.execute("SAVEPOINT nullable")
        with pytest.raises(psycopg2.IntegrityError) as null_error:
            cur.execute(statement)
        assert null_error.value.pgcode == "23502"
        cur.execute("ROLLBACK TO SAVEPOINT nullable")
        cur.execute("UPDATE events SET part=1")
        cur.execute(statement)
        cur.execute(
            "SELECT conname FROM pg_constraint WHERE conrelid='events'::regclass AND contype='p'"
        )
        assert cur.fetchone()[0] != "events_pkey"
        cur.execute(
            "SELECT conname FROM pg_constraint WHERE conrelid='archive'::regclass AND contype='p'"
        )
        assert cur.fetchone() == ("events_pkey",)


@pytest.mark.asyncio
async def test_retyping_outgoing_and_incoming_key_columns(empty_db, tmp_path):
    db, dialect = empty_db

    class Before(Model):
        entity: int
        outgoing: str
        incoming: dict[str, int] = Field(db_type="JSON")

        class Meta:
            is_table = True
            table_name = "retyped_key"
            primary_key = ("entity", "outgoing")

    class After(Model):
        entity: int
        outgoing: dict[str, int] = Field(db_type="JSON")
        incoming: str

        class Meta:
            is_table = True
            table_name = "retyped_key"
            primary_key = ("entity", "incoming")

    _write_migration(tmp_path, [], [Before], dialect, "initial")
    await apply_migrations(str(tmp_path), db_alias=db.name)
    await Before.objects.create(entity=1, outgoing='{"a":1}', incoming={"b": 2}, client=db)
    _write_migration(tmp_path, [Before], [After], dialect, "replace_key")
    await apply_migrations(str(tmp_path), db_alias=db.name)
    changed = await After.objects.get(client=db, entity=1)
    assert changed.outgoing == {"a": 1}
    assert '"b"' in changed.incoming
    await rollback_migrations(1, str(tmp_path), db_alias=db.name)
    restored = await Before.objects.get(client=db, entity=1)
    assert restored.incoming == {"b": 2}
    assert '"a"' in restored.outgoing


@pytest.mark.asyncio
@pytest.mark.parametrize("historical", [True, False])
async def test_scalar_unique_history_preserves_named_addition(
    empty_db, tmp_path, historical
):
    db, dialect = empty_db

    class Before(Model):
        id: int = Field(db_pk=True)

        class Meta:
            is_table = True
            table_name = "scalar_history"

    class After(Model):
        id: int = Field(db_pk=True, db_unique=True)

        class Meta:
            is_table = True
            table_name = "scalar_history"

    initial = _write_migration(tmp_path, [], [Before], dialect, "initial")
    if historical:
        (tmp_path / "0002_legacy.py").write_text(
            f"depends_on = {initial.stem!r}\n\n"
            "def upgrade(ctx):\n"
            "    ctx.alter_column('scalar_history', 'id', unique=True)\n"
            "    ctx.execute('ALTER TABLE scalar_history RENAME CONSTRAINT scalar_history_id_key TO legacy_unique')\n"
        )
    else:
        _write_migration(tmp_path, [Before], [After], dialect, "enable_unique")
    await apply_migrations(str(tmp_path), db_alias=db.name)
    constraints = await execute_raw(
        "SELECT conname::text AS constraint_name FROM pg_constraint "
        "WHERE conrelid = 'scalar_history'::regclass AND contype = 'u'",
        client=db,
    )
    assert constraints == ([{"constraint_name": "legacy_unique"}] if historical else [])


@pytest.mark.asyncio
async def test_identityless_insert_returns_generated_key(empty_db):
    db, _ = empty_db

    class Reading(Model):
        sensor: str
        sample: int | None = Field(
            default=None, db_column="sample_no", db_default="42", db_nullable=False
        )

        class Meta:
            is_table = True
            table_name = "generated_composite"
            primary_key = ("sensor", "sample")

    register_table(Reading, overwrite=True)
    await create_tables(db)
    reading = await Reading.objects.create(sensor="outdoor", client=db)
    assert Reading._db_meta.pk_field is None
    assert reading.sample == 42
    stored = await Reading.objects.get(
        client=db, sensor=reading.sensor, sample=reading.sample
    )
    assert stored.sample == 42
