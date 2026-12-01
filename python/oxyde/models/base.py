"""Model base class for defining database models.

This module provides the foundation of the Oxyde ORM model system. It defines
Model, a Pydantic v2 BaseModel subclass with database mapping capabilities.

Architecture:
    OxydeModelMeta (metaclass)
        └── Intercepts field access for DSL queries (User.name → QueryField)
        └── Tracks pending FK fields for lazy resolution
        └── Creates ModelFieldDescriptor for each model field

    Model (base class)
        └── Inherits from pydantic.BaseModel for validation
        └── Uses extra="ignore" to skip JOIN fields (author__id, author__name)
        └── Auto-registers in global model registry if Meta.is_table = True
        └── Provides QueryManager via Model.objects for CRUD operations
        └── Instance methods: save(), delete(), refresh()
        └── Lifecycle hooks: pre_save, post_save, pre_delete, post_delete

Key Components:
    _db_meta (ClassVar[ModelMeta]):
        Stores table-level metadata: table_name, schema, indexes, constraints.
        Also holds field_metadata dict mapping field names to ColumnMeta.
        Populated eagerly at class definition time via finalize_pending().

    objects (ClassVar[QueryManager]):
        Django-style manager for queries. Auto-created in __init_subclass__.
        Example: User.objects.filter(age__gte=18).all()

    _resolve_fk_fields():
        Handles FK type annotations (field: Author) by auto-adding
        the {field}_{pk} column (author_id: int) to the model.

Internal Flow:
    1. Class definition triggers OxydeModelMeta.__new__()
    2. __init_subclass__() extracts Meta and creates _db_meta
    3. OxydeModelMeta.__new__() registers the table after Pydantic completes
    4. finalize_pending() resolves FKs, parses field tags, caches PK and column_types

Example:
    class User(Model):
        id: int | None = Field(default=None, db_pk=True)
        name: str = Field(db_index=True)
        email: str = Field(db_unique=True)

        class Meta:
            is_table = True
            table_name = "users"

        async def pre_save(self, *, is_create: bool, update_fields=None):
            if is_create:
                self.created_at = datetime.utcnow()

    # Class-level DSL access (for queries)
    User.name  # Returns QueryField for building filters

    # Instance methods
    user = User(name="Alice", email="alice@example.com")
    await user.save()  # INSERT (pre_save → INSERT → post_save)
    await user.refresh()  # Re-fetch from DB
    await user.delete()  # DELETE (pre_delete → DELETE → post_delete)
"""

from __future__ import annotations

import sys
import typing as typing_module
import warnings
from collections.abc import Collection, Iterable, Mapping
from contextvars import ContextVar
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from enum import Enum
from functools import wraps
from inspect import Parameter, signature
from typing import (
    TYPE_CHECKING,
    Any,
    ClassVar,
    ForwardRef,
    Self,
    cast,
    dataclass_transform,
    get_args,
    get_origin,
    get_type_hints,
)
from uuid import UUID

from pydantic import (
    AliasChoices,
    AliasPath,
    BaseModel,
    ConfigDict,
    GetCoreSchemaHandler,
    TypeAdapter,
    ValidationError,
    ValidatorFunctionWrapHandler,
)
from pydantic._internal._model_construction import (
    ModelMetaclass,
    init_private_attributes,
)
from pydantic.errors import PydanticUndefinedAnnotation
from pydantic.fields import FieldInfo, PydanticUndefined
from pydantic_core import core_schema

from oxyde.core import migration_validate_extension_name, register_validator

if TYPE_CHECKING:
    from oxyde.queries.base import SupportsExecute
    from oxyde.queries.manager import QueryManager

from oxyde.exceptions import FieldError, ManagerError, NotFoundError
from oxyde.models.db_schema import _HYDRATION_MODE, _capture_private_defaults
from oxyde.models.field import Field, OxydeFieldInfo
from oxyde.models.metadata import (
    ColumnMeta,
    ForeignKeyInfo,
    Hypertable,
    ModelMeta,
    RelationDescriptorBase,
    RelationInfo,
    bind_type_for_meta,
    column_type_for_meta,
    is_column_field,
)
from oxyde.models.registry import finalize_pending, register_table
from oxyde.models.serializers import (
    _dump_update_data,
    _prepare_fk_columns,
)
from oxyde.models.utils import (
    _AggregateFieldsSet,
    _extract_constraints,
    _extract_inner_constraints,
    _LoadedFieldsSet,
    _requires_json_text,
    _unwrap_annotated_optional,
    _unwrap_optional,
)

# Only these annotations opt in to each tagged result type on model reads.
_NATIVE_MODEL_TYPES: dict[str, tuple[type, ...]] = {
    "uuid": (UUID,),
    "decimal": (Decimal, int, float),
    "date_time": (datetime,),
    "date_time_utc": (datetime,),
    "date": (date,),
    "time": (time,),
    "timedelta": (timedelta,),
}

_RETURNING_KEY_ADAPTERS = {
    key_type: TypeAdapter(key_type)
    for key_type in (UUID, Decimal, datetime, date, time, timedelta)
}

_AGGREGATE_DESTINATION_KINDS: dict[type, str] = {
    int: "int",
    float: "float",
    Decimal: "decimal",
    timedelta: "timedelta",
    datetime: "date_time",
    date: "date",
    time: "time",
    UUID: "uuid",
}


def _pk_is_set(value: Any) -> bool:
    return value is not None and value is not PydanticUndefined


def _related_key(related: Model, target_field: str) -> Any:
    """Return an available FK target value from an individual row."""
    fields_set = related.model_fields_set
    if not isinstance(fields_set, _AggregateFieldsSet) and target_field in fields_set:
        value = getattr(related, target_field, None)
        if _pk_is_set(value):
            return value
    return None


def _persisted_key_matches(key: Any, persisted: Any, column: ColumnMeta) -> bool:
    if isinstance(key, Enum):
        key = key.value
    if key == persisted:
        return True

    # Mutation results use MessagePack scalar encodings for these SQL types.
    # Decode only the wire type so application validators cannot mask a change.
    adapter = _RETURNING_KEY_ADAPTERS.get(type(key))
    if adapter is None or persisted is None:
        return False
    spec = column_type_for_meta(column)
    if spec is None or type(key) not in _NATIVE_MODEL_TYPES.get(spec["kind"], ()):
        return False
    try:
        return bool(key == adapter.validate_python(persisted))
    except ValidationError:
        return False


