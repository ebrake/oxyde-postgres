"""Dataclasses for storing parsed model and field metadata.

This module defines the internal data structures used to store metadata
extracted from Model class definitions. These are populated by
Model._parse_field_tags() during model initialization.

Hierarchy:
    ModelMeta (table-level)
        ├── table_name: str
        ├── schema: str (PostgreSQL schema)
        ├── indexes: list[Index]
        ├── constraints: list[Check]
        ├── field_metadata: dict[str, ColumnMeta]
        └── relations: dict[str, RelationInfo]

    ColumnMeta (field-level)
        ├── name: Field name in Python
        ├── db_column: Column name in database
        ├── python_type: Python type (str, int, datetime, etc.)
        ├── nullable: bool
        ├── primary_key: bool
        ├── index/unique: bool
        ├── foreign_key: ForeignKeyInfo | None
        └── db_default: SQL DEFAULT expression

    ForeignKeyInfo (FK constraint)
        ├── target: Target model key ("module.ClassName")
        ├── column_name: Column in this table ("author_id")
        ├── target_field: Target column ("id")
        └── on_delete/on_update: CASCADE, RESTRICT, etc.

    RelationInfo (virtual relation, not stored in DB)
        ├── kind: "one_to_many" | "many_to_many"
        ├── target: Target model name
        ├── remote_field: FK field on related model
        └── through: M2M junction table

Usage:
    # Access via model's _db_meta attribute
    User._db_meta.table_name  # "users"
    User._db_meta.field_metadata["email"].unique  # True
    User._db_meta.field_metadata["author"].foreign_key.target  # "myapp.Author"
"""

from __future__ import annotations

from dataclasses import dataclass
from dataclasses import field as dataclass_field
from typing import Any

from pydantic.fields import PydanticUndefined

from oxyde.core.column_types import (
    bind_spec_for_db_type_override,
    compute_column_type,
)
from oxyde.models.decorators import Check, Index


@dataclass(slots=True)
class ForeignKeyInfo:
    """Metadata describing a foreign key relationship."""

    target: (
        str  # Target model key (e.g., "__main__.User") or table name for primitive FK
    )
    column_name: str  # Column name in this table (e.g., "author_id")
    target_field: str  # Target field name in referenced table (e.g., "id", "uuid")
    nullable: bool
    on_delete: str | None = None
    on_update: str | None = None


@dataclass(slots=True)
class ColumnMeta:
    """Metadata captured for a single model field."""

    name: str
    db_column: str
    python_type: Any
    nullable: bool
    db_type: str | None = None
    index: bool = False
    index_name: str | None = None
    index_method: str | None = None  # btree, hash, gin, gist
    unique: bool = False
    nulls_distinct: bool | None = None
    primary_key: bool = False
    comment: str | None = None
    default: Any = PydanticUndefined
    default_factory: Any | None = None
    db_default: str | None = None  # Raw SQL DEFAULT expression
    max_length: int | None = None
    max_digits: int | None = None
    decimal_places: int | None = None
    foreign_key: ForeignKeyInfo | None = None
    checks: list[str] = dataclass_field(default_factory=list)
    extra: dict[str, Any] = dataclass_field(default_factory=dict)


@dataclass(slots=True)
class RelationInfo:
    """Metadata describing a relationship between models."""

    name: str
    kind: str  # one_to_many, many_to_many
    target: str
    remote_field: str | None = None
    through: str | None = None
    back_populates: str | None = None


@dataclass(frozen=True, slots=True)
class Hypertable:
    """Partition a table by range on a stored model field using TimescaleDB."""

    time_column: str
    primary_key: tuple[str, ...] | list[str] | None = None
    migrate_data: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.time_column, str) or not self.time_column:
            raise ValueError("Hypertable.time_column must name a stored field")
        if not isinstance(self.migrate_data, bool):
            raise TypeError("Hypertable.migrate_data must be a boolean")
        if self.primary_key is not None:
            if not isinstance(self.primary_key, (list, tuple)) or not all(
                isinstance(name, str) for name in self.primary_key
            ):
                raise TypeError(
                    "Hypertable.primary_key must be a tuple or list of field names"
                )
            if not self.primary_key:
                raise ValueError(
                    "Hypertable.primary_key must contain at least one field name"
                )
            if len(set(self.primary_key)) != len(self.primary_key):
                raise ValueError(
                    "Hypertable.primary_key cannot contain duplicate field names"
                )
            object.__setattr__(self, "primary_key", tuple(self.primary_key))


