"""End-to-end migration pipeline tests (without a real database).

Flow per test:
    Model(before) → extract_current_schema → old_snapshot
    Model(after)  → extract_current_schema → new_snapshot
    migration_compute_diff → operations
    generate_migration_file → on-disk .py
    load_migration_module + ctx.upgrade(collect) → ops replayed
    migration_to_sql → SQL for each dialect

Catches composition bugs that unit layers miss — e.g. the drop_fk bug
where Python/Rust payload shapes diverged silently.
"""

from __future__ import annotations

import json
from copy import deepcopy
from decimal import Decimal
from enum import Enum
from typing import TYPE_CHECKING
from uuid import UUID, uuid4
from pathlib import Path

import pytest

from oxyde import Field, Hypertable, Index, Lower, Model
from oxyde.core import migration_compute_diff, migration_to_sql
from oxyde.exceptions import ManagerError
from oxyde.migrations import get_migration_files
from oxyde.migrations.context import MigrationContext
from oxyde.migrations.extract import extract_current_schema
from oxyde.migrations.generator import (
    _get_next_migration_number,
    _get_previous_migration,
    generate_migration_file,
)
from oxyde.migrations.replay import MigrationReplayError, SchemaState, replay_migrations
from oxyde.migrations.utils import list_migration_files, load_migration_module
from oxyde.models.registry import clear_registry

from .replay_parity import assert_migration_parity

ALL_DIALECTS = ["postgres"]
POSTGRES_DIALECTS = ["postgres"]
PARTIAL_INDEX_DIALECTS = ["postgres"]


class PublishState(Enum):
    DRAFT = "draft"
    PUBLISHED = "published"


class ExtendedPublishState(Enum):
    DRAFT = "draft"
    PUBLISHED = "published"
    ARCHIVED = "archived"


# Both versions resolve to the same PostgreSQL enum type.
ExtendedPublishState.__name__ = PublishState.__name__


def _snapshot_from_models(models: list[type[Model]], dialect: str) -> dict:
    """Register given models fresh and return their schema snapshot."""
    clear_registry()
    for model in models:
        from oxyde.models.registry import register_table

        register_table(model, overwrite=True)
    return extract_current_schema(dialect=dialect)


def _run_pipeline(
    old_models: list[type[Model]],
    new_models: list[type[Model]],
    dialect: str,
    tmp_path: Path,
    name: str,
) -> tuple[list[dict], list[str], list[str]]:
    """Run full pipeline and return (ops, upgrade_sql, downgrade_sql)."""
    old = _snapshot_from_models(old_models, dialect)
    new = _snapshot_from_models(new_models, dialect)

    ops_json = migration_compute_diff(json.dumps(old), json.dumps(new))
    ops = json.loads(ops_json)
    assert ops, "diff produced no operations — test setup is wrong"

    filepath = generate_migration_file(ops, migrations_dir=tmp_path, name=name)
    module = load_migration_module(filepath)
    assert module is not None
    replayed = assert_migration_parity(module, old)
    from types import SimpleNamespace
    assert_migration_parity(SimpleNamespace(upgrade=module.downgrade), replayed)

    up_ctx = MigrationContext(mode="collect", dialect=dialect)
    module.upgrade(up_ctx)
    up_sql = migration_to_sql(
        json.dumps(up_ctx.get_collected_operations()), dialect
    )

    down_ctx = MigrationContext(mode="collect", dialect=dialect)
    module.downgrade(down_ctx)
    down_ops = down_ctx.get_collected_operations()
    # downgrade may contain a TODO comment instead of ops — only render if non-empty
    down_sql = (
        migration_to_sql(json.dumps(down_ops), dialect) if down_ops else []
    )

    return ops, up_sql, down_sql


def _enum_snapshot(values: list[str]) -> dict:
    return {
        "version": 1,
        "tables": {
            "articles": {
                "name": "articles",
                "fields": [
                    {
                        "name": "id",
                        "column_type": {"kind": "big_integer"},
                        "db_type": None,
                        "nullable": False,
                        "primary_key": True,
                        "unique": False,
                        "default": None,
                        "auto_increment": False,
                    },
                    {
                        "name": "state",
                        "column_type": {
                            "kind": "enum",
                            "name": "publish_state_enum",
                            "values": values,
                        },
                        "db_type": None,
                        "nullable": False,
                        "primary_key": False,
                        "unique": False,
                        "default": None,
                        "auto_increment": False,
                    },
                ],
                "indexes": [],
                "foreign_keys": [],
                "checks": [],
                "comment": None,
            }
        },
    }


class TestCreateTablePipeline:
    @pytest.mark.parametrize("dialect", ALL_DIALECTS)
    def test_create_table_from_scratch(self, tmp_path, dialect):
        class User(Model):
            id: int | None = Field(default=None, db_pk=True)
            email: str
            active: bool = True

            class Meta:
                is_table = True
                table_name = "users"

        ops, up_sql, down_sql = _run_pipeline(
            [], [User], dialect, tmp_path, "create_users"
        )

        assert any(op["type"] == "create_table" for op in ops)
        assert any("CREATE TABLE" in s.upper() and "users" in s for s in up_sql)
        assert any("DROP TABLE" in s.upper() and "users" in s for s in down_sql)


class TestEnumPipeline:
    @pytest.mark.parametrize("dialect", ALL_DIALECTS)
    def test_create_table_with_enum(self, tmp_path, dialect):
        class Article(Model):
            id: int | None = Field(default=None, db_pk=True)
            state: PublishState = Field(default=PublishState.DRAFT)

            class Meta:
                is_table = True
                table_name = "articles"

        ops, up_sql, down_sql = _run_pipeline(
            [], [Article], dialect, tmp_path, "create_articles"
        )

        assert [op["type"] for op in ops[:2]] == ["create_enum_type", "create_table"]
        assert up_sql[0] == (
            'CREATE TYPE "publish_state_enum" AS ENUM ('
            "'draft', 'published')"
        )
        assert any('"state" "publish_state_enum" NOT NULL' in s for s in up_sql)
        assert down_sql[-1] == 'DROP TYPE "publish_state_enum"'

    def test_add_enum_value_diff_emits_enum_op_only(self):
        old = _enum_snapshot(["draft", "published"])
        new = _enum_snapshot(["draft", "published", "archived"])

        ops_json = migration_compute_diff(json.dumps(old), json.dumps(new))
        ops = json.loads(ops_json)

        assert len(ops) == 1
        op = ops[0]
        assert op["type"] == "add_enum_value"
        assert op["name"] == "publish_state_enum"
        assert op["value"] == "archived"
        assert op["fields"][0]["table"] == "articles"
        assert op["fields"][0]["field"]["name"] == "state"
        assert migration_to_sql(ops_json, "postgres") == [
            'ALTER TYPE "publish_state_enum" ADD VALUE IF NOT EXISTS \'archived\''
        ]


    def test_enum_value_removal_requires_manual_migration(self):
        old = _enum_snapshot(["draft", "published"])
        new = _enum_snapshot(["draft"])

        ops_json = migration_compute_diff(json.dumps(old), json.dumps(new))
        ops = json.loads(ops_json)

        assert ops == [
            {
                "type": "alter_enum_type",
                "name": "publish_state_enum",
                "old_values": ["draft", "published"],
                "new_values": ["draft"],
            }
        ]

    def test_manual_enum_migration_file_contains_replay_marker(self, tmp_path):
        old = _enum_snapshot(["draft", "published"])
        new = _enum_snapshot(["draft"])
        ops = json.loads(migration_compute_diff(json.dumps(old), json.dumps(new)))

        empty = {"version": 1, "tables": {}}
        create_ops = json.loads(migration_compute_diff(json.dumps(empty), json.dumps(old)))
        generate_migration_file(
            create_ops,
            migrations_dir=tmp_path,
            name="create_articles",
        )
        filepath = generate_migration_file(
            ops,
            migrations_dir=tmp_path,
            name="alter_publish_state",
        )
        assert_migration_parity(load_migration_module(filepath), old)
        content = filepath.read_text()

        assert "Manual enum migration required for publish_state_enum" in content
        assert "ctx.alter_enum_type(" in content
        assert "ctx.require_manual(" in content
        assert "raise RuntimeError" not in content
        assert "old_values=[" in content
        assert "new_values=[" in content

        replayed = replay_migrations(str(tmp_path))
        state_field = replayed["tables"]["articles"]["fields"][1]
        assert state_field["column_type"]["values"] == ["draft"]


