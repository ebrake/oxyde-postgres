"""Execution mixin for query building.

Provides fetch_models(), fetch_all(), fetch_one() and other execution methods.
JOIN fields (author__id, author__name) are handled via extra="ignore" in
Model.model_config - no sanitization needed.
"""

from __future__ import annotations

from collections.abc import Coroutine, Iterable, Mapping, Sequence
from functools import cache
from typing import TYPE_CHECKING, Any, Generic, Self, TypeVar
from uuid import UUID

from pydantic import AliasChoices, AliasPath, TypeAdapter

from oxyde._msgpack import msgpack
from oxyde.core import ir
from oxyde.exceptions import FieldLookupError, MultipleObjectsReturned, NotFoundError
from oxyde.models.db_schema import _validate_db_row, _validate_db_rows
from oxyde.models.registry import registered_tables
from oxyde.models.utils import _AggregateFieldsSet, _LoadedFieldsSet, _unwrap_optional
from oxyde.queries._result_set import (
    MsgpackResultSet,
    RelationResult,
    ResultSet,
    _supports_execute_rows,
    fetch_result,
)
from oxyde.queries.base import (
    SupportsExecute,
    _collect_model_columns,
    _primary_key_meta,
    _resolve_execution_client,
    _resolve_registered_model,
)
from oxyde.queries.expressions import _is_scalar_annotation
from oxyde.queries.joins import _JoinDescriptor

if TYPE_CHECKING:
    from oxyde.models.base import Model


TModel = TypeVar("TModel", bound="Model")


@cache
def _link_adapter(source: Any, target: Any) -> TypeAdapter:
    return TypeAdapter(list[tuple[source, target]])


def _plain_link_adapter(
    through: type[Model], source: str, target: str, client: SupportsExecute
) -> TypeAdapter | None:
    """Recognize a plain pair of stored keys and an optional integer primary key.

    Application-defined hydration stays on the model path. For older clients
    the adapter also converts wire values (e.g. UUID strings) before grouping.
    """
    from oxyde.models.base import Model

    meta = through._db_meta
    relations = {meta.fk_links[col][0] for col in (source, target)}
    fields = through.model_fields
    expected = relations | {source, target}
    if meta.pk_field:
        expected.add(meta.pk_field)
        if meta.field_metadata[meta.pk_field].python_type is not int:
            return None
    if (
        through.__bases__ != (Model,)
        or fields.keys() != expected
        or through.model_config != Model.model_config
        or through.__pydantic_decorators__ != Model.__pydantic_decorators__
        or through.__pydantic_custom_init__
        or through.__pydantic_post_init__
        or any(
            name in vars(through)
            for name in (
                "__new__",
                "__getattribute__",
                "__getattr__",
                "__get_pydantic_core_schema__",
            )
        )
    ):
        return None
    for name, field in fields.items():
        if field.validation_alias is not None:
            link = meta.fk_links.get(name)
            if (
                link is None
                or name != link[1]
                or field.validation_alias
                != AliasChoices(name, AliasPath(link[0], link[2]))
            ):
                return None
        if (
            field.metadata
            or field.alias
            or field.default_factory
            or (not field.is_required() and field.default is not None)
        ):
            return None
    if not _supports_execute_rows(client) and not any(
        fields[name].is_required() for name in relations
    ):
        return None
    types: tuple[Any, Any] = (fields[source].annotation, fields[target].annotation)
    if any(_unwrap_optional(t)[0] not in (int, str, UUID) for t in types):
        return None
    return _link_adapter(*types)


def _remap_columns(columns: list[str], model_class: type[Model]) -> list[str]:
    """Remap db_column names to field names using cached reverse_column_map."""
    rmap = model_class._db_meta.reverse_column_map
    if not rmap:
        return columns
    return [rmap.get(c, c) for c in columns]


