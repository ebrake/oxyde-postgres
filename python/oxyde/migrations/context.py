"""Migration context for upgrade/downgrade operations."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

from oxyde._msgpack import msgpack
from oxyde.core import (
    begin_transaction,
    commit_transaction,
    execute_in_transaction,
    migration_to_sql,
    migration_validate_extension_name,
    rollback_transaction,
)
from oxyde.core.ir import build_raw_sql_ir
from oxyde.db.pool import _msgpack_encoder

if TYPE_CHECKING:
    from oxyde.db.pool import AsyncDatabase as DatabaseConnection
    from oxyde.migrations.replay import SchemaState


def _is_postgres_enum_add_value_sql(sql: str) -> bool:
    """Detect ALTER TYPE ... ADD VALUE in raw SQL — used only for ctx.execute()."""
    upper = sql.strip().upper()
    return upper.startswith("ALTER TYPE ") and " ADD VALUE " in upper


class MigrationContext:
    """Context for executing migrations.

    Works in two modes (user doesn't know about this):
    - "collect": Collects operations for replay (used by makemigrations)
    - "execute": Generates and executes SQL (used by migrate)
    """

    def __init__(
        self,
        mode: str = "execute",
        db_alias: str | None = None,
        dialect: str | None = None,
        db_conn: DatabaseConnection | None = None,
        schema_state: SchemaState | None = None,
    ) -> None:
        """Initialize migration context.

        Args:
            mode: Internal mode - "collect" or "execute"
            db_alias: Database alias for execute mode (deprecated, use db_conn)
            dialect: Database dialect (postgres)
            db_conn: Database connection (for execute mode)
            schema_state: Schema state, updated after each operation for SQL resolution
        """
        self._mode = mode
        self._db_alias = db_alias
        self._dialect = dialect or "postgres"
        from oxyde.migrations.utils import validate_dialect

        validate_dialect(self._dialect)
        self._db_conn = db_conn
        self._schema_state = schema_state
        self._operations: list[dict[str, Any]] = []
        self._raw_sql_seen = False
        self._sql_statements: list[str] = []
        self._non_transactional_ddl = False
        self._requires_transaction = False

    @property
    def dialect(self) -> str:
        """Get current database dialect.

        Returns:
            Database dialect: "postgres"
        """
        return self._dialect

    def _extension_op(self, kind: str, name: str) -> None:
        migration_validate_extension_name(name)
        op = {"type": kind, "name": name}
        if self._mode == "collect":
            self._operations.append(op)
        else:
            self._execute_operation(op)

    def ensure_extension(self, name: str) -> None:
        """Declare a requirement and install the extension if it is absent."""
        self._extension_op("ensure_extension", name)

    def remove_extension_requirement(self, name: str) -> None:
        """Forget a requirement without uninstalling the extension (no SQL)."""
        self._extension_op("remove_extension_requirement", name)

    def drop_extension(self, name: str) -> None:
        """Explicitly uninstall an extension, refusing to drop dependent objects."""
        self._extension_op("drop_extension", name)

    def create_enum_type(self, name: str, values: list[str]) -> None:
        op = {
            "type": "create_enum_type",
            "name": name,
            "values": values,
        }

        if self._mode == "collect":
            self._operations.append(op)
        else:
            self._execute_operation(op)

    def drop_enum_type(self, name: str) -> None:
        op = {
            "type": "drop_enum_type",
            "name": name,
        }

        if self._mode == "collect":
            self._operations.append(op)
        else:
            self._execute_operation(op)

    def add_enum_value(
        self,
        name: str,
        value: str,
        fields: list[dict[str, Any]] | None = None,
    ) -> None:
        op = {
            "type": "add_enum_value",
            "name": name,
            "value": value,
            "fields": fields or [],
        }

        if self._mode == "collect":
            self._operations.append(op)
        else:
            self._non_transactional_ddl = True
            self._execute_operation(op)

    def alter_enum_type(
        self,
        name: str,
        old_values: list[str],
        new_values: list[str],
    ) -> None:
        op = {
            "type": "alter_enum_type",
            "name": name,
            "old_values": old_values,
            "new_values": new_values,
        }

        if self._mode == "collect":
            self._operations.append(op)
        else:
            self._execute_operation(op)

    def require_manual(self, message: str) -> None:
        if self._mode == "execute":
            raise RuntimeError(message)

    # ========================================================================
    # Table operations
    # ========================================================================

    def create_table(
        self,
        name: str,
        fields: list[dict[str, Any]],
        indexes: list[dict[str, Any]] | None = None,
        foreign_keys: list[dict[str, Any]] | None = None,
        checks: list[dict[str, Any]] | None = None,
        *,
        primary_key: list[str] | tuple[str, ...] | None = None,
        hypertable: dict[str, Any] | None = None,
    ) -> None:
        """Create a table.

        Args:
            name: Table name
            fields: List of field definitions
            indexes: List of index definitions (optional)
            foreign_keys: List of foreign key definitions (optional)
            checks: List of check constraint definitions (optional)
        """
        op = {
            "type": "create_table",
            "table": {
                "name": name,
                **({"hypertable": hypertable} if hypertable is not None else {}),
                **(
                    {"primary_key": list(primary_key)}
                    if primary_key is not None
                    else {}
                ),
                "fields": fields,
                "indexes": indexes or [],
                "foreign_keys": foreign_keys or [],
                "checks": checks or [],
                "comment": None,
            },
        }

        if primary_key is not None or hypertable is not None:
            if primary_key is not None and not isinstance(primary_key, (tuple, list)):
                raise TypeError("primary_key must be a tuple or list of columns")
            from oxyde.migrations.replay import SchemaState

            SchemaState().apply_operation(op)

        if self._mode == "collect":
            self._operations.append(op)
        else:
            self._execute_operation(op)

    def convert_to_hypertable(
        self, table: str, time_column: str, migrate_data: bool = False
    ) -> None:
        """Convert a table with a compatible physical primary key and unique indexes."""
        op = {
            "type": "convert_to_hypertable",
            "table": table,
            "time_column": time_column,
            **({"migrate_data": migrate_data} if migrate_data is not False else {}),
        }
        self._hypertable_operation(op)

    def set_hypertable_state(
        self, table: str, definition: dict[str, Any] | None
    ) -> None:
        """Record the dimension after hand-written SQL. Emits no SQL."""
        op = {
            "type": "set_hypertable_state",
            "table": table,
            **({"new": definition} if definition is not None else {}),
        }
        self._hypertable_operation(op)

    def _hypertable_operation(self, op: dict[str, Any]) -> None:
        if self._mode == "collect":
            # Use native deserialization for authored helpers as well as generated files.
            self._operations.append(self._get_schema_state().resolve_operation(op))
        else:
            self._execute_operation(op)

    def alter_primary_key(
        self,
        table: str,
        columns: list[str] | tuple[str, ...],
        *,
        _effects: dict[str, Any] | None = None,
    ) -> None:
        """Replace the database primary key with these ordered column names."""
        if not isinstance(columns, (tuple, list)):
            raise TypeError("columns must be a tuple or list")
        self._primary_key_op(
            {"type": "alter_primary_key", "table": table, "new": list(columns)},
            _effects,
        )

    def drop_primary_key(
        self, table: str, *, _effects: dict[str, Any] | None = None
    ) -> None:
        """Remove the primary key, refusing to remove dependent foreign keys."""
        self._primary_key_op({"type": "drop_primary_key", "table": table}, _effects)

    def _primary_key_op(
        self, op: dict[str, Any], effects: dict[str, Any] | None
    ) -> None:
        if effects is not None:
            op["effects"] = effects
        state = self._get_schema_state()
        resolved = state.resolve_operation(op)
        if self._mode == "collect":
            self._operations.append(op)
        else:
            self._execute_operation(resolved, replay_op=op)

    def drop_table(self, name: str) -> None:
        """Drop a table.

        Args:
            name: Table name
        """
        op = {"type": "drop_table", "name": name}

        if self._mode == "collect":
            self._operations.append(op)
        else:
            self._execute_operation(op)

    def rename_table(self, old_name: str, new_name: str) -> None:
        """Rename a table.

        Args:
            old_name: Current table name
            new_name: New table name
        """
        op = {
            "type": "rename_table",
            "old_name": old_name,
            "new_name": new_name,
        }

        if self._mode == "collect":
            self._operations.append(op)
        else:
            self._execute_operation(op)

    # ========================================================================
    # Column operations
    # ========================================================================

    def add_column(
        self, table: str, field: dict[str, Any], *, defer_primary_key: bool = False
    ) -> None:
        """Add a column to a table.

        Args:
            table: Table name
            field: Field definition dict
        """
        op: dict[str, Any] = {"type": "add_column", "table": table, "field": field}
        if defer_primary_key:
            op["defer_primary_key"] = True

        if self._mode == "collect":
            self._operations.append(op)
        else:
            self._execute_operation(op)

    def drop_column(self, table: str, field_name: str) -> None:
        """Drop a column from a table.

        Args:
            table: Table name
            field_name: Column name to drop
        """
        op = {"type": "drop_column", "table": table, "field": field_name}

        if self._mode == "collect":
            self._operations.append(op)
        else:
            self._execute_operation(
                self._get_schema_state().resolve_operation(op), replay_op=op
            )

    def rename_column(self, table: str, old_name: str, new_name: str) -> None:
        """Rename a column.

        Args:
            table: Table name
            old_name: Current column name
            new_name: New column name
        """
        op = {
            "type": "rename_column",
            "table": table,
            "old_name": old_name,
            "new_name": new_name,
        }

        if self._mode == "collect":
            self._operations.append(op)
        else:
            self._execute_operation(op)

    def alter_column(
        self,
        table: str,
        field_name: str,
        *,
        _key_columns: list[str] | None = None,
        **changes: Any,
    ) -> None:
        """Alter column properties (nullable, type, default, etc.).

        Args:
            table: Table name
            field_name: Column name
            **changes: Properties to change (nullable, type, default, etc.)
        """
        # For collect mode, store simple format
        if self._mode == "collect":
            op: dict[str, Any] = {
                "type": "alter_column",
                "table": table,
                "column": field_name,
                "changes": changes,
                **({"key_columns": _key_columns} if _key_columns is not None else {}),
            }
            self._operations.append(op)
            return

        from oxyde.migrations.replay import resolve_alter_column

        state = self._get_schema_state()
        op = {
            "type": "alter_column",
            "table": table,
            "column": field_name,
            "changes": changes,
        }
        self._execute_operation(
            resolve_alter_column(state, table, field_name, changes, _key_columns),
            replay_op=op,
        )

    # ========================================================================
    # Index operations
    # ========================================================================

    def create_index(self, table: str, index: dict[str, Any]) -> None:
        """Create an index.

        Args:
            table: Table name
            index: Index definition dict
        """
        op = {"type": "create_index", "table": table, "index": index}

        if self._mode == "collect":
            self._operations.append(op)
        else:
            self._execute_operation(op)

    def drop_index(self, table: str, index_name: str) -> None:
        """Drop an index.

        Args:
            table: Table name
            index_name: Index name to drop
        """
        op = {"type": "drop_index", "table": table, "name": index_name}

        if self._mode == "collect":
            self._operations.append(op)
        else:
            self._execute_operation(op)

    # ========================================================================
    # Foreign key operations
    # ========================================================================

    def add_foreign_key(
        self,
        table: str,
        name: str,
        columns: list[str],
        ref_table: str,
        ref_columns: list[str],
        on_delete: str = "NO ACTION",
        on_update: str = "NO ACTION",
    ) -> None:
        """Add a foreign key constraint.

        Args:
            table: Table name
            name: Constraint name
            columns: Local columns
            ref_table: Referenced table name
            ref_columns: Referenced columns
            on_delete: ON DELETE action (CASCADE, SET NULL, RESTRICT, NO ACTION)
            on_update: ON UPDATE action
        """
        op = {
            "type": "add_foreign_key",
            "table": table,
            "fk": {
                "name": name,
                "columns": columns,
                "ref_table": ref_table,
                "ref_columns": ref_columns,
                "on_delete": on_delete,
                "on_update": on_update,
            },
        }

        if self._mode == "collect":
            self._operations.append(op)
        else:
            self._execute_operation(op)

    def drop_foreign_key(self, table: str, name: str) -> None:
        """Drop a foreign key constraint.

        Args:
            table: Table name
            name: Constraint name to drop
        """
        op = {"type": "drop_foreign_key", "table": table, "name": name}

        if self._mode == "collect":
            self._operations.append(op)
        else:
            self._execute_operation(op)

    # ========================================================================
    # Check constraint operations
    # ========================================================================

    def add_check(self, table: str, name: str, expression: str) -> None:
        """Add a check constraint.

        Args:
            table: Table name
            name: Constraint name
            expression: SQL expression for the check
        """
        op = {
            "type": "add_check",
            "table": table,
            "check": {
                "name": name,
                "expression": expression,
            },
        }

        if self._mode == "collect":
            self._operations.append(op)
        else:
            self._execute_operation(op)

    def drop_check(self, table: str, name: str) -> None:
        """Drop a check constraint.

        Args:
            table: Table name
            name: Constraint name to drop
        """
        op = {"type": "drop_check", "table": table, "name": name}

        if self._mode == "collect":
            self._operations.append(op)
        else:
            self._execute_operation(op)

    # ========================================================================
    # Custom operations
    # ========================================================================

    def execute(self, sql: str) -> None:
        """Execute arbitrary SQL (for data migrations, added manually).

        This is ignored in "collect" mode (doesn't affect schema structure),
        but the fact is recorded so `oxyde migrations squash` can warn that
        the file contains manual SQL not carried over by the squash.

        Args:
            sql: SQL statement to execute
        """
        if self._mode == "execute":
            if self._dialect == "postgres" and _is_postgres_enum_add_value_sql(sql):
                self._non_transactional_ddl = True
            self._execute_raw_sql(sql)
        else:
            # Collect mode: schema-neutral, but squash must know about it
            self._raw_sql_seen = True

    @property
    def has_raw_sql(self) -> bool:
        """True if upgrade() called execute() with manual SQL (collect mode)."""
        return self._raw_sql_seen

    # ========================================================================
    # Internal methods
    # ========================================================================

    def get_collected_operations(self) -> list[dict[str, Any]]:
        """Get collected operations (for replay). Internal use only.

        Returns:
            List of collected operations
        """
        return self._operations

    def _get_schema_state(self) -> SchemaState:
        if self._schema_state is None:
            from oxyde.migrations.replay import SchemaState

            self._schema_state = SchemaState()
        return self._schema_state

    def _execute_operation(
        self, op: dict[str, Any], *, replay_op: dict[str, Any] | None = None
    ) -> None:
        """Convert operation to SQL and execute in database.

        Args:
            op: Operation dictionary
        """
        # Normalize legacy field dicts (python_type form) — Rust requires
        # column_type. Single legacy funnel for the execute path.
        from oxyde.migrations.utils import normalize_op_fields

        if op["type"] == "convert_to_hypertable" or (
            op["type"] == "create_table" and op["table"].get("hypertable") is not None
        ):
            self._requires_transaction = True
        replay_op = op if replay_op is None else replay_op
        op = normalize_op_fields(op)

        # Convert operation to SQL using Rust
        operations_json = json.dumps([op])
        sql_statements = migration_to_sql(operations_json, self._dialect)

        self._get_schema_state().apply_operation(replay_op)

        # Execute each SQL statement
        for sql in sql_statements:
            self._execute_raw_sql(sql)

    def _execute_raw_sql(self, sql: str) -> None:
        """Execute SQL in database (collects SQL for batch execution).

        Args:
            sql: SQL statement
        """
        if self._mode != "execute":
            return

        # Collect SQL statements for batch execution
        # They will be executed by the executor after upgrade() completes
        self._sql_statements.append(sql)

    async def _execute_collected_sql(self) -> None:
        """Execute all collected SQL statements wrapped in a transaction.

        This is called by the executor after upgrade() completes.

        Transaction behavior by dialect:
        - PostgreSQL: DDL is transactional except ALTER TYPE ADD VALUE chains

        IMPORTANT: We use the Rust transaction API (begin_transaction/execute_in_transaction)
        instead of raw BEGIN/COMMIT SQL because the connection pool may assign different
        connections to different queries. The Rust transaction API ensures all queries
        in a transaction use the same connection.
        """
        if not self._sql_statements:
            return

        if self._db_conn is None:
            raise RuntimeError("Cannot execute SQL: no database connection provided")

        tx_id = None
        try:
            use_transaction = self._should_use_transaction()
            if use_transaction:
                tx_id = await begin_transaction(self._db_conn.name)

            for sql in self._sql_statements:
                sql_ir = build_raw_sql_ir(sql=sql)
                if tx_id is not None:
                    ir_bytes = msgpack.packb(sql_ir, default=_msgpack_encoder)
                    await execute_in_transaction(self._db_conn.name, tx_id, ir_bytes)
                else:
                    await self._db_conn.execute(sql_ir)

            if tx_id is not None:
                await commit_transaction(tx_id)

        except Exception:
            if tx_id is not None:
                try:
                    await rollback_transaction(tx_id)
                except Exception:
                    pass  # Ignore rollback errors
            raise

        finally:
            # Clear collected statements
            self._sql_statements = []
            self._non_transactional_ddl = False
            self._requires_transaction = False

    def _should_use_transaction(self) -> bool:
        if self._non_transactional_ddl:
            if self._requires_transaction:
                raise RuntimeError(
                    "Hypertable changes require an atomic migration. Move ALTER TYPE ADD VALUE to a separate migration."
                )
            return False
        return True


__all__ = ["MigrationContext"]