class TestAddColumnPipeline:
    @pytest.mark.parametrize("dialect", ALL_DIALECTS)
    def test_add_column(self, tmp_path, dialect):
        class UserV1(Model):
            id: int | None = Field(default=None, db_pk=True)
            email: str

            class Meta:
                is_table = True
                table_name = "users"

        class UserV2(Model):
            id: int | None = Field(default=None, db_pk=True)
            email: str
            nickname: str | None = Field(default=None, db_nullable=True)

            class Meta:
                is_table = True
                table_name = "users"

        ops, up_sql, down_sql = _run_pipeline(
            [UserV1], [UserV2], dialect, tmp_path, "add_nickname"
        )

        assert any(op["type"] == "add_column" for op in ops)
        assert any("ADD" in s.upper() and "nickname" in s for s in up_sql)
        assert any("nickname" in s for s in down_sql)


class TestDropColumnPipeline:
    @pytest.mark.parametrize("dialect", ALL_DIALECTS)
    def test_drop_column(self, tmp_path, dialect):
        class UserV1(Model):
            id: int | None = Field(default=None, db_pk=True)
            email: str
            deprecated: str | None = Field(default=None, db_nullable=True)

            class Meta:
                is_table = True
                table_name = "users"

        class UserV2(Model):
            id: int | None = Field(default=None, db_pk=True)
            email: str

            class Meta:
                is_table = True
                table_name = "users"

        ops, up_sql, down_sql = _run_pipeline(
            [UserV1], [UserV2], dialect, tmp_path, "drop_deprecated"
        )

        assert any(op["type"] == "drop_column" for op in ops)
        assert any("DROP" in s.upper() and "deprecated" in s for s in up_sql)
        # Reverse must re-add the column (field_def persisted in downgrade)
        assert any("ADD" in s.upper() and "deprecated" in s for s in down_sql)


class TestDropForeignKeyPipeline:
    """Exact scenario from the bug report.

    Model Book(author: Author) → Book(author_id: int) keeps the column
    but removes the FK relationship; makemigrations + sqlmigrate must succeed.
    """

    @pytest.mark.parametrize("dialect", POSTGRES_DIALECTS)
    def test_drop_fk_keeping_column(self, tmp_path, dialect):
        class AuthorV1(Model):
            id: int | None = Field(default=None, db_pk=True)
            name: str

            class Meta:
                is_table = True
                table_name = "authors"

        class BookV1(Model):
            id: int | None = Field(default=None, db_pk=True)
            title: str
            author: AuthorV1 | None = Field(default=None, db_on_delete="CASCADE")

            class Meta:
                is_table = True
                table_name = "books"

        class AuthorV2(Model):
            id: int | None = Field(default=None, db_pk=True)
            name: str

            class Meta:
                is_table = True
                table_name = "authors"

        class BookV2(Model):
            id: int | None = Field(default=None, db_pk=True)
            title: str
            author_id: int | None = Field(default=None, db_nullable=True)

            class Meta:
                is_table = True
                table_name = "books"

        ops, up_sql, down_sql = _run_pipeline(
            [AuthorV1, BookV1],
            [AuthorV2, BookV2],
            dialect,
            tmp_path,
            "drop_author_fk",
        )

        assert any(op["type"] == "drop_foreign_key" for op in ops)
        assert any(
            "DROP" in s.upper() and "fk_books_author_id" in s for s in up_sql
        )
        # Reverse must re-add the FK, not just mention its name
        assert any(
            "ADD" in s.upper() and "fk_books_author_id" in s for s in down_sql
        )


class TestAlterColumnDowngradePipeline:
    """A plain alter_column rolls back: its downgrade undoes the change."""

    @staticmethod
    def _coded(unique: bool = False, nullable: bool = False) -> type[Model]:
        class Coded(Model):
            id: int | None = Field(default=None, db_pk=True)
            code: str | None = Field(default=None, max_length=20, db_unique=unique)

            class Meta:
                is_table = True
                table_name = "coded"

        if not nullable:
            Coded._db_meta.field_metadata["code"].nullable = False
        return Coded

    @pytest.mark.parametrize(
        "before,after,up_fragment,down_fragment",
        [
            (
                {"unique": False},
                {"unique": True},
                'ADD UNIQUE ("code")',
                "DROP CONSTRAINT %I RESTRICT",
            ),
            (
                {"unique": True},
                {"unique": False},
                "DROP CONSTRAINT %I RESTRICT",
                'ADD UNIQUE ("code")',
            ),
            (
                {"nullable": False},
                {"nullable": True},
                'ALTER COLUMN "code" DROP NOT NULL',
                'ALTER COLUMN "code" SET NOT NULL',
            ),
            (
                {"nullable": True},
                {"nullable": False},
                'ALTER COLUMN "code" SET NOT NULL',
                'ALTER COLUMN "code" DROP NOT NULL',
            ),
        ],
    )
    def test_change_and_its_rollback(
        self, tmp_path, before, after, up_fragment, down_fragment
    ):
        old = _snapshot_from_models([self._coded(**before)], "postgres")
        new = _snapshot_from_models([self._coded(**after)], "postgres")
        ops = json.loads(migration_compute_diff(json.dumps(old), json.dumps(new)))
        assert [op["type"] for op in ops] == ["alter_column"]
        path = generate_migration_file(ops, migrations_dir=tmp_path, name="alter_coded")
        module = load_migration_module(path)
        assert module is not None

        def statements(run, schema):
            # Execute mode resolves the alteration against the schema it
            # starts from, as `migrate` and `downgrade` do.
            state = SchemaState()
            for table in deepcopy(schema["tables"]).values():
                state.apply_operation({"type": "create_table", "table": table})
            ctx = MigrationContext(mode="execute", schema_state=state)
            run(ctx)
            return ctx._sql_statements

        up_sql = statements(module.upgrade, old)
        down_sql = statements(module.downgrade, new)
        assert len(up_sql) == 1 and up_fragment in up_sql[0], up_sql
        # Without a downgrade, rolling back would silently leave the change.
        assert len(down_sql) == 1 and down_fragment in down_sql[0], down_sql