# While set, Model.__setattr__ records (instance, name) for each private
# attribute assigned, so a refresh can tell validator-derived private state
# from defaults and factory values (which pydantic writes without __setattr__).
_PRIVATE_ASSIGNMENTS: ContextVar[list[tuple[Model, str]] | None] = ContextVar(
    "_PRIVATE_ASSIGNMENTS", default=None
)


_PK_VALIDATION: ContextVar[list[tuple[Model, str]] | None] = ContextVar(
    "_PK_VALIDATION", default=None
)


def _pk_provenance_wrap(data: Any, handler: ValidatorFunctionWrapHandler) -> Any:
    """Restore PK membership after validation hooks have finished assigning."""
    default_keys: list[tuple[Model, str]] = []
    token = _PK_VALIDATION.set(default_keys)
    try:
        result = handler(data)
        for instance, pk_field in default_keys:
            instance.__pydantic_fields_set__.discard(pk_field)
        return result
    finally:
        _PK_VALIDATION.reset(token)


def _default_fk_target_field(model_cls: type) -> str:
    """Choose the implicit FK target, which can be a declared physical key."""
    meta = getattr(model_cls, "_db_meta", None)
    if meta is not None:
        if meta.primary_key_fields and len(meta.primary_key_fields) == 1:
            field: str = meta.primary_key_fields[0]
            return field
        if meta.pk_field:
            pk: str = meta.pk_field
            return pk

    # Fallback: check model_fields directly for db_pk=True
    if hasattr(model_cls, "model_fields"):
        for field_name, field_info in model_cls.model_fields.items():
            if isinstance(field_info, OxydeFieldInfo) and getattr(
                field_info, "db_pk", False
            ):
                name: str = field_name
                return name

    return "id"


class OxydeModelMeta(ModelMetaclass):
    """Custom metaclass that exposes model fields as DSL descriptors."""

    def __new__(mcs, name: str, bases: tuple, namespace: dict, **kwargs: Any) -> type:
        """Create new Model class with auto-configured relation fields."""
        # Auto-add default_factory=list for virtual relation fields BEFORE Pydantic
        # This ensures fields with db_reverse_fk or db_m2m are not required
        for value in namespace.values():
            if isinstance(value, OxydeFieldInfo) and value.is_virtual:
                if value.default is PydanticUndefined and value.default_factory is None:
                    value.default_factory = list

        cls: type[Model] = super().__new__(mcs, name, bases, namespace, **kwargs)

        # Detect FK fields from Pydantic's processed model_fields.
        pending_fk_fields: list[tuple[str, Any, FieldInfo | None]] = []
        for field_name, field_info in cls.model_fields.items():
            if isinstance(field_info, OxydeFieldInfo) and field_info.is_virtual:
                continue

            annotation = field_info.annotation
            inner_type, _ = _unwrap_optional(annotation)
            if isinstance(inner_type, type) and issubclass(inner_type, BaseModel):
                pending_fk_fields.append((field_name, annotation, field_info))
            elif isinstance(inner_type, (str, ForwardRef)):
                pending_fk_fields.append((field_name, annotation, field_info))

        for key_field in cls._db_meta.primary_key_fields or ():
            if key_field in cls.model_fields:
                continue
            # A pending FK can still contribute a stored synthetic field.
            for field_name, _, pending_field_info in pending_fk_fields:
                db_column = getattr(pending_field_info, "db_column", None)
                if key_field == db_column or (
                    not db_column and key_field.startswith(f"{field_name}_")
                ):
                    break
            else:
                raise ValueError(
                    f"{cls.__qualname__}.Meta.primary_key: {key_field!r} is not a stored model field"
                )

        cls.__pending_fk_fields__ = pending_fk_fields
        cls.__fk_fields_resolved__ = False

        # Resolving a lazy import during Pydantic class creation can register
        # another model. Keep this class out of the pending queue until its
        # fields are ready for finalization.
        if cls._is_table:
            register_table(cls, overwrite=True)
        finalize_pending()

        return cls

    def __getattr__(cls, item: str) -> Any:
        return super().__getattr__(item)  # type: ignore[misc]


def _build_globalns(cls: type) -> dict[str, Any]:
    """Build globalns dict for get_type_hints() with common ORM types."""
    from oxyde.queries.manager import QueryManager
    from oxyde.queries.select import Query

    module = sys.modules.get(cls.__module__)
    globalns = vars(module) if module is not None else {}
    combined = {**typing_module.__dict__, **globalns}
    combined.setdefault("Model", Model)
    combined.setdefault("OxydeModel", Model)
    combined.setdefault("ModelMeta", ModelMeta)
    combined.setdefault("ColumnMeta", ColumnMeta)
    combined.setdefault("ForeignKeyInfo", ForeignKeyInfo)
    combined.setdefault("Query", Query)
    combined.setdefault("QueryManager", QueryManager)
    # Resolve the inherited `objects` annotation even if the model module
    # does not import Self.
    combined.setdefault("Self", Self)
    return combined


def _get_db_attr(field: FieldInfo, attr_name: str, default: Any = None) -> Any:
    """Extract db_* attribute from OxydeFieldInfo or return default."""
    if isinstance(field, OxydeFieldInfo):
        return getattr(field, attr_name, default)
    return default


def _resolve_fk_annotation(model: type[Model], hint: Any) -> Any:
    annotation, _ = _unwrap_annotated_optional(hint)
    if isinstance(annotation, (str, ForwardRef)):
        ref = ForwardRef(annotation) if isinstance(annotation, str) else annotation
        hint = typing_module.evaluate_forward_ref(
            ref, globals=_build_globalns(model), locals=dict(model.__dict__)
        )
        annotation, _ = _unwrap_annotated_optional(hint)
    return annotation


def _synthetic_fk_type(
    model: type[Model], column: str, visiting: set[tuple[type[Model], str]]
) -> type | None:
    """Find a synthetic key's type before its model has finalized.

    Propagate NameError for an unresolved annotation so finalization can retry.
    """
    field = model.model_fields.get(column)
    if field is not None:
        annotation = _resolve_fk_annotation(model, field.annotation)
        return annotation if isinstance(annotation, type) else None

    key = (model, column)
    if key in visiting:
        return None
    visiting.add(key)

    for field_name, hint, field_info in model.__pending_fk_fields__:
        db_column = _get_db_attr(field_info, "db_column")
        db_fk = _get_db_attr(field_info, "db_fk")
        if db_column:
            if db_column != column:
                continue
        elif db_fk:
            if f"{field_name}_{db_fk}" != column:
                continue
        elif not column.startswith(f"{field_name}_"):
            continue

        target = _resolve_fk_annotation(model, hint)
        if not (isinstance(target, type) and issubclass(target, Model)):
            continue
        target_field = db_fk or _default_fk_target_field(target)
        if (db_column or f"{field_name}_{target_field}") == column:
            return _synthetic_fk_type(target, target_field, visiting)
    return None