@dataclass(slots=True)
class ModelMeta:
    """Container for model metadata."""

    table_name: str | None = None
    schema: str | None = None
    comment: str | None = None
    indexes: list[Index] = dataclass_field(default_factory=list)
    unique_together: list[tuple[str, ...]] = dataclass_field(default_factory=list)
    constraints: list[Check] = dataclass_field(default_factory=list)
    extensions: tuple[str, ...] = ()
    field_metadata: dict[str, ColumnMeta] = dataclass_field(default_factory=dict)
    # field_name → db_column, only where they differ (any field, virtual too)
    column_map: dict[str, str] = dataclass_field(default_factory=dict)
    # Both field names index the same (relation, column, target field) tuple.
    fk_links: dict[str, tuple[str, str, str]] = dataclass_field(default_factory=dict)
    virtual_fields: frozenset[str] = frozenset()
    relations: dict[str, RelationInfo] = dataclass_field(default_factory=dict)
    extra: dict[str, Any] = dataclass_field(default_factory=dict)
    hypertable: Hypertable | None = None
    hypertable_column: str | None = None
    primary_key_fields: tuple[str, ...] | None = None
    primary_key: tuple[str, ...] | None = None
    _model: Any = dataclass_field(default=None, repr=False, compare=False)
    _key_descriptor: Any = dataclass_field(default=None, repr=False, compare=False)

    @property
    def has_composite_key(self) -> bool:
        return self.primary_key is not None and len(self.primary_key) > 1

    @property
    def key_descriptor(self) -> Any:
        if self._key_descriptor is None:
            import json

            from oxyde.core import ModelKeys
            from oxyde.migrations.extract import _extract_index_keys

            columns = [
                (f.db_column, f.primary_key, f.unique)
                for f in self.field_metadata.values()
                if is_column_field(f)
            ]
            indexes = [
                {
                    "name": index.name or "",
                    "fields": _extract_index_keys(
                        index, self._model, self.column_types or {}
                    ),
                    "unique": index.unique,
                    "where": index.where,
                }
                for index in self.indexes
                if index.unique
            ]
            self._key_descriptor = ModelKeys(
                self._model.__qualname__, columns, json.dumps(indexes), self.primary_key
            )
        return self._key_descriptor

    @property
    def unique_key_sets(self) -> frozenset[frozenset[str]]:
        return frozenset(frozenset(key) for key in self.key_descriptor.columns())

    # Cached IR type hints for Rust decoding (computed at finalization)
    column_types: dict[str, dict] | None = None
    text_columns: frozenset[str] = frozenset()
    model_wire_columns: frozenset[str] = frozenset()
    # Column db_type overrides for PostgreSQL array casts and JSON lookups
    column_db_types: dict[str, str] | None = None
    # Binding-only specs for columns whose db_type has no column spec (never
    # used for decoding results); see bind_spec_for_db_type_override
    bind_types: dict[str, dict] | None = None
    # Reverse mapping: db_column → field_name (only where they differ)
    reverse_column_map: dict[str, str] = dataclass_field(default_factory=dict)
    # Primary key field name and db column (cached at finalization)
    pk_field: str | None = None
    pk_column: str | None = None


def is_column_field(meta: ColumnMeta) -> bool:
    """Whether a field is backed by its own column.

    Virtual relation fields (reverse FK, m2m) and FK model fields
    (author: Author) are not columns; the synthetic FK field (author_id) is.
    """
    return not (
        meta.extra.get("reverse_fk")
        or meta.extra.get("m2m")
        or meta.foreign_key is not None
    )


def validate_conflict_target(model: Any, columns: list[str]) -> None:
    """Validate physical target columns against model-declared unique keys."""
    model._db_meta.key_descriptor.validate_conflict_target(columns)


def db_column_for(model_class: Any, name: str) -> str:
    """Database column of a model field; unknown names pass through unchanged
    (so ``F("db_col")`` and raw column names keep working)."""
    meta = model_class._db_meta.field_metadata.get(name)
    return meta.db_column if meta is not None else name


def bind_type_for_meta(meta: ColumnMeta) -> dict[str, Any] | None:
    """Binding-only ColumnTypeSpec dict of a field's column, or None (see
    ``bind_spec_for_db_type_override``)."""
    if not is_column_field(meta):
        return None
    return bind_spec_for_db_type_override(
        meta.python_type,
        meta.db_type,
        max_length=meta.max_length,
        max_digits=meta.max_digits,
        decimal_places=meta.decimal_places,
    )


def column_type_for_meta(meta: ColumnMeta) -> dict[str, Any] | None:
    """ColumnTypeSpec dict of a field's column, or None when it has none
    (see ``is_column_field``)."""
    if not is_column_field(meta):
        return None
    return compute_column_type(
        meta.python_type,
        meta.db_type,
        max_length=meta.max_length,
        max_digits=meta.max_digits,
        decimal_places=meta.decimal_places,
    )


class RelationDescriptorBase:
    """Marker base class for relation descriptors."""

    _is_relation_descriptor = True


__all__ = [
    "ForeignKeyInfo",
    "ColumnMeta",
    "RelationInfo",
    "ModelMeta",
    "RelationDescriptorBase",
    "bind_type_for_meta",
    "column_type_for_meta",
    "db_column_for",
    "is_column_field",
]