class TestNullsDistinctPipeline:
    @pytest.mark.parametrize(
        "old_unique,old_nulls,new_unique,new_nulls",
        [
            (True, None, True, False),
            (True, False, True, True),
            (False, None, True, False),
            (True, False, False, None),
        ],
    )
    def test_unique_column_roundtrip(
        self, tmp_path, old_unique, old_nulls, new_unique, new_nulls
    ):
        class Before(Model):
            id: int | None = Field(default=None, db_pk=True)
            email: str | None = Field(
                default=None,
                db_column="contact_email",
                db_unique=old_unique,
                db_nulls_distinct=old_nulls,
            )

            class Meta:
                is_table = True
                table_name = "contacts"

        class After(Model):
            id: int | None = Field(default=None, db_pk=True)
            email: str | None = Field(
                default=None,
                db_column="contact_email",
                db_unique=new_unique,
                db_nulls_distinct=new_nulls,
            )

            class Meta:
                is_table = True
                table_name = "contacts"

        old = _snapshot_from_models([Before], "postgres")
        new = _snapshot_from_models([After], "postgres")
        initial = json.loads(
            migration_compute_diff(
                json.dumps({"version": 1, "tables": {}}), json.dumps(old)
            )
        )
        generate_migration_file(initial, migrations_dir=tmp_path, name="initial")
        ops = json.loads(migration_compute_diff(json.dumps(old), json.dumps(new)))
        assert [op["type"] for op in ops] == ["alter_column"]
        path = generate_migration_file(
            ops, migrations_dir=tmp_path, name="nulls_distinct"
        )
        module = load_migration_module(path)
        assert module is not None
        assert_migration_parity(module, old)
        from types import SimpleNamespace
        assert_migration_parity(SimpleNamespace(upgrade=module.downgrade), new)

        state = SchemaState()
        for table in deepcopy(old["tables"]).values():
            state.apply_operation({"type": "create_table", "table": table})
        up = MigrationContext(mode="execute", schema_state=state)
        module.upgrade(up)
        assert len(up._sql_statements) == (2 if old_unique and new_unique else 1)
        if new_unique:
            assert ("UNIQUE NULLS NOT DISTINCT" in up._sql_statements[-1]) is (
                new_nulls is False
            )

        replayed = replay_migrations(tmp_path)
        assert (
            json.loads(migration_compute_diff(json.dumps(replayed), json.dumps(new)))
            == []
        )
        for table in deepcopy(replayed["tables"]).values():
            state.apply_operation({"type": "create_table", "table": table})
        down = MigrationContext(mode="execute", schema_state=state)
        module.downgrade(down)
        assert len(down._sql_statements) == (2 if old_unique and new_unique else 1)
        if old_unique:
            assert ("UNIQUE NULLS NOT DISTINCT" in down._sql_statements[-1]) is (
                old_nulls is False
            )

        collect = MigrationContext(mode="collect")
        module.downgrade(collect)
        for op in collect.get_collected_operations():
            state.apply_operation(op)
        restored = state.to_snapshot()
        assert (
            json.loads(migration_compute_diff(json.dumps(restored), json.dumps(old)))
            == []
        )
        if old_nulls is not False:
            assert (
                "nulls_not_distinct" not in restored["tables"]["contacts"]["fields"][1]
            )

    @pytest.mark.parametrize("enabled", [True, False])
    def test_index_roundtrip(self, tmp_path, enabled):
        from oxyde import Index

        class Before(Model):
            id: int | None = Field(default=None, db_pk=True)
            email: str | None = None

            class Meta:
                is_table = True
                table_name = "users"
                indexes = [
                    Index(
                        ["email"],
                        unique=True,
                        nulls_distinct=None if enabled else False,
                    )
                ]

        class After(Model):
            id: int | None = Field(default=None, db_pk=True)
            email: str | None = None

            class Meta:
                is_table = True
                table_name = "users"
                indexes = [
                    Index(
                        ["email"],
                        unique=True,
                        nulls_distinct=False if enabled else True,
                    )
                ]

        ops, up_sql, down_sql = _run_pipeline(
            [Before], [After], "postgres", tmp_path, "index_nulls_distinct"
        )
        assert [op["type"] for op in ops] == ["drop_index", "create_index"]
        assert ("NULLS NOT DISTINCT" in up_sql[-1]) is enabled
        assert ("NULLS NOT DISTINCT" in down_sql[-1]) is not enabled

    def test_default_and_true_produce_no_changes(self):
        from oxyde import Index

        class Defaults(Model):
            id: int | None = Field(default=None, db_pk=True)
            email: str | None = Field(default=None, db_unique=True)

            class Meta:
                is_table = True
                table_name = "users"
                indexes = [Index(["email"], unique=True)]

        old = _snapshot_from_models([Defaults], "postgres")
        Defaults._db_meta.field_metadata["email"].nulls_distinct = True
        Defaults._db_meta.indexes[0].nulls_distinct = True
        new = _snapshot_from_models([Defaults], "postgres")
        assert old == new
        assert (
            json.loads(migration_compute_diff(json.dumps(old), json.dumps(new))) == []
        )


class TestIndexPipeline:
    @pytest.mark.parametrize("dialect", ALL_DIALECTS)
    def test_create_index(self, tmp_path, dialect):
        from oxyde import Index

        class UserV1(Model):
            id: int | None = Field(default=None, db_pk=True)
            email: str

            class Meta:
                is_table = True
                table_name = "users"

        class UserV2(Model):
            id: int | None = Field(default=None, db_pk=True)
            email: str

            class Meta:
                is_table = True
                table_name = "users"
                indexes = [Index(fields=["email"], name="idx_users_email")]

        ops, up_sql, down_sql = _run_pipeline(
            [UserV1], [UserV2], dialect, tmp_path, "add_email_index"
        )

        assert any(op["type"] == "create_index" for op in ops)
        assert any(
            "CREATE" in s.upper() and "idx_users_email" in s for s in up_sql
        )
        assert any("idx_users_email" in s for s in down_sql)

    @pytest.mark.parametrize("dialect", PARTIAL_INDEX_DIALECTS)
    def test_create_partial_index_preserves_where(self, tmp_path, dialect):
        from oxyde import Index

        class UserV1(Model):
            id: int | None = Field(default=None, db_pk=True)
            email: str
            deleted_at: str | None = Field(default=None)

            class Meta:
                is_table = True
                table_name = "users"

        class UserV2(Model):
            id: int | None = Field(default=None, db_pk=True)
            email: str
            deleted_at: str | None = Field(default=None)

            class Meta:
                is_table = True
                table_name = "users"
                indexes = [
                    Index(
                        fields=["email"],
                        name="idx_users_active_email",
                        unique=True,
                        where="  deleted_at IS NULL  ",
                    )
                ]

        ops, up_sql, down_sql = _run_pipeline(
            [UserV1], [UserV2], dialect, tmp_path, "add_active_email_index"
        )

        create_ops = [op for op in ops if op["type"] == "create_index"]
        assert create_ops[0]["index"]["where"] == "deleted_at IS NULL"
        assert any("WHERE deleted_at IS NULL" in s for s in up_sql)
        assert any("idx_users_active_email" in s for s in down_sql)

    @pytest.mark.parametrize("dialect", ALL_DIALECTS)
    def test_drop_index(self, tmp_path, dialect):
        from oxyde import Index

        class UserV1(Model):
            id: int | None = Field(default=None, db_pk=True)
            email: str

            class Meta:
                is_table = True
                table_name = "users"
                indexes = [Index(fields=["email"], name="idx_users_email")]

        class UserV2(Model):
            id: int | None = Field(default=None, db_pk=True)
            email: str

            class Meta:
                is_table = True
                table_name = "users"

        ops, up_sql, down_sql = _run_pipeline(
            [UserV1], [UserV2], dialect, tmp_path, "drop_email_index"
        )

        assert any(op["type"] == "drop_index" for op in ops)
        assert any("DROP" in s.upper() and "idx_users_email" in s for s in up_sql)
        # Reverse re-creates index
        assert any(
            "CREATE" in s.upper() and "idx_users_email" in s for s in down_sql
        )


class TestExpressionIndexPipeline:
    """Expression / operator-class indexes through the full pipeline."""

    @staticmethod
    def _models():
        from oxyde import Coalesce, Index, Lower

        class AccountV1(Model):
            id: int | None = Field(default=None, db_pk=True)
            email: str = Field(db_column="email_address")
            name: str
            price: Decimal = Decimal("0")

            class Meta:
                is_table = True
                table_name = "accounts"

        class AccountV2(Model):
            id: int | None = Field(default=None, db_pk=True)
            email: str = Field(db_column="email_address")
            name: str
            price: Decimal = Decimal("0")

            class Meta:
                is_table = True
                table_name = "accounts"
                indexes = [
                    Index((Lower("email"),), unique=True, name="ux_accounts_email_lower"),
                    Index(
                        ("name",),
                        opclasses=("text_pattern_ops",),
                        name="ix_accounts_name_pattern",
                    ),
                    Index(
                        (Coalesce("price", Decimal("1.50")),),
                        name="ix_accounts_price_default",
                    ),
                ]

        return AccountV1, AccountV2

    def test_create_renders_expressions_and_survives_replay(self, tmp_path):
        v1, v2 = self._models()
        ops, up_sql, down_sql = _run_pipeline(
            [v1], [v2], "postgres", tmp_path, "add_expression_indexes"
        )

        assert [op["type"] for op in ops] == ["create_index"] * 3
        sql = "\n".join(up_sql)
        # field name -> db_column mapping happens at extraction time
        assert 'CREATE UNIQUE INDEX "ux_accounts_email_lower" ON "accounts" ((LOWER("email_address")))' in sql
        assert '("name" text_pattern_ops)' in sql
        assert 'COALESCE("price", 1.50)' in sql
        assert "$" not in sql
        # The migration file contains plain literals, so it loads and the
        # downgrade drops every index it created.
        assert sum("DROP INDEX" in s.upper() for s in down_sql) == 3

        # Replaying the written migration on top of the old schema reproduces
        # the model snapshot: a fresh diff is empty.
        module = load_migration_module(next(tmp_path.glob("[0-9]*.py")))
        replayed = assert_migration_parity(module, _snapshot_from_models([v1], "postgres"))
        current = _snapshot_from_models([v2], "postgres")
        assert json.loads(
            migration_compute_diff(json.dumps(replayed), json.dumps(current))
        ) == []

    def test_changing_the_expression_recreates_the_index(self, tmp_path):
        from oxyde import Index, Lower, Upper

        def make(func):
            class Account(Model):
                id: int | None = Field(default=None, db_pk=True)
                email: str

                class Meta:
                    is_table = True
                    table_name = "accounts"
                    indexes = [Index((func("email"),), name="ix_accounts_email_case")]

            return Account

        ops, up_sql, down_sql = _run_pipeline(
            [make(Lower)], [make(Upper)], "postgres", tmp_path, "swap_case"
        )
        assert [op["type"] for op in ops] == ["drop_index", "create_index"]
        assert "UPPER" in up_sql[-1]
        # The downgrade recreates the old definition from the stored index_def.
        assert "LOWER" in down_sql[-1]

    def test_dropping_an_expression_index_is_reversible(self, tmp_path):
        v1, v2 = self._models()
        ops, up_sql, down_sql = _run_pipeline(
            [v2], [v1], "postgres", tmp_path, "drop_expression_indexes"
        )
        assert [op["type"] for op in ops] == ["drop_index"] * 3
        recreated = "\n".join(down_sql)
        assert 'LOWER("email_address")' in recreated
        assert "text_pattern_ops" in recreated

    def test_invalid_hand_written_key_fails_loudly(self):
        state = SchemaState()
        state.apply_operation(
            {
                "type": "create_table",
                "table": {
                    "name": "t",
                    "fields": [],
                    "indexes": [],
                    "foreign_keys": [],
                    "checks": [],
                },
            }
        )
        with pytest.raises(Exception, match="operator class"):
            state.apply_operation(
                {
                    "type": "create_index",
                    "table": "t",
                    "index": {
                        "name": "ix",
                        "fields": [{"column": "a", "opclass": "x; DROP TABLE t"}],
                        "unique": False,
                        "method": None,
                    },
                }
            )

    def test_generator_tolerates_drop_index_without_definition(self, tmp_path):
        ops = [{"type": "drop_index", "table": "accounts", "name": "ix_old"}]
        path = generate_migration_file(ops, migrations_dir=tmp_path, name="drop_old")
        text = Path(path).read_text()
        assert "TODO: Reverse drop_index for accounts.ix_old" in text