def _merge_relation_columns(
    rows: list[dict[str, Any]], result: ResultSet, prefixes: list[str]
) -> None:
    """Flatten deduplicated relations into projected dictionaries."""
    for prefix in prefixes:
        relation = result.relation(prefix)
        if relation is None:
            continue
        columns, related_rows, refs = relation
        keys = [f"{prefix}__{column}" for column in columns]
        missing = dict.fromkeys(keys)
        for row, ref in zip(rows, refs):
            if ref is None:
                row.update(missing)
            else:
                related = related_rows[ref]
                row.update(zip(keys, (related.get(column) for column in columns)))


class ExecutionMixin(Generic[TModel]):
    """Mixin providing query execution capabilities."""

    # These attributes are defined in the base Query class
    model_class: type[TModel]
    _result_mode: str | None
    _values_flat: bool
    _selected_fields: list[str] | None
    _join_specs: list[_JoinDescriptor]
    _prefetch_paths: list[str]
    _limit_value: int | None
    _offset_value: int | None
    _order_by_fields: list[tuple[str, str]]
    _group_by_fields: list[str]
    _annotations: dict[str, Any]
    _exists: bool

    def _clone(self) -> Self:
        """Must be implemented by the main Query class."""
        raise NotImplementedError

    def to_ir(self) -> dict[str, Any]:
        """Must be implemented by the main Query class."""
        raise NotImplementedError

    def _build_ir(
        self,
        *,
        for_models: bool,
        append_pk: bool | None = None,
        project_joins: bool | None = None,
        union_join_paths: tuple[str, ...] | None = None,
        result_kinds: bool | None = None,
    ) -> dict[str, Any]:
        """Must be implemented by the main Query class."""
        raise NotImplementedError

    def _has_aggregate_annotations(self) -> bool:
        """Must be implemented by the main Query class."""
        raise NotImplementedError

    def _is_grouped(self) -> bool:
        """Must be implemented by the main Query class."""
        raise NotImplementedError

    def _union_projects_joins(
        self, for_models: bool, *, append_pk: bool = False
    ) -> bool:
        """Must be implemented by the main Query class."""
        raise NotImplementedError

    def _planned_join_specs(
        self, paths: tuple[str, ...] | None = None
    ) -> dict[str, _JoinDescriptor]:
        """Must be implemented by the main Query class."""
        raise NotImplementedError

    def _grouped_labels(
        self, join_specs: dict[str, _JoinDescriptor]
    ) -> tuple[dict[str, str], dict[str, str]]:
        """Must be implemented by the main Query class."""
        raise NotImplementedError

    def _result_columns(self, columns: list[str]) -> list[str]:
        """Restore requested field names from SQL result column labels."""
        if self._is_grouped():
            _, restored = self._grouped_labels(self._planned_join_specs())
            return [restored.get(column, column) for column in columns]
        return _remap_columns(columns, self.model_class)

    def limit(self, value: int) -> Self:
        """Must be implemented by PaginationMixin."""
        raise NotImplementedError

    def _build_filter_tree(self) -> ir.FilterNode | None:
        """Must be implemented by FilteringMixin."""
        raise NotImplementedError

    def _check_flat_relation_columns(self) -> None:
        if self._is_grouped() or not self._union_projects_joins(for_models=False):
            return
        join_specs = self._planned_join_specs()
        if not join_specs:
            return

        seen: dict[str, str | None] = {
            field: None for field, _ in _collect_model_columns(self.model_class)
        }
        # The default flat projection emits every scalar annotation.
        seen.update({alias: f"annotation {alias!r}" for alias in self._annotations})
        for join in join_specs.values():
            for field, _ in join.columns:
                label = f"{join.result_prefix}__{field}"
                source = f"join {join.path!r} field {field!r}"
                if label not in seen:
                    seen[label] = source
                    continue
                previous = seen[label]
                if previous is None:
                    raise ValueError(
                        f"Base field {label!r} collides with a column from join "
                        f"{join.path!r}. Use .all() or fetch_models() to keep "
                        "them separate, or use values() with explicit fields."
                    )
                raise ValueError(
                    f"Flat result column {label!r} collides between {previous} "
                    f"and {source}. Use values() with explicit fields."
                )

    async def fetch_all(self, client: SupportsExecute) -> list[Any]:
        """Execute query and return typed rows in the selected result mode."""
        return await self._fetch_projected(
            client, list_mode=self._result_mode == "list"
        )

    async def _fetch_by_mode(self, client: SupportsExecute) -> list[Any]:
        """Fetch results honoring the values()/values_list() result mode.

        Single-row terminals (first/last/get) share this so a query in dict or
        list mode yields the same row shape as ``all()`` would.
        """
        if self._result_mode in {"dict", "list"}:
            return await self.fetch_all(client)
        return await self.fetch_models(client)

    async def fetch_one(self, client: SupportsExecute) -> Any:
        """Return the first row as a dict, tuple, or bare value in flat list mode.

        An empty result returns None.
        """
        query = self.limit(1)
        results = await query.fetch_all(client)
        return results[0] if results else None

    async def fetch_msgpack(self, client: SupportsExecute) -> bytes:
        """Execute query and return raw MessagePack bytes."""
        query_ir = self._build_ir(for_models=False)
        return await client.execute(query_ir)

    async def fetch_rows(self, client: SupportsExecute) -> list[dict[str, Any]]:
        """Execute query and return typed rows as dictionaries."""
        return await self._fetch_projected(client, list_mode=False)

    async def _fetch_projected(
        self, client: SupportsExecute, *, list_mode: bool
    ) -> list[Any]:
        self._check_flat_relation_columns()
        result = await fetch_result(
            client, self._build_ir(for_models=False, result_kinds=True)
        )
        if not result:
            return []
        prefixes = result.relation_prefixes if self._selected_fields is None else []
        columns = self._result_columns(result.columns)
        legacy = isinstance(result, MsgpackResultSet) and result.legacy_rows is not None
        if list_mode and not prefixes and not legacy:
            # Duplicate labels take the last value and keep the original position.
            by_name = {column: index for index, column in enumerate(columns)}
            indices = [
                by_name.get(field) for field in (self._selected_fields or by_name)
            ]
            if self._values_flat:
                if len(indices) != 1:
                    raise ValueError(
                        "values_list(flat=True) requires exactly one field"
                    )
                index = indices[0]
                return (
                    result.column(index) if index is not None else [None] * len(result)
                )
            return result.tuples(indices)

        rows = result.dicts(columns)
        _merge_relation_columns(rows, result, prefixes)
        if not list_mode or not rows:
            return rows
        fields = self._selected_fields or list(rows[0])
        if self._values_flat:
            if len(fields) != 1:
                raise ValueError("values_list(flat=True) requires exactly one field")
            return [row.get(fields[0]) for row in rows]
        return [tuple(row.get(field) for field in fields) for row in rows]

    async def fetch_models(self, client: SupportsExecute) -> list[TModel]:
        """Execute query and hydrate models and their deduplicated joins."""
        if any(_is_scalar_annotation(obj) for obj in self._annotations.values()):
            raise TypeError(
                "Scalar expression annotations (Coalesce, Greatest, Value, F) "
                "cannot be hydrated into model instances. Use .values() or "
                ".values_list() instead. "
                "Example: .annotate(x=Coalesce('a', 0)).values('id', 'x').all()"
            )
        if self._group_by_fields:
            raise TypeError(
                "group_by() returns partial rows that cannot be hydrated "
                "into model instances. Use .values() or .fetch_all() instead. "
                "Example: .group_by('field').values().all()"
            )

        model_class = self.model_class
        join_specs = self._planned_join_specs()

        result = await fetch_result(
            client, self._build_ir(for_models=True, result_kinds=True)
        )
        columns = _remap_columns(result.columns, model_class)
        rows = result.dicts(columns)
        legacy = isinstance(result, MsgpackResultSet) and result.legacy_rows is not None
        relations = {
            spec.result_prefix: result.relation(spec.result_prefix)
            for spec in join_specs.values()
        }
        del result

        loaded_fields: list[_LoadedFieldsSet] | None = None
        has_aggregates = self._has_aggregate_annotations()
        if self._selected_fields is not None:
            # Capture the projection before validators can assign other fields.
            fields_set_type = (
                _AggregateFieldsSet if has_aggregates else _LoadedFieldsSet
            )
            model_fields = model_class.model_fields.keys()
            if legacy:
                loaded_fields = [
                    fields_set_type(model_fields & row.keys()) for row in rows
                ]
            else:
                loaded = model_fields & columns
                loaded_fields = [fields_set_type(loaded) for _ in rows]

        if loaded_fields is not None or has_aggregates:
            models, built_by_id = _validate_db_rows(model_class, rows, owned=True)
        else:
            models = _validate_db_rows(model_class, rows)
            built_by_id = None
        del rows
        if loaded_fields is not None:
            for model, loaded_set in zip(models, loaded_fields):
                if built_by_id is None or id(model) in built_by_id:
                    object.__setattr__(model, "__pydantic_fields_set__", loaded_set)
        elif has_aggregates:
            for model in models:
                if built_by_id is None or id(model) in built_by_id:
                    object.__setattr__(
                        model,
                        "__pydantic_fields_set__",
                        _AggregateFieldsSet(model.model_fields_set),
                    )

        if relations:
            self._hydrate_from_dedup(models, relations, list(join_specs.values()))
        del relations
        if self._prefetch_paths:
            await self._run_prefetch(models, client)
        return models

    def all(
        self,
        *,
        using: str | None = None,
        client: SupportsExecute | None = None,
    ) -> Coroutine[Any, Any, list[TModel]]:
        """Execute query and return results as Pydantic models.

        Args:
            using: Name of connection from registry
            client: Explicit client for execution

        Returns:
            list[Model] - Pydantic model instances
        """
        return self._execute(using=using, client=client)

    async def first(
        self,
        *,
        using: str | None = None,
        client: SupportsExecute | None = None,
    ) -> TModel | None:
        """
        Return the first result or None.

        Applies LIMIT 1 and returns a single row in the query's result mode:
        a model instance by default, a dict after values(), a tuple (or bare
        value with flat=True) after values_list().

        Returns:
            Single result or None if no results

        Examples:
            user = await User.objects.filter(is_active=True).first()
        """
        exec_client = await _resolve_execution_client(using, client)
        query = self.limit(1)
        results = await query._fetch_by_mode(exec_client)
        return results[0] if results else None

    async def last(
        self,
        *,
        using: str | None = None,
        client: SupportsExecute | None = None,
    ) -> TModel | None:
        """
        Return the last result or None.

        Reverses the current ordering (or orders by PK desc) and returns one
        result in the query's result mode (model / dict / tuple — see first()).

        Returns:
            Single result or None if no results

        Examples:
            user = await User.objects.order_by("created_at").last()
        """
        exec_client = await _resolve_execution_client(using, client)
        query = self._clone()

        # Reverse existing order or default to -pk
        if query._order_by_fields:
            reversed_order = []
            for field, direction in query._order_by_fields:
                new_dir = "DESC" if direction == "ASC" else "ASC"
                reversed_order.append((field, new_dir))
            query._order_by_fields = reversed_order
        else:
            # No ordering specified - use primary key descending
            pk_meta = _primary_key_meta(self.model_class)
            if pk_meta:
                query._order_by_fields = [(pk_meta.name, "DESC")]

        query = query.limit(1)
        results = await query._fetch_by_mode(exec_client)
        return results[0] if results else None

    async def exists(
        self,
        *,
        using: str | None = None,
        client: SupportsExecute | None = None,
    ) -> bool:
        """
        Check if any records match the query.

        Returns:
            bool: True if at least one record exists

        Examples:
            await User.objects.filter(age__gte=18).exists()
        """
        exec_client = await _resolve_execution_client(using, client)

        # Clone query with exists flag goes through to_ir() so col_types
        # and all other IR fields are included automatically.
        clone = self._clone()
        clone._exists = True
        clone._limit_value = 1
        query_ir = clone.to_ir()

        result_bytes = await exec_client.execute(query_ir)
        result = msgpack.unpackb(result_bytes, raw=False)

        # Handle columnar format: (columns, rows)
        if isinstance(result, (list, tuple)) and len(result) == 2:
            first, second = result
            if isinstance(first, list) and all(isinstance(c, str) for c in first):
                # Columnar format
                rows = second
                if rows:
                    return bool(rows[0][0]) if rows[0] else False
                return False

        # Result is [{exists: true/false}] or [[true/false]]
        if isinstance(result, list) and len(result) > 0:
            row = result[0]
            if isinstance(row, dict):
                # Get first value from dict
                return bool(next(iter(row.values()), False))
            if isinstance(row, (list, tuple)):
                return bool(row[0]) if row else False
            return bool(row)
        return False

    async def get(
        self,
        *,
        using: str | None = None,
        client: SupportsExecute | None = None,
    ) -> TModel:
        """
        Return exactly one result matching the query.

        Raises NotFoundError if no match, MultipleObjectsReturned if more than
        one. The result comes back in the query's result mode (model / dict /
        tuple — see first()).

        Returns:
            Single result

        Examples:
            user = await User.objects.filter(id=1).get()
        """
        exec_client = await _resolve_execution_client(using, client)
        query = self.limit(2)
        results = await query._fetch_by_mode(exec_client)
        if not results:
            raise NotFoundError(f"{self.model_class.__name__} matching query not found")
        if len(results) > 1:
            raise MultipleObjectsReturned(
                f"Query for {self.model_class.__name__} returned multiple objects"
            )
        result: TModel = results[0]
        return result

    async def get_or_none(
        self,
        *,
        using: str | None = None,
        client: SupportsExecute | None = None,
    ) -> TModel | None:
        """
        Return one result or None if not found.

        Raises MultipleObjectsReturned if more than one match. The result
        comes back in the query's result mode (model / dict / tuple — see
        first()).

        Returns:
            Single result or None

        Examples:
            user = await User.objects.filter(email="test@example.com").get_or_none()
        """
        try:
            return await self.get(using=using, client=client)
        except NotFoundError:
            return None

    def _execute(
        self,
        *,
        using: str | None,
        client: SupportsExecute | None,
    ) -> Coroutine[Any, Any, Any]:
        """Internal execution dispatcher.

        The payload type depends on the result mode (models / dicts / tuples /
        raw msgpack); public terminals narrow it in their own signatures.
        """

        async def runner() -> bytes | list[Any]:
            exec_client = await _resolve_execution_client(using, client)
            if self._result_mode == "msgpack":
                return await self.fetch_msgpack(exec_client)
            if self._result_mode in {"dict", "list"}:
                return await self.fetch_all(exec_client)
            return await self.fetch_models(exec_client)

        return runner()

    # --- Join hydration methods ---

    def _hydrate_from_dedup(
        self,
        models: Sequence[Model],
        relations: Mapping[str, RelationResult | None],
        join_specs: Sequence[_JoinDescriptor],
    ) -> None:
        """Hydrate each unique joined row once, then attach it by index."""
        if not models or not join_specs:
            return

        # Parents must be attached before children.
        for spec in sorted(join_specs, key=lambda spec: spec.path.count("__")):
            relation = relations[spec.result_prefix]
            if relation is None:
                continue
            _, rows, refs = relation
            instances = [_validate_db_row(spec.target_model, row) for row in rows]
            for model, ref in zip(models, refs):
                parent = self._resolve_join_parent(model, spec.parent_path)
                if parent is None:
                    continue
                # JOINs populate the relation without assigning its FK column.
                parent.__dict__[spec.attr_name] = (
                    instances[ref] if ref is not None else None
                )
                parent.__pydantic_fields_set__.add(spec.attr_name)

    def _resolve_join_parent(
        self,
        model: Model,
        parent_path: str | None,
    ) -> Model | None:
        """Resolve parent model for nested join."""
        if not parent_path:
            return model
        current: Any = model
        for segment in parent_path.split("__"):
            current = getattr(current, segment, None)
            if current is None:
                return None
        parent: Model = current
        return parent

    # --- Prefetch methods ---

    async def _run_prefetch(
        self,
        parents: Sequence[Model],
        client: SupportsExecute,
    ) -> None:
        """Run prefetch for all specified paths."""
        for path in self._prefetch_paths:
            segments = path.split("__")
            await self._prefetch_path(parents, client, segments, self.model_class)

    async def _prefetch_path(
        self,
        parents: Sequence[Model],
        client: SupportsExecute,
        segments: list[str],
        current_model: type[Model],
    ) -> None:
        """Prefetch a single relation path."""
        if not parents:
            return
        relation_name = segments[0]
        relation = current_model._db_meta.relations.get(relation_name)
        if relation is None:
            raise FieldLookupError(
                f"{current_model.__name__} has no relation '{relation_name}'"
            )

        # Handle many_to_many separately
        if relation.kind == "many_to_many":
            await self._prefetch_m2m(
                parents, client, relation, current_model, relation_name
            )
            # Handle nested prefetch for M2M
            if len(segments) > 1:
                target_model = _resolve_registered_model(relation.target)
                all_targets: list[Model] = []
                for parent in parents:
                    targets = getattr(parent, relation_name, [])
                    all_targets.extend(targets)
                if all_targets:
                    await self._prefetch_path(
                        all_targets, client, segments[1:], target_model
                    )
            return

        # one_to_many handling
        if relation.kind != "one_to_many":
            raise FieldLookupError(
                f"prefetch('{relation_name}') supports one-to-many and many-to-many only"
            )
        if relation.remote_field is None:
            raise FieldLookupError(
                f"Relation '{relation_name}' is missing a remote_field definition"
            )
        target_model = _resolve_registered_model(relation.target)
        parent_pk = _primary_key_meta(current_model)
        parent_ids = [
            getattr(parent, parent_pk.name)
            for parent in parents
            if getattr(parent, parent_pk.name, None) is not None
        ]
        unique_ids: list[Any] = []
        seen: set[Any] = set()
        for value in parent_ids:
            if value not in seen:
                seen.add(value)
                unique_ids.append(value)

        grouped: dict[Any, list[Model]] = {}
        if unique_ids:
            # Determine FK column: if remote_field is a virtual FK, use its db_column
            fk_meta = target_model._db_meta.field_metadata.get(relation.remote_field)
            if fk_meta and fk_meta.foreign_key:
                fk_column = fk_meta.db_column  # e.g., "post_id"
            else:
                fk_column = relation.remote_field  # fallback for explicit columns

            # Use Manager.filter() with __in lookup
            filter_kwargs = {f"{fk_column}__in": unique_ids}
            children: list[Model] = await target_model.objects.filter(
                **filter_kwargs
            ).all(client=client)
            for child in children:
                key = getattr(child, fk_column, None)
                if key is None:
                    continue
                grouped.setdefault(key, []).append(child)

        descriptor = getattr(current_model, relation_name, None)

        for parent in parents:
            parent_id = getattr(parent, parent_pk.name, None)
            values = grouped.get(parent_id, [])
            if descriptor is not None and hasattr(descriptor, "__set__"):
                descriptor.__set__(parent, list(values))
            else:
                parent.__dict__[relation_name] = list(values)

        if len(segments) > 1:
            nested_children: list[Model] = [
                child for collection in grouped.values() for child in collection
            ]
            if nested_children:
                await self._prefetch_path(
                    nested_children,
                    client,
                    segments[1:],
                    target_model,
                )

    async def _prefetch_m2m(
        self,
        parents: Sequence[Model],
        client: SupportsExecute,
        relation: Any,  # RelationInfo
        source_model: type[Model],
        relation_name: str,
    ) -> None:
        """Prefetch many-to-many relation."""
        if not parents or not relation.through:
            return

        # Find through model in registry
        through_model: type[Model] | None = None
        tables = registered_tables()
        for key, model in tables.items():
            if (
                key.endswith(f".{relation.through}")
                or model.__name__ == relation.through
            ):
                through_model = model
                break

        if through_model is None:
            raise FieldLookupError(
                f"Through model '{relation.through}' not found in registry"
            )

        target_model = _resolve_registered_model(relation.target)

        # Find FK fields in through model
        source_fk_column: str | None = None
        target_fk_column: str | None = None
        source_key = f".{source_model.__name__}"
        target_key = f".{target_model.__name__}"

        for meta in through_model._db_meta.field_metadata.values():
            if meta.foreign_key:
                if meta.foreign_key.target.endswith(source_key):
                    source_fk_column = meta.foreign_key.column_name
                elif meta.foreign_key.target.endswith(target_key):
                    target_fk_column = meta.foreign_key.column_name

        if source_fk_column is None or target_fk_column is None:
            raise FieldLookupError(
                f"Through model '{relation.through}' must have FK fields "
                f"to both '{source_model.__name__}' and '{target_model.__name__}'"
            )

        # Collect parent IDs
        parent_pk = _primary_key_meta(source_model)
        parent_ids = [
            getattr(parent, parent_pk.name)
            for parent in parents
            if getattr(parent, parent_pk.name, None) is not None
        ]
        if not parent_ids:
            return

        # Deduplicate
        unique_ids: list[Any] = []
        seen: set[Any] = set()
        for value in parent_ids:
            if value not in seen:
                seen.add(value)
                unique_ids.append(value)

        # Query through table for links
        # Use synthetic FK column names (e.g., "post_id", "tag_id") not relation names
        filter_kwargs = {f"{source_fk_column}__in": unique_ids}
        link_query = through_model.objects.filter(**filter_kwargs)
        adapter = _plain_link_adapter(
            through_model, source_fk_column, target_fk_column, client
        )
        pairs: Iterable[tuple[Any, Any]]
        if adapter is None:
            links = await link_query.all(client=client)
            target_keys = (getattr(link, target_fk_column, None) for link in links)
            # Read the hydrated links again during grouping, after the target query.
            pairs = (
                (
                    getattr(link, source_fk_column, None),
                    getattr(link, target_fk_column, None),
                )
                for link in links
            )
        else:
            projected = await link_query.values_list(
                source_fk_column, target_fk_column
            ).all(client=client)
            pairs = adapter.validate_python(projected)
            target_keys = (target_id for _, target_id in pairs)

        target_ids = list(dict.fromkeys(key for key in target_keys if key is not None))

        # Query target model
        target_pk = _primary_key_meta(target_model)
        targets_by_pk: dict[Any, Model] = {}
        if target_ids:
            filter_kwargs = {f"{target_pk.name}__in": target_ids}
            targets: list[Model] = await target_model.objects.filter(
                **filter_kwargs
            ).all(client=client)
            for target in targets:
                pk_val = getattr(target, target_pk.name)
                targets_by_pk[pk_val] = target

        # Group targets by source ID using FK column names
        grouped: dict[Any, list[Model]] = {}
        for source_id, target_id in pairs:
            if source_id is not None and target_id in targets_by_pk:
                grouped.setdefault(source_id, []).append(targets_by_pk[target_id])

        # Assign to parents
        descriptor = getattr(source_model, relation_name, None)
        for parent in parents:
            parent_id = getattr(parent, parent_pk.name, None)
            values = grouped.get(parent_id, [])
            if descriptor is not None and hasattr(descriptor, "__set__"):
                descriptor.__set__(parent, list(values))
            else:
                parent.__dict__[relation_name] = list(values)