@dataclass_transform(
    kw_only_default=True,
    field_specifiers=(FieldInfo, Field, OxydeFieldInfo),
)
class Model(BaseModel, metaclass=OxydeModelMeta):
    """Base class for Oxyde ORM models."""

    # Pydantic copies its own storage, so model_copy() starts without this slot.
    __slots__ = ("_row_persisted",)

    model_config = ConfigDict(
        ignored_types=(RelationDescriptorBase,),
        # Application input accepts both aliases and field names.
        validate_by_alias=True,
        validate_by_name=True,
    )
    _db_meta: ClassVar[ModelMeta] = ModelMeta()
    # Parametrized by Self so `User.objects.first()` infers `User | None`
    # on every subclass without the generated stubs.
    objects: ClassVar[QueryManager[Self]]
    _is_table: ClassVar[bool] = False
    __pending_fk_fields__: ClassVar[list[tuple[str, Any, Any]]] = []
    __fk_fields_resolved__: ClassVar[bool] = False

    if not TYPE_CHECKING:

        def __init__(self, /, **data: Any) -> None:
            cls = type(self)
            supplied = None
            if cls._db_meta.fk_links:
                supplied = data.keys() & cls._db_meta.fk_links.keys()
                cls._inject_fk_columns(data)
            super().__init__(**data)
            if supplied:
                self._reconcile_fk_columns(supplied)

        # Keep pydantic-core's normal model validator for database rows.
        setattr(__init__, "__pydantic_base_init__", True)

    @classmethod
    def _inject_fk_columns(
        cls,
        data: dict[str, Any],
        fields_set: set[str] | None = None,
    ) -> None:
        for name, (relation, column, target_field) in cls._db_meta.fk_links.items():
            if name != relation or column in data:
                continue
            related = data.get(relation)
            if isinstance(related, Model):
                key = _related_key(related, target_field)
                if key is not None:
                    data[column] = key
                    if fields_set is not None:
                        fields_set.add(column)

    def _reconcile_fk_columns(
        self, supplied: Collection[str], *, copy_update: bool = False
    ) -> None:
        values = self.__dict__
        for name, (relation, column, target_field) in type(
            self
        )._db_meta.fk_links.items():
            if name != relation:
                continue
            related = values.get(relation)
            if column in supplied:
                if isinstance(related, Model):
                    key = _related_key(related, target_field)
                    if key is None or key != values.get(column):
                        values[relation] = None
            elif copy_update and relation in supplied:
                values[column] = (
                    _related_key(related, target_field)
                    if isinstance(related, Model)
                    else None
                )
                self.__pydantic_fields_set__.add(column)

    @classmethod
    def model_construct(
        cls, _fields_set: set[str] | None = None, **values: Any
    ) -> Self:
        supplied_fk_fields = values.keys() & cls._db_meta.fk_links.keys()
        if cls._db_meta.fk_links:
            if _fields_set is not None:
                _fields_set = _fields_set.copy()
            cls._inject_fk_columns(values, _fields_set)

        pk_field = cls._db_meta.pk_field if cls._is_table else None
        field = cls.model_fields.get(pk_field) if pk_field is not None else None
        supplied = True
        if (
            pk_field is not None
            and isinstance(field, OxydeFieldInfo)
            and field.db_pk
            and not field.is_required()
        ):
            if _fields_set is not None:
                supplied = pk_field in _fields_set
            elif pk_field in values or field.alias in values:
                supplied = True
            else:
                alias = field.validation_alias
                choices = alias.choices if isinstance(alias, AliasChoices) else [alias]
                supplied = any(
                    choice in values
                    if isinstance(choice, str)
                    else isinstance(choice, AliasPath)
                    and choice.search_dict_for_path(values) is not PydanticUndefined
                    for choice in choices
                )

        instance = super().model_construct(_fields_set, **values)
        if pk_field is not None and not supplied:
            instance.__pydantic_fields_set__.discard(pk_field)
        if supplied_fk_fields:
            instance._reconcile_fk_columns(supplied_fk_fields)
        return instance

    def model_copy(
        self, *, update: Mapping[str, Any] | None = None, deep: bool = False
    ) -> Self:
        instance = super().model_copy(update=update, deep=deep)
        if update and type(self)._db_meta.fk_links:
            instance._reconcile_fk_columns(update.keys(), copy_update=True)
        return instance

    @classmethod
    def __get_pydantic_core_schema__(
        cls, source: type[BaseModel], handler: GetCoreSchemaHandler
    ) -> core_schema.CoreSchema:
        schema = handler(source)
        # A required key has no default to track. Skip the Python callback
        # for those models, where it also adds overhead to row hydration.
        if cls._is_table and any(
            isinstance(field, OxydeFieldInfo)
            and field.db_pk
            and not field.is_required()
            for field in cls.model_fields.values()
        ):
            model_schema = handler.resolve_ref_schema(schema)
            while (
                model_schema["type"] == "function-before"
                or model_schema["type"] == "function-after"
                or model_schema["type"] == "function-wrap"
            ):
                model_schema = handler.resolve_ref_schema(model_schema["schema"])
            if model_schema["type"] == "model" and model_schema["cls"] is cls:
                # The core has populated fields_set when it enters post_init.
                cast(core_schema.ModelSchema, model_schema)["post_init"] = (
                    "_capture_pk_before_post_init"
                )
                return core_schema.no_info_wrap_validator_function(
                    _pk_provenance_wrap, schema
                )
        return schema

    def _capture_pk_before_post_init(self, context: Any, /) -> None:
        tracked = _PK_VALIDATION.get()
        if tracked is not None:
            pk_field = type(self)._db_meta.pk_field
            if pk_field is not None and pk_field not in self.__pydantic_fields_set__:
                tracked.append((self, pk_field))
        self.model_post_init(context)

    def _capture_private_before_post_init(self, context: Any, /) -> None:
        mode = _HYDRATION_MODE.get()
        if mode.track_private:
            init_private_attributes(self, context)
            _capture_private_defaults(self)
        if mode.track_pk:
            self._capture_pk_before_post_init(context)
        else:
            self.model_post_init(context)

    def __setattr__(self, name: str, value: Any) -> None:
        assigned = _PRIVATE_ASSIGNMENTS.get()
        if assigned is not None and name in type(self).__private_attributes__:
            assigned.append((self, name))
        super().__setattr__(name, value)
        link = type(self)._db_meta.fk_links.get(name)
        if link is None:
            return

        relation, column, target_field = link
        related = self.__dict__.get(relation)
        if isinstance(related, Model):
            key = _related_key(related, target_field)
            if name == relation:
                self.__dict__[column] = key
                self.__pydantic_fields_set__.add(column)
            elif key is None or key != self.__dict__.get(column):
                self.__dict__[relation] = None

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)

        if cls.__init__ is Model.__init__:
            initializer = super().__init__
            if not getattr(initializer, "__pydantic_base_init__", False):
                # Pydantic inspects the initializer after this hook. Preserve a
                # custom initializer that follows Model in the MRO.
                try:
                    takes_kwargs = any(
                        p.kind == Parameter.VAR_KEYWORD
                        for p in signature(initializer).parameters.values()
                    )
                except TypeError, ValueError:
                    takes_kwargs = False
                if takes_kwargs:

                    @wraps(initializer)
                    def init_with_fk(self: Model, /, *args: Any, **data: Any) -> None:
                        model = type(self)
                        supplied = None
                        if model._db_meta.fk_links:
                            supplied = data.keys() & model._db_meta.fk_links.keys()
                            model._inject_fk_columns(data)
                        initializer(self, *args, **data)
                        if supplied:
                            self._reconcile_fk_columns(supplied)

                    setattr(cls, "__init__", init_with_fk)
                else:
                    setattr(cls, "__init__", initializer)

        module = sys.modules.get(cls.__module__)
        if module is not None:
            setattr(module, cls.__name__, cls)

        # Extract Meta attributes
        meta_dict: dict[str, Any] = {}
        meta_cls = cls.__dict__.get("Meta")
        if meta_cls is not None:
            for attr in dir(meta_cls):
                if not attr.startswith("_"):
                    meta_dict[attr] = getattr(meta_cls, attr)

        # Determine whether this class represents a table
        is_table = bool(meta_dict.get("is_table", False))
        cls._is_table = is_table

        # Set table name if not provided
        if "table_name" not in meta_dict and is_table:
            meta_dict["table_name"] = cls.__name__.lower()

        known_meta_keys = {
            "is_table",
            "table_name",
            "schema",
            "comment",
            "primary_key",
            "hypertable",
            "indexes",
            "unique_together",
            "constraints",
            "extensions",
        }
        indexes = list(meta_dict.get("indexes", []) or [])
        unique_together = [
            tuple(group) if not isinstance(group, tuple) else group
            for group in (meta_dict.get("unique_together", []) or [])
        ]
        constraints = list(meta_dict.get("constraints", []) or [])
        primary_key = meta_dict.get("primary_key")
        if "primary_key" in meta_dict:
            if not is_table:
                raise TypeError("Meta.primary_key requires a table model")
            if not isinstance(primary_key, (tuple, list)) or not all(
                isinstance(name, str) for name in primary_key
            ):
                raise TypeError(
                    "Meta.primary_key must be a tuple or list of field names"
                )
            if not primary_key:
                raise ValueError(
                    "Meta.primary_key must contain at least one field name"
                )
            if len(set(primary_key)) != len(primary_key):
                raise ValueError(
                    "Meta.primary_key cannot contain duplicate field names"
                )
            primary_key = tuple(primary_key)
        hypertable = meta_dict.get("hypertable")
        if "hypertable" in meta_dict:
            if not is_table or not isinstance(hypertable, Hypertable):
                raise TypeError(
                    "Meta.hypertable requires a Hypertable declaration on a table model"
                )
            if primary_key is None:
                primary_key = hypertable.primary_key
        raw_extensions = meta_dict.get("extensions", ())
        if not isinstance(raw_extensions, (tuple, list)):
            raise TypeError("Meta.extensions must be a tuple or list of strings")
        if any(not isinstance(name, str) for name in raw_extensions):
            raise TypeError("Meta.extensions items must be strings")
        if "extensions" in meta_dict and not is_table:
            raise TypeError("Meta.extensions can only be declared on a table model")
        for name in raw_extensions:
            try:
                migration_validate_extension_name(name)
            except ValueError as e:
                raise ValueError(f"{cls.__qualname__}.Meta.extensions: {e}") from e
        extensions = tuple(dict.fromkeys(raw_extensions))
        extra_meta = {
            key: value for key, value in meta_dict.items() if key not in known_meta_keys
        }

        cls._db_meta = ModelMeta(
            table_name=meta_dict.get("table_name"),
            schema=meta_dict.get("schema"),
            comment=meta_dict.get("comment"),
            primary_key_fields=primary_key,
            hypertable=hypertable,
            indexes=indexes,
            unique_together=unique_together,
            constraints=constraints,
            extensions=extensions,
            extra=extra_meta,
        )

        relation_descriptors: list[tuple[str, Any]] = [
            (name, value)
            for name, value in cls.__dict__.items()
            if getattr(value, "_is_relation_descriptor", False)
        ]

        # Initialize manager (async by default)
        from oxyde.queries.manager import (  # local import to avoid circular dependency
            QueryManager,
        )

        # `cls` is type[Model] here while the annotation binds Self per
        # subclass; the instance is per-class, so the narrowing is correct.
        cls.objects = QueryManager(cls)  # type: ignore[arg-type]

        # Register validator with Rust core for server-side row validation
        model_key = f"{cls.__module__}.{cls.__qualname__}"
        validator = getattr(cls, "__pydantic_validator__", None)
        if validator is not None:
            try:
                register_validator(model_key, validator)
            except RuntimeError as exc:  # pragma: no cover - optional core feature
                warnings.warn(
                    f"Failed to register validator for {model_key}: {exc}",
                    RuntimeWarning,
                    stacklevel=2,
                )

        if not is_table:
            cls._db_meta.field_metadata = {}
            cls._db_meta.column_map = {}
            cls._db_meta.relations = {}

        if relation_descriptors and is_table:
            for name, descriptor in relation_descriptors:
                descriptor.contribute_to_model(cls, name)

    @classmethod
    def _compute_column_types(cls) -> None:
        """Compute ColumnTypeSpec dicts and db_type overrides from field
        metadata (cached in _db_meta)."""
        if cls._db_meta.column_types is not None:
            return  # Already computed

        column_types: dict[str, dict] = {}
        text_columns: set[str] = set()
        model_wire_columns: set[str] = set()
        column_db_types: dict[str, str] = {}
        bind_types: dict[str, dict] = {}
        reverse_map: dict[str, str] = {}
        model_fields = cls.model_fields
        for field_name, meta in cls._db_meta.field_metadata.items():
            # Virtual relation fields and FK model fields (author: Author)
            # have no column of their own, nor a reverse mapping
            if not is_column_field(meta):
                continue
            python_type = meta.python_type
            is_list = get_origin(python_type) is list
            if is_list and (items := get_args(python_type)):
                python_type, _ = _unwrap_annotated_optional(items[0])
            if python_type is str:
                text_columns.add(meta.db_column)
            spec = column_type_for_meta(meta)
            kind = spec["kind"] if spec is not None else "unknown"
            is_array = kind == "array"
            if is_array and spec is not None:
                kind = spec["item"]["kind"]
            native_types = _NATIVE_MODEL_TYPES.get(kind)
            field_info = model_fields.get(field_name)
            if (
                kind == "unknown"
                or (field_info is not None and _requires_json_text(field_info))
                or (
                    native_types is not None
                    and (
                        is_array != is_list
                        or not any(python_type is native for native in native_types)
                    )
                )
            ):
                model_wire_columns.add(meta.db_column)
            if spec is not None:
                column_types[meta.db_column] = spec
            elif (hint := bind_type_for_meta(meta)) is not None:
                bind_types[meta.db_column] = hint
            # Preserve db_type overrides for array casts and JSON array lookups.
            if meta.db_type is not None:
                column_db_types[meta.db_column] = meta.db_type
            # Cache reverse mapping where db_column differs from field_name
            if meta.db_column != field_name:
                reverse_map[meta.db_column] = field_name

        cls._db_meta.column_types = column_types if column_types else None
        cls._db_meta.text_columns = frozenset(text_columns)
        cls._db_meta.model_wire_columns = frozenset(text_columns | model_wire_columns)
        cls._db_meta.column_db_types = column_db_types or None
        cls._db_meta.bind_types = bind_types or None
        cls._db_meta.reverse_column_map = reverse_map

    @classmethod
    def _resolve_fk_fields(cls) -> None:
        """Resolve pending FK fields and add {field}_{pk} columns to the model."""
        if getattr(cls, "__fk_fields_resolved__", False):
            return
        cls.__fk_fields_resolved__ = True

        pending_fk = getattr(cls, "__pending_fk_fields__", [])
        if not pending_fk:
            return

        # Get type hints to resolve forward references
        try:
            hints = get_type_hints(
                cls,
                include_extras=True,
                globalns=_build_globalns(cls),
                localns=dict(cls.__dict__),
            )
        except NameError:
            # Forward reference not yet resolvable - skip for now
            cls.__fk_fields_resolved__ = False
            return

        fields_to_add: dict[str, tuple[Any, FieldInfo]] = {}
        for field_name, _annotation, field_info in pending_fk:
            # Get resolved type hint
            hint = hints.get(field_name)
            if hint is None:
                continue

            inner_type, is_optional = _unwrap_annotated_optional(hint)

            # Check if it's a Model subclass
            if not (isinstance(inner_type, type) and issubclass(inner_type, Model)):
                continue

            # Get target field: db_fk or auto-detect PK
            target_model = inner_type
            db_fk = _get_db_attr(field_info, "db_fk")
            target_field_name = db_fk or _default_fk_target_field(target_model)
            try:
                fk_type = (
                    _synthetic_fk_type(target_model, target_field_name, set()) or int
                )
            except NameError:
                cls.__fk_fields_resolved__ = False
                return

            # Build FK column name: db_column or {field_name}_{target_field}
            db_column = None
            db_nullable = None
            db_unique = False
            db_nulls_distinct = None
            db_index = False
            db_index_name = None
            db_index_method = None
            if isinstance(field_info, OxydeFieldInfo):
                db_column = getattr(field_info, "db_column", None)
                db_nullable = getattr(field_info, "db_nullable", None)
                db_unique = getattr(field_info, "db_unique", False)
                db_nulls_distinct = getattr(field_info, "db_nulls_distinct", None)
                db_index = getattr(field_info, "db_index", False)
                db_index_name = getattr(field_info, "db_index_name", None)
                db_index_method = getattr(field_info, "db_index_method", None)
            fk_column_name = db_column or f"{field_name}_{target_field_name}"

            # Check if this field already exists (avoid duplicates)
            if fk_column_name in cls.model_fields:
                continue

            # Determine FK column type (nullable if original FK field is optional)
            # db_nullable from virtual FK field applies to the real column
            if is_optional:
                fk_column_type = fk_type | None
                fk_default = None
            else:
                fk_column_type = fk_type
                fk_default = PydanticUndefined

            # Carry column-level attributes from the virtual FK field over to
            # the synthetic column — it is the real DB column, so db_unique
            # and the index attributes must live on it.
            fields_to_add[fk_column_name] = (
                fk_column_type,
                Field(
                    default=fk_default,
                    validation_alias=AliasChoices(
                        fk_column_name, AliasPath(field_name, target_field_name)
                    ),
                    db_nullable=db_nullable,
                    db_unique=db_unique,
                    db_nulls_distinct=db_nulls_distinct,
                    db_index=db_index,
                    db_index_name=db_index_name,
                    db_index_method=db_index_method,
                ),
            )

        if not fields_to_add:
            return

        # Add fields to model
        for fk_column_name, (fk_column_type, fk_field_info) in fields_to_add.items():
            cls.__annotations__[fk_column_name] = fk_column_type
            # Preserve OxydeFieldInfo with db_nullable
            fk_field_info.annotation = fk_column_type
            cls.__pydantic_fields__[fk_column_name] = fk_field_info

        # Rebuild model to include new fields
        # May fail if other forward refs are not yet resolvable
        try:
            cls.model_rebuild(force=True)
        except PydanticUndefinedAnnotation:
            # Forward ref not resolvable yet - revert and retry later
            for fk_column_name in fields_to_add:
                cls.__annotations__.pop(fk_column_name, None)
                cls.__pydantic_fields__.pop(fk_column_name, None)
            cls.__fk_fields_resolved__ = False

    @classmethod
    def _parse_field_tags(cls) -> None:
        """Parse Annotated field tags and store them in metadata."""
        cls._db_meta.field_metadata = {}
        cls._db_meta.column_map = {}
        cls._db_meta.fk_links = {}
        cls._db_meta.virtual_fields = frozenset()
        if not cls._is_table:
            return

        hints = get_type_hints(
            cls,
            include_extras=True,
            globalns=_build_globalns(cls),
            localns=dict(cls.__dict__),
        )

        for field_name, model_field in cls.model_fields.items():
            # Get type hint for nullable detection and FK inference
            hint = hints.get(field_name, model_field.annotation)
            python_type, optional_flag = _unwrap_annotated_optional(hint)

            # Read db_* attributes (type-safe access via OxydeFieldInfo)
            db_pk = _get_db_attr(model_field, "db_pk", False)
            db_index = _get_db_attr(model_field, "db_index", False)
            db_index_name = _get_db_attr(model_field, "db_index_name", None)
            db_index_method = _get_db_attr(model_field, "db_index_method", None)
            db_unique = _get_db_attr(model_field, "db_unique", False)
            db_nulls_distinct = _get_db_attr(model_field, "db_nulls_distinct", None)
            if db_nulls_distinct is False and (not db_unique or db_pk):
                raise ValueError(
                    f"Field '{field_name}': db_nulls_distinct=False requires "
                    "db_unique=True and cannot be used on a primary key"
                )
            db_column = _get_db_attr(model_field, "db_column", None)
            db_type = _get_db_attr(model_field, "db_type", None)
            db_default = _get_db_attr(model_field, "db_default", None)
            db_comment = _get_db_attr(model_field, "db_comment", None)
            db_fk = _get_db_attr(model_field, "db_fk", None)
            db_on_delete = _get_db_attr(model_field, "db_on_delete", "RESTRICT")
            db_on_update = _get_db_attr(model_field, "db_on_update", "CASCADE")
            db_nullable = _get_db_attr(model_field, "db_nullable", None)
            db_reverse_fk = _get_db_attr(model_field, "db_reverse_fk", None)
            db_m2m = _get_db_attr(model_field, "db_m2m", False)
            db_through = _get_db_attr(model_field, "db_through", None)

            # Foreign Key detection
            # FK is defined by type annotation: field type must be Model
            # db_fk parameter specifies target field (defaults to PK)
            fk_info: ForeignKeyInfo | None = None
            is_fk = isinstance(python_type, type) and issubclass(python_type, Model)

            # Determine nullable:
            # 1. If db_nullable explicitly set — use it
            # 2. Otherwise — infer from type hint (X | None = nullable)
            if db_nullable is not None:
                nullable = db_nullable
            else:
                nullable = optional_flag

            default_value = model_field.default
            default_factory = getattr(model_field, "default_factory", None)

            # Allow None default for optional fields (non-FK only)
            # Only override if db_nullable was not explicitly set
            if (
                not is_fk
                and not nullable
                and db_nullable is None  # don't override explicit db_nullable
                and not model_field.is_required()
                and default_value is None
                and default_value is not PydanticUndefined
            ):
                nullable = True

            if is_fk:
                target_key = f"{python_type.__module__}.{python_type.__qualname__}"

                # Determine target field: db_fk or auto-detect PK
                if db_fk:
                    # Explicit target field specified
                    target_field = db_fk
                else:
                    # Auto-detect PK field of target model
                    target_field = _default_fk_target_field(python_type)

                # FK column name: db_column override or {field_name}_{target_field}
                column_name = db_column or f"{field_name}_{target_field}"

                fk_info = ForeignKeyInfo(
                    target=target_key,
                    column_name=column_name,
                    target_field=target_field,
                    nullable=nullable,
                    on_delete=db_on_delete,
                    on_update=db_on_update,
                )

            # Extract type constraints (max_length, max_digits, decimal_places)
            # For list fields, inner Annotated constraints override top-level
            # (top-level max_length on list = list size, inner = element constraint)
            constraints = _extract_constraints(model_field)
            if get_origin(python_type) is list:
                constraints.update(_extract_inner_constraints(model_field))

            # Determine actual DB column name
            if fk_info is not None:
                # For FK fields, use FK column name
                db_column_name = fk_info.column_name
            else:
                # For regular fields, use db_column or field name
                db_column_name = db_column or field_name

            # Build extras dict for additional metadata
            extras_filtered: dict[str, Any] = {}
            if db_reverse_fk:
                extras_filtered["reverse_fk"] = db_reverse_fk
            if db_m2m:
                extras_filtered["m2m"] = True
                if db_through:
                    extras_filtered["through"] = db_through

            # Populate _db_meta.relations for reverse FK and M2M fields
            if db_reverse_fk or db_m2m:
                # Extract target model from list[X] type
                target_name: str | None = None
                origin = get_origin(python_type)
                if origin is list:
                    list_args = get_args(python_type)
                    if list_args:
                        element_type = list_args[0]
                        if isinstance(element_type, str):
                            target_name = element_type
                        elif isinstance(element_type, type):
                            target_name = element_type.__name__

                if target_name:
                    if db_reverse_fk:
                        # One-to-many (reverse FK) relation
                        cls._db_meta.relations[field_name] = RelationInfo(
                            name=field_name,
                            kind="one_to_many",
                            target=target_name,
                            remote_field=db_reverse_fk,
                            through=None,
                        )
                    elif db_m2m:
                        # Many-to-many relation
                        cls._db_meta.relations[field_name] = RelationInfo(
                            name=field_name,
                            kind="many_to_many",
                            target=target_name,
                            remote_field=None,
                            through=db_through,
                        )

            column_meta = ColumnMeta(
                name=field_name,
                db_column=db_column_name,
                python_type=python_type,
                nullable=nullable,
                db_type=db_type,
                index=db_index,
                index_name=db_index_name,
                index_method=db_index_method,
                unique=db_unique,
                nulls_distinct=db_nulls_distinct,
                primary_key=db_pk,
                comment=db_comment,
                default=default_value,
                default_factory=default_factory,
                db_default=db_default,
                max_length=constraints.get("max_length"),
                max_digits=constraints.get("max_digits"),
                decimal_places=constraints.get("decimal_places"),
                foreign_key=fk_info,
                checks=[],  # Field-level checks not supported yet
                extra=extras_filtered,
            )
            cls._db_meta.field_metadata[field_name] = column_meta

        for relation, meta in cls._db_meta.field_metadata.items():
            if (fk := meta.foreign_key) is not None:
                column = fk.column_name
                link = (relation, column, fk.target_field)
                cls._db_meta.fk_links[relation] = cls._db_meta.fk_links[column] = link
        cls._db_meta.virtual_fields = frozenset(
            name
            for name, meta in cls._db_meta.field_metadata.items()
            if not is_column_field(meta)
        )
        cls._db_meta.column_map = {
            name: meta.db_column
            for name, meta in cls._db_meta.field_metadata.items()
            if meta.db_column != name
        }

    @classmethod
    def get_table_name(cls) -> str:
        """Get the table name for this model."""
        return cls._db_meta.table_name or cls.__name__.lower()

    # =========================================================================
    # Lifecycle Hooks
    # =========================================================================

    async def pre_save(
        self,
        *,
        is_create: bool,
        update_fields: set[str] | None = None,
    ) -> None:
        """Called before save/create. Override to add custom logic.

        Args:
            is_create: True if this is a new record, False if updating.
            update_fields: Set of field names being updated, or None for all fields.

        Example:
            async def pre_save(self, *, is_create: bool, update_fields: set[str] | None = None) -> None:
                if is_create:
                    self.created_at = datetime.now()
                if self.password and not self.password.startswith("$2b$"):
                    self.password = await hash_password(self.password)
        """

    async def post_save(
        self,
        *,
        is_create: bool,
        update_fields: set[str] | None = None,
    ) -> None:
        """Called after save/create. Override to add custom logic.

        Args:
            is_create: True if this was a new record, False if updated.
            update_fields: Set of field names that were updated, or None for all fields.

        Example:
            async def post_save(self, *, is_create: bool, update_fields: set[str] | None = None) -> None:
                if is_create:
                    await send_welcome_email(self.email)
        """

    async def pre_delete(self) -> None:
        """Called before delete. Override to add custom logic.

        Example:
            async def pre_delete(self) -> None:
                await cleanup_user_files(self.id)
        """

    async def post_delete(self) -> None:
        """Called after delete. Override to add custom logic.

        Example:
            async def post_delete(self) -> None:
                await notify_admin(f"User {self.email} deleted")
        """

    # =========================================================================
    # Instance Methods
    # =========================================================================

    def _instance_key_filter(self, operation: str) -> dict[str, Any]:
        meta = type(self)._db_meta
        if meta.has_composite_key:
            return self._composite_key_filter(operation)
        pk_field = meta.pk_field
        if not pk_field:
            raise ManagerError(f"{operation}() requires a primary key")
        pk_value = getattr(self, pk_field)
        if pk_value is None:
            raise ManagerError(
                f"{operation}() requires the instance to have a primary key value"
            )
        return {pk_field: pk_value}

    def _composite_key_filter(self, operation: str) -> dict[str, Any]:
        meta = type(self)._db_meta
        assert meta.primary_key is not None
        key_fields = meta.primary_key_fields or tuple(
            meta.reverse_column_map.get(column, column) for column in meta.primary_key
        )
        values = {name: getattr(self, name, PydanticUndefined) for name in key_fields}
        fields_set = self.model_fields_set
        if any(
            not _pk_is_set(value)
            or (isinstance(fields_set, _LoadedFieldsSet) and name not in fields_set)
            for name, value in values.items()
        ):
            raise ManagerError(
                f"{operation}() requires the instance to have all primary key values "
                f"({', '.join(key_fields)})"
            )
        return values

    def _not_found_for_key(self, key: dict[str, Any]) -> NotFoundError:
        identity = ", ".join(f"{field}={value}" for field, value in key.items())
        return NotFoundError(f"{type(self).__name__} with {identity} not found")

    def _mark_pk_persisted(self) -> None:
        """Record that this instance's primary key identifies a stored row."""
        self._mark_row_persisted()
        pk_field = type(self)._db_meta.pk_field
        if pk_field and _pk_is_set(getattr(self, pk_field, PydanticUndefined)):
            self.__pydantic_fields_set__.add(pk_field)

    def _mark_row_persisted(self) -> None:
        object.__setattr__(self, "_row_persisted", True)

    def _refresh_db_fields(self, hydrated: Model) -> None:
        """Apply returned fields and reconcile locally loaded relations."""
        values = self.__dict__
        loaded = hydrated.model_fields_set
        virtual_fields = type(self)._db_meta.virtual_fields
        if virtual_fields <= loaded:
            values.update(hydrated.__dict__)
        else:
            unloaded = virtual_fields - loaded
            values.update(
                (name, value)
                for name, value in hydrated.__dict__.items()
                if name not in unloaded
            )
        object.__setattr__(
            self,
            "__pydantic_fields_set__",
            self.model_fields_set | loaded,
        )
        self._reconcile_fk_columns(loaded)
        self._mark_row_persisted()

    def _restore_create_relations(
        self, source: Model, persisted: Mapping[str, Any]
    ) -> None:
        """Restore supplied relations whose stored and hydrated FK keys agree."""
        meta = type(self)._db_meta
        loaded = self.model_fields_set
        supplied = (source.model_fields_set & meta.virtual_fields) - loaded
        for name in supplied:
            value = source.__dict__.get(name, PydanticUndefined)
            if value is PydanticUndefined:
                continue
            link = meta.fk_links.get(name)
            if link is not None:
                _, column, target_field = link
                if (
                    column not in persisted
                    or column not in loaded
                    or not isinstance(value, Model)
                ):
                    continue
                key = _related_key(value, target_field)
                if (
                    key is None
                    or key != self.__dict__.get(column)
                    or not _persisted_key_matches(
                        key, persisted[column], meta.field_metadata[column]
                    )
                ):
                    continue
            self.__dict__[name] = value
            loaded.add(name)

    @classmethod
    def _resolve_update_columns(
        cls, names: Collection[str], *, implicit: bool
    ) -> Iterable[str]:
        metadata = cls._db_meta.field_metadata
        for name in names:
            meta = metadata.get(name)
            if meta is None:
                yield name
            elif meta.extra.get("reverse_fk") or meta.extra.get("m2m"):
                if not implicit:
                    raise FieldError(
                        f"'{name}' is a virtual relation field and cannot "
                        "be updated directly"
                    )
            elif meta.foreign_key is not None:
                column = meta.foreign_key.column_name
                # JOIN hydration can populate the relation without loading its FK.
                if not implicit or column in names:
                    yield column
            else:
                yield name

    async def save(
        self,
        *,
        client: SupportsExecute | None = None,
        using: str | None = None,
        update_fields: Iterable[str] | None = None,
    ) -> Self:
        model_class = type(self)
        manager = model_class.objects
        meta = model_class._db_meta
        pk_field = meta.pk_field
        pk_value = getattr(self, pk_field, PydanticUndefined) if pk_field else None
        pk_is_set = _pk_is_set(pk_value)
        fields_set = self.model_fields_set
        partial = isinstance(fields_set, _LoadedFieldsSet)
        if isinstance(fields_set, _AggregateFieldsSet):
            raise ManagerError(
                f"{model_class.__name__} instances built from aggregate query results "
                "cannot be saved"
            )
        if (
            partial
            and not meta.has_composite_key
            and (not pk_is_set or pk_field not in fields_set)
        ):
            raise ManagerError(
                f"A partially loaded {model_class.__name__} without its primary key "
                "cannot be saved"
            )
        pk_was_explicit = pk_field is not None and pk_field in fields_set
        pk_defaulted = pk_field is not None and pk_is_set and not pk_was_explicit
        is_create = not pk_is_set or pk_defaulted
        key_filter: dict[str, Any] = {}
        if meta.has_composite_key and (
            partial
            or not is_create
            or (pk_field is None and getattr(self, "_row_persisted", False))
        ):
            key_filter = self._composite_key_filter("save")
            is_create = False
        elif not is_create:
            assert pk_field is not None
            key_filter = {pk_field: pk_value}

        def discard_generated_pk_tracking() -> None:
            if is_create and pk_field is not None and not pk_was_explicit:
                self.__pydantic_fields_set__.discard(pk_field)

        # Convert update_fields to set for hooks
        update_fields_set: set[str] | None = None
        if update_fields is not None:
            update_fields_set = set(update_fields)

        # Call pre_save hook
        try:
            await self.pre_save(is_create=is_create, update_fields=update_fields_set)
        except BaseException:
            discard_generated_pk_tracking()
            raise

        fields: set[str] | None = None
        if update_fields_set is not None and (not is_create or pk_defaulted):
            invalid_fields = update_fields_set - model_class.model_fields.keys()
            if invalid_fields:
                inv = ", ".join(sorted(invalid_fields))
                msg = f"Invalid update_fields for {model_class.__name__}: {inv}"
                raise FieldError(msg)

            fields = set(
                model_class._resolve_update_columns(update_fields_set, implicit=False)
            )
        elif partial:
            fields = set(
                model_class._resolve_update_columns(
                    self.model_fields_set & model_class.model_fields.keys(),
                    implicit=True,
                )
            )

        inserted = False
        if not is_create:
            if fields is None:
                fields = set(model_class.model_fields)
            fields.difference_update(key_filter)
            _prepare_fk_columns(self, fields)
            values = _dump_update_data(self, fields)
            if not values:
                # Call post_save even if no values to update (for consistency)
                await self.post_save(
                    is_create=is_create, update_fields=update_fields_set
                )
                return self

            rows = await manager.filter(**key_filter).update(
                returning=True, client=client, using=using, **values
            )
            if not rows:
                raise self._not_found_for_key(key_filter)
            self._refresh_db_fields(rows[0])
        else:
            try:
                _, inserted = await manager._query()._insert_instance(
                    self,
                    client=client,
                    using=using,
                    in_place=True,
                    upsert=pk_defaulted,
                    update_fields=fields,
                )
            except BaseException:
                discard_generated_pk_tracking()
                raise

        # Call post_save hook
        await self.post_save(is_create=inserted, update_fields=update_fields_set)

        return self

    async def delete(
        self,
        *,
        client: SupportsExecute | None = None,
        using: str | None = None,
    ) -> int:
        manager = type(self).objects
        key_filter = self._instance_key_filter("delete")

        # Call pre_delete hook
        await self.pre_delete()

        # Use Manager.filter().delete() for deleting
        affected = await manager.filter(**key_filter).delete(client=client, using=using)
        if affected:
            object.__setattr__(self, "_row_persisted", False)
            meta = type(self)._db_meta
            if (
                meta.has_composite_key
                and meta.pk_field is None
                and isinstance(self.model_fields_set, _LoadedFieldsSet)
            ):
                object.__setattr__(
                    self, "__pydantic_fields_set__", set(self.model_fields_set)
                )

        # Call post_delete hook
        await self.post_delete()

        return affected

    async def refresh(
        self,
        *,
        client: SupportsExecute | None = None,
        using: str | None = None,
    ) -> Self:
        """
        Reload this instance from the database.

        Args:
            client: Optional database client
            using: Optional database alias

        Returns:
            Self with updated values

        Raises:
            ManagerError: If model has no primary key
            NotFoundError: If instance not found in database

        Examples:
            user = await User.objects.get(id=42)
            # ... time passes, data may have changed ...
            await user.refresh()  # Reload from DB
        """
        model_class = type(self)
        key_filter = self._instance_key_filter("refresh")
        try:
            refreshed = await model_class.objects.filter(**key_filter).get(
                client=client, using=using
            )
        except NotFoundError:
            if model_class._db_meta.has_composite_key:
                raise self._not_found_for_key(key_filter) from None
            raise

        # Update all DB fields from the refreshed instance (skip virtual relations)
        for field_name in type(self).model_fields:
            meta = type(self)._db_meta.field_metadata.get(field_name)
            if meta and (meta.extra.get("reverse_fk") or meta.extra.get("m2m")):
                continue
            setattr(self, field_name, getattr(refreshed, field_name))

        if isinstance(self.model_fields_set, _LoadedFieldsSet):
            object.__setattr__(
                self, "__pydantic_fields_set__", set(self.model_fields_set)
            )

        self._mark_row_persisted()
        return self


__all__ = [
    "Model",
    "ModelMeta",
    "ColumnMeta",
    "ForeignKeyInfo",
    "RelationInfo",
    "RelationDescriptorBase",
]