class TestCyclicForeignKeys:
    """Cycles only matter when the affected tables are actually being created
    or dropped. For unchanged tables the topo-sort is irrelevant. The diff
    planner must therefore restrict its topo-sort to the create/drop subset,
    not the entire snapshot.
    """

    @pytest.mark.parametrize("dialect", ALL_DIALECTS)
    def test_noop_diff_on_cyclic_schema(self, dialect):
        class Company(Model):
            id: int | None = Field(default=None, db_pk=True)
            user: User | None = Field(default=None, db_on_delete="NO ACTION")

            class Meta:
                is_table = True
                table_name = "companies"

        class User(Model):
            id: int | None = Field(default=None, db_pk=True)
            company: Company | None = Field(default=None, db_on_delete="NO ACTION")

            class Meta:
                is_table = True
                table_name = "users"

        snap = _snapshot_from_models([Company, User], dialect)
        ops_json = migration_compute_diff(json.dumps(snap), json.dumps(snap))
        ops = json.loads(ops_json)
        assert ops == [], (
            f"no-op diff on cyclic schema must produce no operations, got {ops}"
        )

    @pytest.mark.parametrize("dialect", ALL_DIALECTS)
    def test_add_column_in_cyclic_schema(self, tmp_path, dialect):
        class CompanyV1(Model):
            id: int | None = Field(default=None, db_pk=True)
            user: UserV1 | None = Field(default=None, db_on_delete="NO ACTION")

            class Meta:
                is_table = True
                table_name = "companies"

        class UserV1(Model):
            id: int | None = Field(default=None, db_pk=True)
            company: CompanyV1 | None = Field(default=None, db_on_delete="NO ACTION")

            class Meta:
                is_table = True
                table_name = "users"

        class CompanyV2(Model):
            id: int | None = Field(default=None, db_pk=True)
            user: UserV2 | None = Field(default=None, db_on_delete="NO ACTION")
            name: str | None = Field(default=None, db_nullable=True)

            class Meta:
                is_table = True
                table_name = "companies"

        class UserV2(Model):
            id: int | None = Field(default=None, db_pk=True)
            company: CompanyV2 | None = Field(default=None, db_on_delete="NO ACTION")

            class Meta:
                is_table = True
                table_name = "users"

        ops, up_sql, _ = _run_pipeline(
            [CompanyV1, UserV1],
            [CompanyV2, UserV2],
            dialect,
            tmp_path,
            "add_company_name",
        )

        add_columns = [op for op in ops if op["type"] == "add_column"]
        assert len(add_columns) == 1, (
            f"expected exactly one AddColumn, got {ops}"
        )
        assert add_columns[0]["table"] == "companies"
        assert add_columns[0]["field"]["name"] == "name"
        assert any(
            "ADD" in s.upper() and "name" in s.lower() for s in up_sql
        )

    @pytest.mark.parametrize("dialect", ALL_DIALECTS)
    def test_create_table_referencing_cyclic_subset(self, tmp_path, dialect):
        class CompanyV1(Model):
            id: int | None = Field(default=None, db_pk=True)
            user: UserV1 | None = Field(default=None, db_on_delete="NO ACTION")

            class Meta:
                is_table = True
                table_name = "companies"

        class UserV1(Model):
            id: int | None = Field(default=None, db_pk=True)
            company: CompanyV1 | None = Field(default=None, db_on_delete="NO ACTION")

            class Meta:
                is_table = True
                table_name = "users"

        class CompanyV2(Model):
            id: int | None = Field(default=None, db_pk=True)
            user: UserV2 | None = Field(default=None, db_on_delete="NO ACTION")

            class Meta:
                is_table = True
                table_name = "companies"

        class UserV2(Model):
            id: int | None = Field(default=None, db_pk=True)
            company: CompanyV2 | None = Field(default=None, db_on_delete="NO ACTION")

            class Meta:
                is_table = True
                table_name = "users"

        class OrderV2(Model):
            id: int | None = Field(default=None, db_pk=True)
            user: UserV2 | None = Field(default=None, db_on_delete="NO ACTION")

            class Meta:
                is_table = True
                table_name = "orders"

        ops, up_sql, _ = _run_pipeline(
            [CompanyV1, UserV1],
            [CompanyV2, UserV2, OrderV2],
            dialect,
            tmp_path,
            "add_orders_table",
        )

        create_tables = [
            op["table"]["name"] for op in ops if op["type"] == "create_table"
        ]
        assert create_tables == ["orders"], (
            f"expected exactly one CreateTable(orders), got {ops}"
        )
        assert any("CREATE TABLE" in s.upper() and "orders" in s for s in up_sql)


class TestExtensionPipeline:
    def test_add_extension_index_generate_replay_and_diff(self, tmp_path):
        from oxyde import Index

        class Document(Model):
            id: int | None = Field(default=None, db_pk=True)
            title: str

            class Meta:
                is_table = True
                table_name = "extension_pipeline_docs"
                extensions = ("pg_trgm",)
                indexes = [
                    Index(
                        ("title",),
                        method="gin",
                        opclasses=("gin_trgm_ops",),
                        name="ix_extension_pipeline_title",
                    )
                ]

        ops, up_sql, down_sql = _run_pipeline(
            [], [Document], "postgres", tmp_path, "extensions"
        )
        assert ops[0] == {"type": "ensure_extension", "name": "pg_trgm"}
        assert up_sql[0] == 'CREATE EXTENSION IF NOT EXISTS "pg_trgm"'
        assert all("EXTENSION" not in sql for sql in down_sql)
        target = _snapshot_from_models([Document], "postgres")
        replayed = replay_migrations(str(tmp_path))
        assert replayed["extensions"] == ["pg_trgm"]
        assert json.loads(
            migration_compute_diff(json.dumps(replayed), json.dumps(target))
        ) == []

    def test_remove_declaration_is_state_only(self, tmp_path):
        class Before(Model):
            id: int | None = Field(default=None, db_pk=True)

            class Meta:
                is_table = True
                table_name = "extension_requirement"
                extensions = ("pg_trgm",)

        class After(Model):
            id: int | None = Field(default=None, db_pk=True)

            class Meta:
                is_table = True
                table_name = "extension_requirement"

        ops, up_sql, down_sql = _run_pipeline(
            [Before], [After], "postgres", tmp_path, "remove_requirement"
        )
        assert ops == [{"type": "remove_extension_requirement", "name": "pg_trgm"}]
        assert up_sql == []
        assert down_sql == ['CREATE EXTENSION IF NOT EXISTS "pg_trgm"']


