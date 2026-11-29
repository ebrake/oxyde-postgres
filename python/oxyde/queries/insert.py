"""INSERT query builder for single and bulk inserts (internal).

InsertQuery is used internally by QueryManager for create() and bulk_create().
Use Model.objects.create() and Model.objects.bulk_create() instead.

Example (via Manager):
    user = await User.objects.create(name="Alice", age=30)
    users = await User.objects.bulk_create([
        User(name="Alice", age=30),
        User(name="Bob", age=25),
    ])
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from functools import partial
from typing import TYPE_CHECKING, Any

from oxyde._msgpack import msgpack
from oxyde.core import ir
from oxyde.models.metadata import (
    db_column_for,
    is_column_field,
    validate_conflict_target,
)
from oxyde.queries.base import (
    SupportsExecute,
    _build_bind_types,
    _build_column_types,
    _field_columns,
    _map_values_to_columns,
    _model_key,
    _primary_key_meta,
    _serialize_column_values,
)
from oxyde.queries.expressions import _serialize_value_for_ir

if TYPE_CHECKING:
    from oxyde.models.base import Model


_INSERTED_ALIAS = "__oxyde_inserted"


class InsertQuery:
    """INSERT query builder."""

    def __init__(self, model_class: type[Model]):
        self.model_class = model_class
        self._values: dict[str, Any] = {}
        self._bulk_values: list[dict[str, Any]] | None = None
        self._on_conflict: dict[str, Any] | None = None

    def _clone(self) -> InsertQuery:
        clone = InsertQuery(self.model_class)
        clone._values = dict(self._values)
        clone._bulk_values = list(self._bulk_values) if self._bulk_values else None
        clone._on_conflict = self._on_conflict
        return clone

    def values(self, **kwargs: Any) -> InsertQuery:
        """Set values to insert."""
        clone = self._clone()
        clone._values = dict(kwargs)
        clone._bulk_values = None
        return clone

    def bulk_values(self, values: list[dict[str, Any]]) -> InsertQuery:
        """Set bulk values for batch insert."""
        clone = self._clone()
        clone._bulk_values = list(values)
        clone._values = {}
        return clone

    def _identity_conflict_target(self) -> str:
        column = _primary_key_meta(self.model_class).db_column
        if self.model_class._db_meta.has_composite_key:
            try:
                validate_conflict_target(self.model_class, [column])
            except ValueError as exc:
                raise ValueError(
                    f"{exc}. Use objects.create() to insert or declare db_unique=True on the scalar identity for singleton upserts."
                ) from exc
        return column

    def on_conflict_update(
        self,
        update_fields: Iterable[str],
        values: dict[str, Any] | None = None,
        *,
        columns: tuple[str, ...] | None = None,
    ) -> InsertQuery:
        """On primary-key conflict, assign proposed columns and explicit values."""
        clone = self._clone()
        update_columns = _map_values_to_columns(
            self.model_class, dict.fromkeys(update_fields)
        )
        clone._on_conflict = {
            "columns": self._conflict_columns(columns),
            "action": "update",
            "inserted_alias": self._inserted_alias(),
        }
        if update_columns:
            clone._on_conflict["update_columns"] = list(update_columns)
        if values:
            clone._on_conflict["update_values"] = dict(values)
        return clone

    def on_conflict_do_select(self, fields: str | Iterable[str]) -> InsertQuery:
        """Return the existing row on conflict (PostgreSQL 19+)."""
        if isinstance(fields, str):
            fields = [fields]
        clone = self._clone()
        columns = tuple(db_column_for(self.model_class, field) for field in fields)
        clone._on_conflict = {
            "columns": self._conflict_columns(columns),
            "action": "select",
            "inserted_alias": self._inserted_alias(),
        }
        return clone

    def _conflict_columns(self, target: tuple[str, ...] | None) -> list[str]:
        if target is None:
            return [self._identity_conflict_target()]
        columns = list(target)
        if self.model_class._db_meta.has_composite_key:
            validate_conflict_target(self.model_class, columns)
        else:
            columns = list(dict.fromkeys(columns))
        return columns

    def _inserted_alias(self) -> str:
        table_columns = {
            meta.db_column
            for meta in self.model_class._db_meta.field_metadata.values()
            if is_column_field(meta)
        }
        alias = _INSERTED_ALIAS
        suffix = 0
        while alias in table_columns:
            suffix += 1
            alias = f"{_INSERTED_ALIAS}_{suffix}"
        return alias

    def on_conflict_do_nothing(
        self, *, columns: tuple[str, ...] | None = None
    ) -> InsertQuery:
        """Skip the insert when the primary key already exists."""
        clone = self._clone()
        clone._on_conflict = {
            "columns": self._conflict_columns(columns),
            "action": "nothing",
        }
        return clone

    def _get_pk_column(self) -> str | None:
        """Get the database column name for the primary key field."""
        try:
            pk_meta = _primary_key_meta(self.model_class)
            return pk_meta.db_column
        except Exception:
            return None

    @staticmethod
    def _serialize_values(
        values: dict[str, Any], columns: dict[str, str], fallback: Callable[[Any], Any]
    ) -> dict[str, Any]:
        return _serialize_column_values(values, columns, fallback)

    def to_ir(self) -> dict[str, Any]:
        """Convert to IR format."""
        model_class = self.model_class
        table_name = model_class.get_table_name()
        pk_column = self._get_pk_column()
        column_types = _build_column_types(model_class)
        bind_types = _build_bind_types(model_class)
        columns = _field_columns(model_class)
        fallback = partial(_serialize_value_for_ir, model_class=model_class)

        on_conflict = self._on_conflict
        if on_conflict is not None and "update_values" in on_conflict:
            explicit = self._serialize_values(
                on_conflict["update_values"], columns, fallback
            )
            overlap = explicit.keys() & on_conflict.get("update_columns", [])
            if overlap:
                duplicate_columns = ", ".join(sorted(overlap))
                raise ValueError(
                    f"ON CONFLICT UPDATE has multiple assignments for: {duplicate_columns}"
                )
            on_conflict = {
                **on_conflict,
                "update_values": explicit,
            }

        if self._bulk_values is not None:
            if not self._bulk_values:
                raise ValueError("Bulk INSERT requires at least one row")

            serialized_bulk = [
                self._serialize_values(row, columns, fallback)
                for row in self._bulk_values
            ]
            if on_conflict is not None:
                # The outcome flag needs full-row RETURNING, which bulk skips.
                on_conflict = {
                    key: value
                    for key, value in on_conflict.items()
                    if key != "inserted_alias"
                }

            # Bulk insert: only return PKs for efficiency
            return ir.build_insert_ir(
                table=table_name,
                bulk_values=serialized_bulk,
                column_types=column_types,
                bind_types=bind_types,
                model=_model_key(model_class),
                pk_column=pk_column,
                on_conflict=on_conflict,
            )
        else:
            if not self._values:
                raise ValueError("INSERT query requires at least one column/value pair")

            if (
                pk_column is None
                and on_conflict is not None
                and on_conflict["action"] == "select"
                and model_class._db_meta.primary_key
            ):
                # OLD.<column> distinguishes an inserted row from an existing row.
                # Every component of the physical key is non-null in an existing row.
                pk_column = model_class._db_meta.primary_key[0]

            # Fetch the complete inserted row when a returning column is available.
            return ir.build_insert_ir(
                table=table_name,
                values=self._serialize_values(self._values, columns, fallback),
                column_types=column_types,
                bind_types=bind_types,
                model=_model_key(model_class),
                pk_column=pk_column,
                returning=pk_column is not None
                or bool(model_class._db_meta.primary_key),
                on_conflict=on_conflict,
            )

    async def execute(self, client: SupportsExecute) -> dict[str, Any]:
        """Execute insert query."""
        ir = self.to_ir()
        result_bytes = await client.execute(ir)
        result: dict[str, Any] = msgpack.unpackb(result_bytes, raw=False)
        return result


__all__ = ["InsertQuery"]
