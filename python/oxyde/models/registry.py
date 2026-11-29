"""Global registry of Model table classes.

This module maintains a global dict mapping model keys to model classes.
Models are auto-registered when defined with Meta.is_table = True.

Model Key Format:
    "{module}.{qualname}" e.g., "myapp.models.User"

This ensures unique identification even for models with same class names
in different modules.

Functions:
    register_table(model, overwrite=False):
        Add model to registry. Raises ValueError if already registered
        and overwrite=False.

    unregister_table(model):
        Remove model from registry (no-op if not registered).

    registered_tables() -> dict[str, type[Model]]:
        Return copy of registry.

    iter_tables() -> tuple[type[Model], ...]:
        Return tuple of registered model classes.

    clear_registry():
        Remove all models (used in tests for cleanup).

    finalize_pending():
        Finalize all pending models: FK resolve + metadata parse + PK cache.

    assert_no_pending_models():
        Fail-fast check that all models are finalized.

Auto-Registration:
    Models with Meta.is_table = True are automatically registered in
    OxydeModelMeta.__new__() after Pydantic has created the model's fields.

    class User(Model):
        class Meta:
            is_table = True  # Auto-registers as "myapp.models.User"

Migration Integration:
    The migration system uses registered_tables() to discover models
    and generate schema diffs.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from oxyde.models.base import Model

_TABLES: dict[str, type[Model]] = {}
_PENDING_MODELS: set[type[Model]] = set()


def _model_key(model: type[Model]) -> str:
    return f"{model.__module__}.{model.__qualname__}"


def _finalize_model(model: type[Model]) -> bool:
    """Try to fully finalize a single model: FK resolve → parse → column_types → PK cache.

    Returns True if model is fully finalized, False if it should be retried later.
    """
    # Step 1: Resolve FK fields if needed
    pending_fk = getattr(model, "__pending_fk_fields__", [])
    if pending_fk:
        fk_resolved = getattr(model, "__fk_fields_resolved__", False)
        if not fk_resolved:
            model.__fk_fields_resolved__ = False
            model._resolve_fk_fields()
            if not getattr(model, "__fk_fields_resolved__", False):
                return False

    # Step 2: Parse field tags → field_metadata
    if not model._db_meta.field_metadata:
        try:
            model._parse_field_tags()
        except NameError:
            return False

    # Step 3: Compute column_types for IR
    if model._db_meta.column_types is None:
        model._compute_column_types()

    # Step 4: Cache PK field
    if model._db_meta.pk_field is None:
        for field_name, field_meta in model._db_meta.field_metadata.items():
            if field_meta.primary_key:
                model._db_meta.pk_field = field_name
                model._db_meta.pk_column = field_meta.db_column
                break

    meta = model._db_meta
    meta._model = model
    if meta.primary_key_fields is not None or meta.hypertable is not None:
        from oxyde.models.metadata import is_column_field

        def column(name: str, option: str) -> str:
            field = meta.field_metadata.get(name)
            if field is None or not is_column_field(field):
                raise ValueError(
                    f"{model.__qualname__}.Meta.{option}: {name!r} is not a stored model field"
                )
            return field.db_column

        if meta.primary_key_fields is not None:
            meta.primary_key = tuple(
                column(n, "primary_key") for n in meta.primary_key_fields
            )
            _ = meta.key_descriptor
        if meta.hypertable is not None:
            from oxyde.migrations.extract import _extract_models_schema

            declaration = meta.hypertable
            if declaration.primary_key is not None and meta.primary_key != tuple(
                column(n, "hypertable") for n in declaration.primary_key
            ):
                raise ValueError(
                    f"{model.__qualname__}: conflicting primary_key declarations"
                )
            meta.hypertable_column = column(declaration.time_column, "hypertable")
            _extract_models_schema((model,), "postgres", emit_warnings=False)

    return True


def finalize_pending() -> None:
    """Finalize all pending models: FK resolve + metadata parse + PK cache.

    Called from OxydeModelMeta.__new__ after Pydantic completes model creation.
    Models that can't be finalized (forward refs not yet available) stay in
    _PENDING_MODELS and are retried on next class definition.
    """
    error = None
    while _PENDING_MODELS:
        finalized = False
        for model in list(_PENDING_MODELS):
            try:
                if _finalize_model(model):
                    _PENDING_MODELS.discard(model)
                    finalized = True
            except (ValueError, TypeError, RuntimeError) as exc:
                unregister_table(model)
                if error is None:
                    error = exc
                else:
                    error.add_note(f"{_model_key(model)} was unregistered: {exc}")
        if not finalized:
            break
    if error is not None:
        raise error


def register_table(model: type[Model], *, overwrite: bool = False) -> None:
    """Register an ORM model that represents a database table.

    All table models are added to _PENDING_MODELS for finalization.
    Finalization is triggered from OxydeModelMeta.__new__ after Pydantic completes.
    """
    key = _model_key(model)
    existing = _TABLES.get(key)
    if existing is model:
        return
    if existing is not None:
        if not overwrite:
            raise ValueError(f"Table '{key}' is already registered")
        _PENDING_MODELS.discard(existing)
    _TABLES[key] = model
    _PENDING_MODELS.add(model)


def unregister_table(model: type[Model]) -> None:
    """Remove a model from the registry if present."""
    _TABLES.pop(_model_key(model), None)
    _PENDING_MODELS.discard(model)


def registered_tables() -> dict[str, type[Model]]:
    """Return a copy of the registered table mapping."""
    return dict(_TABLES)


def iter_tables() -> tuple[type[Model], ...]:
    """Return tuple of registered model classes."""
    return tuple(_TABLES.values())


def clear_registry() -> None:
    """Reset the registry (intended for tests)."""
    _TABLES.clear()
    _PENDING_MODELS.clear()


def assert_no_pending_models() -> None:
    """Verify all models are finalized. Call at startup after all imports.

    Raises RuntimeError if any models are still pending finalization.
    """
    if _PENDING_MODELS:
        names = ", ".join(m.__name__ for m in _PENDING_MODELS)
        raise RuntimeError(f"Models not finalized (unresolved forward refs?): {names}")


__all__ = [
    "register_table",
    "unregister_table",
    "registered_tables",
    "iter_tables",
    "clear_registry",
    "finalize_pending",
    "assert_no_pending_models",
]