def test_composite_key_model_migration_and_squash(tmp_path):
    from oxyde.migrations.squash import squash_migrations
    from types import SimpleNamespace

    class Before(Model):
        id: int | None = Field(default=None, db_pk=True)
        part: int | None = Field(default=None, db_column="partition")

        class Meta:
            is_table = True
            table_name = "observations"

    class After(Model):
        id: int | None = Field(default=None, db_pk=True)
        part: int | None = Field(default=None, db_column="partition")

        class Meta:
            is_table = True
            table_name = "observations"
            primary_key = ("part", "id")

    old = _snapshot_from_models([Before], "postgres")
    target = _snapshot_from_models([After], "postgres")
    assert target["tables"]["observations"]["primary_key"] == ["partition", "id"]
    assert After._db_meta.pk_field == "id"

    def diff(a, b):
        return json.loads(migration_compute_diff(json.dumps(a), json.dumps(b)))

    empty = {"version": 1, "tables": {}}
    generate_migration_file(diff(empty, old), tmp_path, "initial")
    change = generate_migration_file(diff(old, target), tmp_path, "change")
    mod = load_migration_module(change)
    assert mod is not None
    assert diff(assert_migration_parity(mod, old), target) == []
    assert (
        diff(
            assert_migration_parity(SimpleNamespace(upgrade=mod.downgrade), target), old
        )
        == []
    )
    assert diff(replay_migrations(str(tmp_path)), target) == []
    squash_migrations(tmp_path)
    assert diff(replay_migrations(str(tmp_path)), target) == []
    dropped = generate_migration_file(diff(target, empty), tmp_path, "remove")
    mod = load_migration_module(dropped)
    assert mod is not None
    down = mod.downgrade
    assert diff(assert_migration_parity(SimpleNamespace(upgrade=down)), target) == []


@pytest.mark.parametrize("key", [(), ("absent", "id"), ("id", "id"), ("part",)])
def test_invalid_composite_declarations(key):
    with pytest.raises(ValueError, match="primary key|primary_key|identity"):

        class Invalid(Model):
            id: int = Field(db_pk=True)
            part: int

            class Meta:
                is_table = True
                primary_key = key


def test_conflict_target_uses_declared_unique_column_sets():
    from oxyde.queries.insert import InsertQuery

    class Entry(Model):
        id: int = Field(db_pk=True)
        part: int = Field(db_column="segment")
        code: str = Field(db_unique=True)
        label: str
        nickname: str

        class Meta:
            is_table = True
            primary_key = ("id", "part")
            indexes = [
                Index(("part", "label"), unique=True),
                Index(("label",), unique=True, where="label IS NOT NULL"),
                Index(("unmapped",), unique=True),
                Index((Lower("nickname"),), name="ix_expr", unique=True),
            ]

    q = InsertQuery(Entry)
    assert Entry._db_meta.unique_key_sets == {
        frozenset(["id", "segment"]),
        frozenset(["code"]),
        frozenset(["segment", "label"]),
    }
    for target in [["part", "id"], ["code"], ["label", "part"]]:
        conflict = q.on_conflict_do_select(target)._on_conflict
        assert conflict is not None and conflict["action"] == "select"
    for target in [
        ["id"],
        ["label"],
        ["nickname"],
        ["code", "code"],
        ["id", "part", "code"],
        ["absent"],
        ["unmapped"],
        [],
    ]:
        with pytest.raises(ValueError, match="invalid conflict target"):
            q.on_conflict_do_select(target)
    for action in [q.on_conflict_do_nothing, lambda: q.on_conflict_update(["code"])]:
        with pytest.raises(ValueError, match="objects.create"):
            action()


def test_sqlmigrate_resolves_manual_drop_and_matches_execution(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from typer.testing import CliRunner
    from oxyde.cli import migrations as cli

    fields = [
        dict(
            name=c,
            column_type={"kind": "big_integer"},
            primary_key=False,
            unique=False,
            nullable=True,
        )
        for c in ["a", "b"]
    ]
    (tmp_path / "0001_init.py").write_text(
        f"def upgrade(ctx):\n    ctx.create_table('events', {fields!r}, primary_key=['a','b'])\n"
    )
    (tmp_path / "0002_drop.py").write_text(
        "depends_on = '0001_init'\ndef upgrade(ctx):\n    ctx.drop_primary_key('events')\n"
    )
    ctx = MigrationContext(mode="execute")
    ctx.create_table("events", fields, primary_key=["a", "b"])
    ctx.drop_primary_key("events")
    monkeypatch.setattr(
        cli,
        "load_config_or_exit",
        lambda: SimpleNamespace(migrations_dir=tmp_path, dialect="postgres"),
    )
    result = CliRunner().invoke(
        cli.app, ["sqlmigrate", "0002_drop"], terminal_width=180
    )
    assert result.exit_code == 0, result.output
    assert ctx._sql_statements[-1] in result.output
    assert 'ALTER COLUMN "b" DROP NOT NULL' in ctx._sql_statements[-1]


@pytest.mark.asyncio
async def test_defaulted_composite_identity_requires_all_key_values_before_dispatch():
    from oxyde.tests.helpers import StubExecuteClient

    class Defaulted(Model):
        id: UUID = Field(default_factory=uuid4, db_pk=True)
        part: int | None = None

        class Meta:
            is_table = True
            primary_key = ("id", "part")

    client = StubExecuteClient([])
    with pytest.raises(ManagerError, match="all primary key values.*missing: part"):
        await Defaulted().save(client=client)
    assert client.calls == []


def test_identityless_composite_and_manual_keyless_override():
    from oxyde.queries.insert import InsertQuery

    class Natural(Model):
        tenant: int
        code: str

        class Meta:
            is_table = True
            primary_key = ("tenant", "code")

    assert Natural._db_meta.pk_field is None
    assert Natural._db_meta.primary_key == ("tenant", "code")
    assert (
        InsertQuery(Natural).values(tenant=1, code="a").to_ir().get("pk_column") is None
    )

    target = _enum_snapshot(["draft"])
    state = SchemaState()
    state.apply_operation(
        {"type": "create_table", "table": target["tables"]["articles"]}
    )
    state.apply_operation({"type": "drop_primary_key", "table": "articles"})
    assert state.tables["articles"]["primary_key"] == []
    ops = json.loads(
        migration_compute_diff(json.dumps(state.to_snapshot()), json.dumps(target))
    )
    assert [(op["type"], op["new"]) for op in ops] == [("alter_primary_key", ["id"])]


def test_serial_nonkey_still_allows_explicit_drop_not_null():
    field = dict(
        name="n",
        column_type={"kind": "big_integer"},
        db_type="serial",
        primary_key=False,
        nullable=False,
        unique=False,
    )
    ctx = MigrationContext(mode="execute")
    ctx.create_table("s", [field])
    ctx.alter_column("s", "n", nullable=True)
    assert ctx._sql_statements[-1] == 'ALTER TABLE "s" ALTER COLUMN "n" DROP NOT NULL'


@pytest.mark.parametrize("old_type,new_type", [(None, "INTEGER"), ("INTEGER", None)])
def test_makemigrations_serial_type_change(tmp_path, monkeypatch, old_type, new_type):
    from types import SimpleNamespace

    from typer.testing import CliRunner

    from oxyde.cli import migrations as cli

    class Before(Model):
        id: int = Field(db_pk=True, db_type=old_type)

        class Meta:
            is_table = True
            table_name = "readings"

    class After(Model):
        id: int = Field(db_pk=True, db_type=new_type)

        class Meta:
            is_table = True
            table_name = "readings"

    before = _snapshot_from_models([Before], "postgres")
    generate_migration_file(
        [{"type": "create_table", "table": before["tables"]["readings"]}],
        tmp_path,
        "initial",
    )
    _snapshot_from_models([After], "postgres")
    monkeypatch.setattr(cli, "import_models", lambda _: 1)
    monkeypatch.setattr(
        cli,
        "load_config_or_exit",
        lambda: SimpleNamespace(models=[], migrations_dir=tmp_path, dialect="postgres"),
    )
    result = CliRunner().invoke(cli.app, ["makemigrations", "--dry-run"])
    if new_type is None:
        assert result.exit_code == 1, result.output
        assert "explicit sequence migration" in result.output
    else:
        assert result.exit_code == 0, result.output
        assert "Found 1 operation(s)" in result.output
        assert "alter_column" in result.output


def test_alter_inferred_primary_key_checks_for_legacy_unique():
    class Before(Model):
        id: UUID = Field(db_pk=True, db_unique=True)

        class Meta:
            is_table = True
            table_name = "items"

    class After(Model):
        id: UUID = Field(db_pk=True)

        class Meta:
            is_table = True
            table_name = "items"

    old = _snapshot_from_models([Before], "postgres")
    new = _snapshot_from_models([After], "postgres")
    ops = json.loads(migration_compute_diff(json.dumps(old), json.dumps(new)))
    assert [op["type"] for op in ops] == ["alter_column"]
    assert ops[0]["key_columns"] == ["id"]
    cleanup = migration_to_sql(json.dumps(ops), "postgres")
    assert len(cleanup) == 1
    assert "IF legacy_policy IS NOT NULL THEN" in cleanup[0]
    assert 'DROP CONSTRAINT "items_id_key" RESTRICT' in cleanup[0]

    ctx = MigrationContext(mode="execute")
    ctx.create_table("items", old["tables"]["items"]["fields"])
    create = ctx._sql_statements[:]
    ctx.alter_column("items", "id", unique=False)
    assert ctx._sql_statements == create + cleanup
    field = ctx._get_schema_state().get_field("items", "id")
    assert field is not None and field["unique"] is False


@pytest.mark.parametrize(
    "key,message",
    [
        (("missing",), r"Invalid.Meta.primary_key: 'missing'"),
        ((), "must contain at least one field name"),
        (("id", "id"), "cannot contain duplicate field names"),
    ],
)
def test_invalid_key_fails_before_forward_ref_finalization(key, message):
    from oxyde.models.registry import registered_tables

    with pytest.raises(ValueError, match=message):

        class Invalid(Model):
            id: int = Field(db_pk=True)
            relation: Later

            class Meta:
                is_table = True
                primary_key = key

    class Later(Model):
        id: int = Field(db_pk=True)

        class Meta:
            is_table = True

    assert Later in registered_tables().values()
    assert Later._db_meta.pk_field == "id"


def test_deferred_key_error_keeps_parent_and_finalized_child(monkeypatch):
    from oxyde.models import base
    from oxyde.models.registry import register_table, registered_tables

    if TYPE_CHECKING:
        DeferredKeyTarget = Model

    class Bad(Model):
        target: DeferredKeyTarget

        class Meta:
            is_table = True
            primary_key = ("target_missing",)

    class Child(Model):
        target: DeferredKeyTarget

        class Meta:
            is_table = True
            primary_key = ("target_id",)

    assert not Bad.__fk_fields_resolved__
    assert not Child.__fk_fields_resolved__

    def register_parent(model, *, overwrite=False):
        register_table(model, overwrite=overwrite)
        # The class statement binds Parent only after the metaclass returns.
        monkeypatch.setitem(globals(), "DeferredKeyTarget", model)

    monkeypatch.setattr(base, "register_table", register_parent)
    with pytest.raises(
        ValueError, match=r"Bad.Meta.primary_key: 'target_missing'"
    ) as error:

        class Parent(Model):
            id: int = Field(db_pk=True)

            class Meta:
                is_table = True

    parent = globals()["DeferredKeyTarget"]
    tables = registered_tables()
    assert parent in tables.values() and parent._db_meta.pk_field == "id"
    assert Child in tables.values() and Child._db_meta.primary_key == ("target_id",)
    fk = Child._db_meta.field_metadata["target"].foreign_key
    assert fk is not None and tables[fk.target] is parent
    assert Bad not in tables.values()
    assert not getattr(error.value, "__notes__", ())


def test_deferred_key_errors_report_all_unregistered_models(monkeypatch):
    from oxyde.models import base
    from oxyde.models.registry import register_table, registered_tables

    if TYPE_CHECKING:
        DeferredErrorTarget = Model

    class BadFirst(Model):
        target: DeferredErrorTarget

        class Meta:
            is_table = True
            primary_key = ("target_first_missing",)

    class BadSecond(Model):
        target: DeferredErrorTarget

        class Meta:
            is_table = True
            primary_key = ("target_second_missing",)

    def register_parent(model, *, overwrite=False):
        register_table(model, overwrite=overwrite)
        monkeypatch.setitem(globals(), "DeferredErrorTarget", model)

    monkeypatch.setattr(base, "register_table", register_parent)
    with pytest.raises(ValueError, match=r"Meta.primary_key") as error:

        class Parent(Model):
            id: int = Field(db_pk=True)

            class Meta:
                is_table = True

    first, second = (
        (BadFirst, BadSecond)
        if "BadFirst" in str(error.value)
        else (BadSecond, BadFirst)
    )
    [note] = error.value.__notes__
    assert f"{second.__module__}.{second.__qualname__} was unregistered" in note
    assert f"{second.__qualname__}.Meta.primary_key" in note
    assert "is not a stored model field" in note
    assert first not in registered_tables().values()
    assert second not in registered_tables().values()


@pytest.mark.parametrize(
    "key,summary",
    [
        (("id", "part"), "alter_primary_key items ['id'] -> ['id', 'part']"),
        (None, "drop_primary_key items ['id']"),
    ],
)
def test_makemigrations_shows_primary_key_change(tmp_path, monkeypatch, key, summary):
    from types import SimpleNamespace

    from typer.testing import CliRunner

    from oxyde.cli import migrations as cli

    class Before(Model):
        id: UUID = Field(db_pk=True)
        part: int

        class Meta:
            is_table = True
            table_name = "items"

    before = _snapshot_from_models([Before], "postgres")
    generate_migration_file(
        [{"type": "create_table", "table": before["tables"]["items"]}],
        tmp_path,
        "initial",
    )
    after = deepcopy(before)
    after["tables"]["items"]["primary_key"] = list(key or ())
    monkeypatch.setattr("oxyde.migrations.extract_current_schema", lambda **_: after)
    monkeypatch.setattr(cli, "import_models", lambda _: 1)
    monkeypatch.setattr(
        cli,
        "load_config_or_exit",
        lambda: SimpleNamespace(models=[], migrations_dir=tmp_path, dialect="postgres"),
    )
    result = CliRunner().invoke(cli.app, ["makemigrations", "--dry-run"])
    assert result.exit_code == 0, result.output
    assert summary in result.output


def test_hypertable_model_migration_roundtrip(tmp_path):
    class Reading(Model):
        id: int = Field(db_pk=True)
        observed: int = Field(db_column="at")

        class Meta:
            is_table = True
            primary_key = ("id", "observed")
            hypertable = Hypertable("observed", ["id", "observed"], migrate_data=True)

    target = _snapshot_from_models([Reading], "postgres")
    assert target["extensions"] == ["timescaledb"]
    definition = target["tables"]["reading"]["hypertable"]
    assert definition == {"time_column": "at", "migrate_data": True}

    empty = {"version": 1, "tables": {}}
    def diff(old, new):
        return json.loads(migration_compute_diff(json.dumps(old), json.dumps(new)))

    ordinary = deepcopy(target)
    del ordinary["tables"]["reading"]["hypertable"]
    del ordinary["extensions"]
    for initial, final in [(empty, target), (ordinary, target), (target, ordinary), (target, empty)]:
        path = generate_migration_file(diff(initial, final), migrations_dir=tmp_path)
        module = load_migration_module(path)
        assert module is not None
        replayed = assert_migration_parity(module, initial)
        assert not diff(replayed, final)
        from types import SimpleNamespace
        restored = assert_migration_parity(SimpleNamespace(upgrade=module.downgrade), final)
        assert not diff(restored, initial)

    target2 = deepcopy(target)
    target2["tables"]["reading"]["hypertable"] = {"time_column": "id"}
    ops = diff(target, target2)
    assert [op["type"] for op in ops] == ["set_hypertable_state"]
    module = load_migration_module(generate_migration_file(ops, migrations_dir=tmp_path))
    assert module is not None
    for action in (module.upgrade, module.downgrade):
        ctx = MigrationContext(mode="execute")
        with pytest.raises(RuntimeError, match="Manual hypertable"):
            action(ctx)
        assert not ctx._sql_statements

    ctx = MigrationContext(mode="collect")
    ctx.create_table("reading", target["tables"]["reading"]["fields"], primary_key=["id", "at"], hypertable=definition)
    ctx.rename_column("reading", "at", "measured")
    state = SchemaState()
    for op in ctx.get_collected_operations():
        state.apply_operation(op)
    assert state.tables["reading"]["hypertable"] == {**definition, "time_column": "measured"}


def test_hypertable_dimension_validation():
    with pytest.raises(
        ValueError, match=r"Hypertable\.primary_key must contain at least one field name"
    ):
        Hypertable("at", ())
    with pytest.raises(
        ValueError, match=r"Hypertable\.primary_key cannot contain duplicate field names"
    ):
        Hypertable("at", ("id", "at", "at"))

    with pytest.raises(ValueError, match="primary key"):
        class MissingMember(Model):
            id: int = Field(db_pk=True)
            at: int

            class Meta:
                is_table = True
                hypertable = Hypertable("at")

    with pytest.raises(ValueError, match="unique index bad"):
        class PartialUnique(Model):
            id: int = Field(db_pk=True)
            at: int

            class Meta:
                is_table = True
                hypertable = Hypertable("at", ("id", "at"))
                indexes = [Index(("id",), name="bad", unique=True, where="at > 0")]

    with pytest.raises(ValueError, match="timestamp, or integer"):
        class InvalidType(Model):
            at: str = Field(db_pk=True)

            class Meta:
                is_table = True
                hypertable = Hypertable("at")

    with pytest.raises(ValueError, match="conflicting primary_key"):
        class ConflictingKeys(Model):
            id: int = Field(db_pk=True)
            at: int

            class Meta:
                is_table = True
                primary_key = ("id", "at")
                hypertable = Hypertable("at", ("at", "id"))


@pytest.mark.asyncio
@pytest.mark.parametrize("enum_first", [True, False])
async def test_hypertable_conversion_requires_atomic_batch(enum_first, readings_table):
    from unittest.mock import Mock
    ctx = MigrationContext(mode="execute", db_conn=Mock())
    ctx.create_table(
        "readings",
        readings_table["fields"],
        primary_key=readings_table["primary_key"],
    )
    if enum_first:
        ctx.add_enum_value("status", "new")
    ctx.convert_to_hypertable("readings", "at")
    if not enum_first:
        ctx.execute("ALTER TYPE status ADD VALUE 'new'")
    with pytest.raises(RuntimeError, match="separate migration"):
        await ctx._execute_collected_sql()
    assert ctx._sql_statements == []
    assert not ctx._non_transactional_ddl
    assert not ctx._requires_transaction


@pytest.fixture
def readings_table():
    class Reading(Model):
        id: int = Field(db_pk=True)
        at: int

        class Meta:
            is_table = True
            table_name = "readings"
            hypertable = Hypertable("at", ("id", "at"))

    return _snapshot_from_models([Reading], "postgres")["tables"]["readings"]


@pytest.fixture
def bad_dimension_migrations(tmp_path, readings_table):
    generate_migration_file(
        [{"type": "create_table", "table": readings_table}],
        tmp_path,
        "initial",
    )
    (tmp_path / "0002_bad_dimension.py").write_text(
        'depends_on = "0001_initial"\n\n'
        "def upgrade(ctx):\n"
        '    ctx.execute("SELECT 1")\n'
        '    ctx.set_hypertable_state("readings", {"time_column": "observed"})\n'
    )
    return tmp_path


def test_replay_rejects_hypertable_state_with_missing_dimension(bad_dimension_migrations):
    with pytest.raises(
        MigrationReplayError,
        match=(
            r"0002_bad_dimension\.py: hypertable state after this migration is invalid: "
            r'.*dimension "observed": expected a stored column'
        ),
    ):
        replay_migrations(str(bad_dimension_migrations))


def test_finish_migration_validates_pending_hypertable_state(readings_table, monkeypatch):
    from unittest.mock import Mock

    state = SchemaState()
    state.apply_operation({"type": "create_table", "table": readings_table})
    validate = Mock(wraps=state.validate_hypertables)
    monkeypatch.setattr(state, "validate_hypertables", validate)

    state.finish_migration("0001_initial.py")
    validate.assert_not_called()

    state.apply_operation(
        {
            "type": "set_hypertable_state",
            "table": "readings",
            "new": {"time_column": "observed"},
        }
    )
    with pytest.raises(
        MigrationReplayError,
        match=(
            r"0002_bad_dimension\.py: hypertable state after this migration is invalid: "
            r'.*dimension "observed": expected a stored column\. '
            r"Edit this migration file to correct the operation\."
        ),
    ):
        state.finish_migration("0002_bad_dimension.py")

    state.finish_migration("0003_next.py")
    validate.assert_called_once_with()


@pytest.mark.asyncio
async def test_apply_migrations_rejects_invalid_hypertable_before_sql(
    bad_dimension_migrations, monkeypatch
):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from oxyde.migrations import executor

    connection = SimpleNamespace(url="postgresql://localhost/test")
    release_lock = AsyncMock()
    execute_sql = AsyncMock()
    record = AsyncMock()
    monkeypatch.setattr(executor, "ensure_migrations_table", AsyncMock())
    monkeypatch.setattr(
        executor, "get_applied_migrations", AsyncMock(return_value=["0001_initial"])
    )
    monkeypatch.setattr(
        executor, "_get_connection_async", AsyncMock(return_value=connection)
    )
    monkeypatch.setattr(
        executor, "_acquire_migration_lock", AsyncMock(return_value=(True, 123))
    )
    monkeypatch.setattr(executor, "_release_migration_lock", release_lock)
    monkeypatch.setattr(MigrationContext, "_execute_collected_sql", execute_sql)
    monkeypatch.setattr(executor, "record_migration", record)

    with pytest.raises(
        MigrationReplayError,
        match=r"0002_bad_dimension\.py: hypertable state after this migration is invalid",
    ):
        await executor.apply_migrations(str(bad_dimension_migrations))

    execute_sql.assert_not_called()
    record.assert_not_called()
    release_lock.assert_awaited_once_with(connection, "postgres", 123)


def test_hypertable_dimension_change_replays_and_downgrade_restores_original_key(tmp_path):
    from types import SimpleNamespace

    class Before(Model):
        id: int = Field(db_pk=True)
        at: int

        class Meta:
            is_table = True
            table_name = "readings"
            hypertable = Hypertable("at", ("id", "at"))

    class After(Model):
        id: int = Field(db_pk=True)
        ts: int

        class Meta:
            is_table = True
            table_name = "readings"
            hypertable = Hypertable("ts", ("id", "ts"))

    def diff(old, new):
        return json.loads(migration_compute_diff(json.dumps(old), json.dumps(new)))

    before = _snapshot_from_models([Before], "postgres")
    after = _snapshot_from_models([After], "postgres")
    generate_migration_file(diff({"version": 1, "tables": {}}, before), tmp_path, "initial")
    path = generate_migration_file(diff(before, after), tmp_path)
    upgrade, downgrade = path.read_text().split("def downgrade(ctx):", 1)
    assert (
        upgrade.index("ctx.set_hypertable_state('readings', {'time_column': 'ts'})")
        < upgrade.index("ctx.add_column(")
        < upgrade.index("ctx.alter_primary_key(")
    )
    assert diff(replay_migrations(str(tmp_path)), after) == []
    assert (
        downgrade.index("ctx.require_manual(")
        < downgrade.index("ctx.set_hypertable_state('readings', {'time_column': 'at'})")
        < downgrade.index("ctx.add_column(")
        < downgrade.index("ctx.alter_primary_key(")
    )

    module = load_migration_module(path)
    assert module is not None
    upgraded = assert_migration_parity(module, before)
    assert diff(upgraded, after) == []
    restored = assert_migration_parity(SimpleNamespace(upgrade=module.downgrade), upgraded)
    assert diff(restored, before) == []


@pytest.mark.parametrize("rename_column", [False, True], ids=["table", "column"])
def test_hypertable_downgrade_reverses_renames_first(tmp_path, rename_column):
    from types import SimpleNamespace

    class Before(Model):
        id: int
        at: int

        class Meta:
            is_table = True
            table_name = "readings"
            primary_key = ("id", "at")

    before = _snapshot_from_models([Before], "postgres")
    if rename_column:
        rename = {
            "type": "rename_column",
            "table": "readings",
            "old_name": "at",
            "new_name": "ts",
        }
        reverse_rename = 'ctx.rename_column("readings", "ts", "at")'
    else:
        rename = {"type": "rename_table", "old_name": "readings", "new_name": "archive"}
        reverse_rename = 'ctx.rename_table("archive", "readings")'
    path = generate_migration_file(
        [
            {"type": "convert_to_hypertable", "table": "readings", "time_column": "at"},
            rename,
        ],
        tmp_path,
    )
    downgrade = path.read_text().split("def downgrade(ctx):", 1)[1]
    assert downgrade.index(reverse_rename) < downgrade.index(
        "ctx.set_hypertable_state('readings', None)"
    )

    module = load_migration_module(path)
    assert module is not None
    upgraded = assert_migration_parity(module, before)
    restored = assert_migration_parity(SimpleNamespace(upgrade=module.downgrade), upgraded)
    assert set(restored["tables"]) == {"readings"}
    readings = restored["tables"]["readings"]
    assert {field["name"] for field in readings["fields"]} == {"id", "at"}
    assert readings.get("hypertable") is None


def test_migration_numbers_roll_over_numerically(tmp_path):
    first = tmp_path / "9999_last_four_digits.py"
    first.write_text("depends_on = None\n")
    assert _get_next_migration_number(tmp_path) == "10000"
    assert _get_previous_migration(tmp_path) == first.stem

    second = generate_migration_file([], tmp_path, "aaa", depends_on=first.stem)
    assert second.name == "10000_aaa.py"
    same_number = tmp_path / "10000_zzz.py"
    same_number.write_text("depends_on = None\n")
    assert _get_next_migration_number(tmp_path) == "10001"
    assert _get_previous_migration(tmp_path) == same_number.stem
    assert list_migration_files(tmp_path) == [first, second, same_number]
    assert get_migration_files(str(tmp_path)) == [first, second, same_number]


@pytest.mark.parametrize(
    ("create_hypertable", "fail_second_write"),
    [(False, False), (True, False), (False, True)],
    ids=["convert", "create", "failed-write"],
)
def test_makemigrations_splits_enum_additions_from_hypertable_ddl(
    tmp_path, monkeypatch, create_hypertable, fail_second_write
):
    from types import SimpleNamespace

    from typer.testing import CliRunner

    from oxyde.cli import migrations as cli
    from oxyde.core import migration_infer_name
    from oxyde.migrations import generator

    class Before(Model):
        id: int = Field(db_pk=True)
        at: int
        state: PublishState

        class Meta:
            is_table = True
            table_name = "readings"
            primary_key = ("id", "at")

    before = _snapshot_from_models([Before], "postgres")
    initial_ops = json.loads(
        migration_compute_diff(
            json.dumps({"version": 1, "tables": {}}), json.dumps(before)
        )
    )
    initial = generate_migration_file(initial_ops, tmp_path, "initial").rename(
        tmp_path / "9999_initial.py"
    )

    class After(Model):
        id: int = Field(db_pk=True)
        at: int
        state: ExtendedPublishState

        class Meta:
            is_table = True
            table_name = "readings"
            primary_key = ("id", "at")

    class HypertableReading(Model):
        id: int = Field(db_pk=True)
        at: int
        state: ExtendedPublishState

        class Meta:
            is_table = True
            table_name = "measurements" if create_hypertable else "readings"
            hypertable = Hypertable("at", ("id", "at"))

    models: list[type[Model]] = (
        [After, HypertableReading] if create_hypertable else [HypertableReading]
    )
    after = _snapshot_from_models(models, "postgres")
    ops = json.loads(migration_compute_diff(json.dumps(before), json.dumps(after)))
    enum_ops = [op for op in ops if op["type"] == "add_enum_value"]
    enum_name = migration_infer_name(json.dumps(enum_ops))
    monkeypatch.setattr(cli, "import_models", lambda _: 1)
    monkeypatch.setattr(
        cli,
        "load_config_or_exit",
        lambda: SimpleNamespace(models=[], migrations_dir=tmp_path, dialect="postgres"),
    )
    monkeypatch.setattr("oxyde.codegen.write_stubs", lambda _: None)

    runner = CliRunner()
    command = ["makemigrations", "--name", "aaa_hypertable"]
    preview = runner.invoke(cli.app, [*command, "--dry-run"])
    assert preview.exit_code == 0, preview.output
    assert preview.output.count("Would create migration file") == 2
    assert f"Migration name: {enum_name}" in preview.output
    assert "Migration name: aaa_hypertable" in preview.output
    assert list_migration_files(tmp_path) == [initial]

    first = tmp_path / f"10000_{enum_name}.py"
    second = tmp_path / "10001_aaa_hypertable.py"

    def get_previous(directory):
        assert not first.exists(), "The split must pass the second dependency explicitly"
        return _get_previous_migration(directory)

    monkeypatch.setattr(generator, "_get_previous_migration", get_previous)
    if fail_second_write:

        def generate(batch, **kwargs):
            if kwargs["depends_on"] == first.stem:
                assert first.is_file()
                raise OSError("simulated second write failure")
            return generate_migration_file(batch, **kwargs)

        monkeypatch.setattr("oxyde.migrations.generate_migration_file", generate)

    result = runner.invoke(cli.app, command)
    if fail_second_write:
        assert result.exit_code == 1
        assert "simulated second write failure" in result.output
        assert list_migration_files(tmp_path) == [initial]
        return

    assert result.exit_code == 0, result.output
    assert list_migration_files(tmp_path) == [initial, first, second]
    assert f'depends_on = "{initial.stem}"' in first.read_text()
    assert f'depends_on = "{first.stem}"' in second.read_text()

    state = SchemaState()
    for path, transactional in [(initial, True), (first, False), (second, True)]:
        module = load_migration_module(path)
        assert module is not None
        ctx = MigrationContext(mode="execute", schema_state=state)
        module.upgrade(ctx)
        assert ctx._should_use_transaction() is transactional
        if path == first:
            collect = MigrationContext(mode="collect")
            module.upgrade(collect)
            assert collect.get_collected_operations() == enum_ops
        elif path == second:
            operation = "create_table" if create_hypertable else "convert_to_hypertable"
            assert f"ctx.{operation}(" in second.read_text()
    replayed = replay_migrations(str(tmp_path))
    assert json.loads(
        migration_compute_diff(json.dumps(replayed), json.dumps(after))
    ) == []


def test_hypertable_duplicate_index_warns_only_during_extraction(recwarn):
    class Reading(Model):
        id: int = Field(db_pk=True)
        at: int = Field(db_index=True)

        class Meta:
            is_table = True
            hypertable = Hypertable("at", ("id", "at"))
            indexes = [Index(("at",))]

    assert not recwarn
    with pytest.warns(UserWarning, match="Meta.indexes already contains an index") as warnings:
        extract_current_schema(dialect="postgres")
    assert len(warnings) == 1


def test_hypertable_unique_expression_keys_and_foreign_keys():
    class Reading(Model):
        id: int = Field(db_pk=True)
        label: str
        at: int

        class Meta:
            is_table = True
            hypertable = Hypertable("at", ("id", "at"))
            indexes = [Index((Lower("label"), "at"), unique=True, name="label_at")]

    target = _snapshot_from_models([Reading], "postgres")
    t = target["tables"]["reading"]
    idx = t["indexes"][0]
    idx["fields"].pop()
    idx["where"] = "at > 0"
    empty = {"tables": {}, "version": 1}
    with pytest.raises(ValueError, match="unique index label_at"):
        migration_compute_diff(json.dumps(empty), json.dumps(target))
    t["indexes"] = []
    copy = deepcopy(t)
    copy["name"] = "other"
    target["tables"]["other"] = copy
    copy["foreign_keys"] = [
        {"name": "other_reading", "columns": ["id", "at"], "ref_table": "reading",
         "ref_columns": ["id", "at"]}
    ]
    with pytest.raises(ValueError, match="other_reading"):
        migration_compute_diff(json.dumps(empty), json.dumps(target))

    # An ordinary table with an eligible FK is created after the referenced table converts.
    del copy["hypertable"]
    ordinary = deepcopy(target)
    del ordinary["tables"]["other"]
    del ordinary["tables"]["reading"]["hypertable"]
    ordinary["tables"]["reading"]["primary_key"] = ["id"]
    ops = json.loads(migration_compute_diff(json.dumps(ordinary), json.dumps(target)))
    assert [op["type"] for op in ops] == ["alter_primary_key", "convert_to_hypertable", "create_table"]


def test_hypertable_authored_helpers_reject_invalid_wire_types():
    ctx = MigrationContext(mode="collect")
    with pytest.raises(ValueError, match="boolean"):
        ctx.set_hypertable_state("reading", {"time_column": "at", "migrate_data": "false"})
    assert ctx.get_collected_operations() == []
