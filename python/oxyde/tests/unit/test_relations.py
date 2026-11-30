"""Tests for relation descriptors: FK, reverse FK (db_reverse_fk), M2M (db_m2m)."""

from __future__ import annotations

from typing import TYPE_CHECKING
from uuid import UUID, uuid4

import pytest
from pydantic import ConfigDict, model_validator

from oxyde import Field, Model
from oxyde.migrations.extract import extract_current_schema
from oxyde.models import base, registry
from oxyde.models.registry import assert_no_pending_models, registered_tables
from oxyde.tests.helpers import StubExecuteClient


@pytest.mark.parametrize("user_first", [False, True])
@pytest.mark.parametrize("self_reference", [False, True])
def test_fk_to_synthetic_uuid_primary_key(monkeypatch, user_first, self_reference):
    if TYPE_CHECKING:
        SyntheticKeyUser = SyntheticKeyProfile = Model

    class OrderedPending(set):
        def __iter__(self):
            return iter(sorted(super().__iter__(), key=lambda model: model.__name__))

    def register_model(model, *, overwrite=False):
        registry.register_table(model, overwrite=overwrite)
        # Metaclass finalization runs before the class name is bound.
        if model.__name__ in ("User", "Profile"):
            monkeypatch.setitem(globals(), f"SyntheticKey{model.__name__}", model)

    monkeypatch.setattr(registry, "_PENDING_MODELS", OrderedPending())
    monkeypatch.setattr(base, "register_table", register_model)

    def define_user():
        class User(Model):
            id: UUID = Field(db_pk=True)

            class Meta:
                is_table = True

        return User

    if user_first:
        User = define_user()

    class Profile(Model):
        if self_reference:
            parent: SyntheticKeyProfile | None = None
        user: SyntheticKeyUser

        class Meta:
            is_table = True
            primary_key = ("user_id",)

    class Other(Model):
        id: int = Field(db_pk=True)
        profile: Profile

        class Meta:
            is_table = True

    if not user_first:
        # Other is tried before Profile, whose own FK is still unresolved.
        assert "profile_user_id" not in Other.model_fields
        User = define_user()

    assert_no_pending_models()
    assert Other.model_fields["profile_user_id"].annotation is UUID
    user_id = uuid4()
    profile = Profile(user=User(id=user_id))
    assert Other(id=1, profile=profile).model_dump()["profile_user_id"] == user_id
    snapshot = extract_current_schema()
    columns = {
        field["name"]: field["column_type"]
        for field in snapshot["tables"]["other"]["fields"]
    }
    assert columns["profile_user_id"] == {"kind": "uuid"}

    if self_reference:
        assert Profile.model_fields["parent_user_id"].annotation == UUID | None
        child = Profile(user=User(id=uuid4()), parent=profile)
        assert child.model_dump()["parent_user_id"] == user_id


@pytest.fixture
def bind_model_names(monkeypatch):
    def register_model(model, *, overwrite=False):
        registry.register_table(model, overwrite=overwrite)
        # Publish local class names before metaclass finalization resolves hints.
        monkeypatch.setitem(globals(), model.__name__, model)

    monkeypatch.setattr(base, "register_table", register_model)


def test_mutual_foreign_keys_to_synthetic_uuid_keys(bind_model_names):
    class A(Model):
        user: User
        b: B

        class Meta:
            is_table = True
            primary_key = ("user_id",)

    class B(Model):
        user: User
        a: A

        class Meta:
            is_table = True
            primary_key = ("user_id",)

    class User(Model):
        id: UUID = Field(db_pk=True)

        class Meta:
            is_table = True

    assert_no_pending_models()
    assert A.model_fields["b_user_id"].annotation is UUID
    assert B.model_fields["a_user_id"].annotation is UUID
    assert User.model_fields["id"].annotation is UUID
    snapshot = extract_current_schema()
    for table, relation_column in (("a", "b_user_id"), ("b", "a_user_id")):
        columns = {
            field["name"]: field["column_type"]
            for field in snapshot["tables"][table]["fields"]
        }
        assert columns["user_id"] == columns[relation_column] == {"kind": "uuid"}


def test_self_fk_targets_a_later_synthetic_uuid_field(bind_model_names):
    class User(Model):
        id: UUID = Field(db_pk=True)

        class Meta:
            is_table = True

    class Profile(Model):
        model_config = ConfigDict(validate_assignment=True)

        alternate: Profile | None = Field(default=None, db_fk="parent_id")
        parent: Profile | None = Field(
            default=None, db_column="parent_id", db_unique=True
        )
        user: User

        class Meta:
            is_table = True
            primary_key = ("user_id",)

    assert_no_pending_models()
    assert Profile.model_fields["alternate_parent_id"].annotation == UUID | None
    profile = Profile(user=User(id=uuid4()))
    alternate_id = uuid4()
    setattr(profile, "alternate_parent_id", alternate_id)
    assert profile.model_dump()["alternate_parent_id"] == alternate_id


class TestForeignKeyDetection:
    """Test automatic FK detection from type hints."""

    def test_fk_detected_from_model_type(self):
        """Test FK is detected when field type is another Model."""

        class Author(Model):
            id: int | None = Field(default=None, db_pk=True)
            name: str

            class Meta:
                is_table = True

        class Book(Model):
            id: int | None = Field(default=None, db_pk=True)
            title: str
            author: Author = Field()

            class Meta:
                is_table = True

        registered_tables()

        meta = Book._db_meta.field_metadata["author"]
        assert meta.foreign_key is not None
        assert meta.foreign_key.column_name == "author_id"

    def test_optional_fk_is_nullable(self):
        """Test optional FK field is nullable."""

        class Category(Model):
            id: int | None = Field(default=None, db_pk=True)
            name: str

            class Meta:
                is_table = True

        class Product(Model):
            id: int | None = Field(default=None, db_pk=True)
            name: str
            category: Category | None = None

            class Meta:
                is_table = True

        registered_tables()

        meta = Product._db_meta.field_metadata["category"]
        assert meta.foreign_key is not None
        assert meta.nullable is True

    def test_db_nullable_overrides_type_hint(self):
        """Test db_nullable explicitly overrides nullable from type hint.

        Note: db_nullable applies to the FK column (author_id), not the virtual field (author).
        """

        class Author(Model):
            id: int | None = Field(default=None, db_pk=True)
            name: str

            class Meta:
                is_table = True

        class Article(Model):
            id: int | None = Field(default=None, db_pk=True)
            title: str
            # author_id column: NOT NULL in DB (db_nullable=False)
            # author field: optional in Python (| None for Pydantic)
            author: Author | None = Field(db_nullable=False, db_on_delete="CASCADE")

            class Meta:
                is_table = True

        registered_tables()

        meta = Article._db_meta.field_metadata["author"]
        assert meta.foreign_key is not None
        assert meta.foreign_key.nullable is False  # author_id column is NOT NULL
        assert meta.nullable is False  # ColumnMeta.nullable reflects DB column

    def test_db_nullable_on_regular_field(self):
        """Test db_nullable works on non-FK fields too."""

        class Item(Model):
            id: int | None = Field(default=None, db_pk=True)
            # str but db_nullable=True => NULL in DB
            name: str = Field(db_nullable=True)
            # str | None but db_nullable=False => NOT NULL in DB
            code: str | None = Field(db_nullable=False)

            class Meta:
                is_table = True

        registered_tables()

        name_meta = Item._db_meta.field_metadata["name"]
        assert name_meta.nullable is True  # db_nullable overrides required str

        code_meta = Item._db_meta.field_metadata["code"]
        assert code_meta.nullable is False  # db_nullable overrides optional

    def test_fk_column_name_can_be_overridden(self):
        """Test FK column name can be overridden with db_column."""

        class User(Model):
            id: int | None = Field(default=None, db_pk=True)
            name: str

            class Meta:
                is_table = True

        class Post(Model):
            id: int | None = Field(default=None, db_pk=True)
            title: str
            creator: User = Field(db_column="created_by")

            class Meta:
                is_table = True

        registered_tables()

        meta = Post._db_meta.field_metadata["creator"]
        assert meta.foreign_key.column_name == "created_by"

    def test_fk_on_delete_action(self):
        """Test FK on_delete action configuration."""

        class Parent(Model):
            id: int | None = Field(default=None, db_pk=True)

            class Meta:
                is_table = True

        class Child(Model):
            id: int | None = Field(default=None, db_pk=True)
            parent: Parent = Field(db_on_delete="CASCADE")

            class Meta:
                is_table = True

        registered_tables()

        meta = Child._db_meta.field_metadata["parent"]
        assert meta.foreign_key.on_delete == "CASCADE"

    def test_fk_on_update_action(self):
        """Test FK on_update action configuration."""

        class Parent(Model):
            id: int | None = Field(default=None, db_pk=True)

            class Meta:
                is_table = True

        class Child(Model):
            id: int | None = Field(default=None, db_pk=True)
            parent: Parent = Field(db_on_update="SET NULL")

            class Meta:
                is_table = True

        registered_tables()

        meta = Child._db_meta.field_metadata["parent"]
        assert meta.foreign_key.on_update == "SET NULL"


class TestReverseFKRelation:
    """Test reverse FK relation via Field(db_reverse_fk=...)."""

    def test_reverse_fk_field_stores_metadata(self):
        """Test Field(db_reverse_fk=...) stores relation metadata."""

        class Comment(Model):
            id: int | None = Field(default=None, db_pk=True)
            post_id: int = 0
            body: str = ""

            class Meta:
                is_table = True

        class Post(Model):
            id: int | None = Field(default=None, db_pk=True)
            title: str = ""
            # No default_factory - should be added automatically
            comments: list[Comment] = Field(db_reverse_fk="post_id")

            class Meta:
                is_table = True

        field = Post.model_fields["comments"]
        assert field.db_reverse_fk == "post_id"

    def test_reverse_fk_with_string_target(self):
        """Test reverse FK with list type hint."""

        class Reply(Model):
            id: int | None = Field(default=None, db_pk=True)
            message_id: int = 0

            class Meta:
                is_table = True

        class Message(Model):
            id: int | None = Field(default=None, db_pk=True)
            text: str = ""
            # No default_factory - should be added automatically
            replies: list[Reply] = Field(db_reverse_fk="message_id")

            class Meta:
                is_table = True

        field = Message.model_fields["replies"]
        assert field.db_reverse_fk == "message_id"

    def test_reverse_fk_auto_default_factory(self):
        """Test that default_factory=list is added automatically for db_reverse_fk fields."""

        class Item(Model):
            id: int | None = Field(default=None, db_pk=True)
            container_id: int = 0

            class Meta:
                is_table = True

        class Container(Model):
            id: int | None = Field(default=None, db_pk=True)
            # No default or default_factory specified
            items: list[Item] = Field(db_reverse_fk="container_id")

            class Meta:
                is_table = True

        # Check default_factory was added
        field = Container.model_fields["items"]
        assert field.default_factory is list

        # Check instances are isolated (each has own list)
        c1 = Container()
        c2 = Container()
        assert c1.items == []
        assert c2.items == []
        c1.items.append(Item())
        assert len(c1.items) == 1
        assert len(c2.items) == 0  # c2 should not be affected


class TestManyToManyRelation:
    """Test M2M relation via Field(db_m2m=True, db_through=...)."""

    def test_m2m_field_stores_metadata(self):
        """Test Field(db_m2m=True, db_through=...) stores relation metadata."""

        class Tag(Model):
            id: int | None = Field(default=None, db_pk=True)
            name: str = ""

            class Meta:
                is_table = True

        class PostTag(Model):
            id: int | None = Field(default=None, db_pk=True)
            post_id: int = 0
            tag_id: int = 0

            class Meta:
                is_table = True

        class Article(Model):
            id: int | None = Field(default=None, db_pk=True)
            title: str = ""
            tags: list[Tag] = Field(db_m2m=True, db_through="PostTag")

            class Meta:
                is_table = True

        field = Article.model_fields["tags"]
        assert field.db_m2m is True
        assert field.db_through == "PostTag"

    def test_m2m_with_model_through(self):
        """Test M2M with model class as through parameter."""

        class Skill(Model):
            id: int | None = Field(default=None, db_pk=True)
            name: str = ""

            class Meta:
                is_table = True

        class EmployeeSkill(Model):
            id: int | None = Field(default=None, db_pk=True)
            employee_id: int = 0
            skill_id: int = 0

            class Meta:
                is_table = True

        class Employee(Model):
            id: int | None = Field(default=None, db_pk=True)
            name: str = ""
            skills: list[Skill] = Field(db_m2m=True, db_through="EmployeeSkill")

            class Meta:
                is_table = True

        field = Employee.model_fields["skills"]
        assert field.db_m2m is True
        assert field.db_through == "EmployeeSkill"


class TestJoinRelations:
    """Test join operations with relations."""

    def test_join_generates_join_spec(self):
        """Test that join() generates proper join specification."""

        class Writer(Model):
            id: int | None = Field(default=None, db_pk=True)
            email: str = ""

            class Meta:
                is_table = True

        class Blog(Model):
            id: int | None = Field(default=None, db_pk=True)
            title: str = ""
            writer: Writer | None = None

            class Meta:
                is_table = True

        ir = Blog.objects.join("writer").to_ir()

        assert "joins" in ir
        assert len(ir["joins"]) == 1
        assert ir["joins"][0]["path"] == "writer"

    @pytest.mark.asyncio
    async def test_join_hydrates_related_models(self):
        """Test that join properly hydrates related models from dedup format."""

        class Creator(Model):
            id: int | None = Field(default=None, db_pk=True)
            email: str = ""

            class Meta:
                is_table = True

        class Story(Model):
            id: int | None = Field(default=None, db_pk=True)
            title: str = ""
            creator: Creator | None = None

            class Meta:
                is_table = True

        # Dedup format from Rust: [main_columns, main_rows, relations_map]
        dedup_result = (
            ["id", "title"],
            [[1, "Story 1"]],
            {
                "creator": {
                    "columns": ["id", "email"],
                    "data": {10: [10, "author@example.com"]},
                    "refs": [10],
                }
            },
        )

        stub = StubExecuteClient([dedup_result])
        stories = await Story.objects.join("creator").fetch_models(stub)

        assert len(stories) == 1
        assert stories[0].creator is not None
        assert stories[0].creator.email == "author@example.com"

    @pytest.mark.asyncio
    async def test_join_creates_separate_instances(self):
        """Test that join dedup shares instances for same PK.

        Rust encoder deduplicates related models by PK — rows with same
        PK reference the same entry in data map, Python creates one instance
        per unique PK.
        """

        class Publisher(Model):
            id: int | None = Field(default=None, db_pk=True)
            name: str = ""

            class Meta:
                is_table = True

        class Book(Model):
            id: int | None = Field(default=None, db_pk=True)
            title: str = ""
            publisher: Publisher | None = None

            class Meta:
                is_table = True

        # Dedup format: 5 books from 2 publishers, deduped by Rust
        dedup_result = (
            ["id", "title"],
            [
                [1, "Book 1"],
                [2, "Book 2"],
                [3, "Book 3"],
                [4, "Book 4"],
                [5, "Book 5"],
            ],
            {
                "publisher": {
                    "columns": ["id", "name"],
                    "data": {
                        1: [1, "Penguin"],
                        2: [2, "HarperCollins"],
                    },
                    "refs": [1, 1, 1, 2, 2],
                }
            },
        )

        stub = StubExecuteClient([dedup_result])
        books = await Book.objects.join("publisher").fetch_models(stub)

        assert len(books) == 5

        # Publisher instances are cached by PK - same publisher == same object
        assert books[0].publisher.name == "Penguin"
        assert books[3].publisher.name == "HarperCollins"

        # Same publisher ID -> same instance (dedup from Rust)
        assert books[0].publisher is books[1].publisher  # Both have publisher_id=1
        assert books[0].publisher is books[2].publisher  # Also publisher_id=1
        assert books[3].publisher is books[4].publisher  # Both have publisher_id=2

        # Different publishers -> different instances
        assert books[0].publisher is not books[3].publisher

        # Count unique instances - should be 2 (one per unique publisher PK)
        unique_publishers = set(id(book.publisher) for book in books)
        assert len(unique_publishers) == 2


class TestPrefetchRelations:
    """Test prefetch operations with relations."""

    def test_prefetch_lookup_preserves_nested_values_and_first_bound_object(self):
        from decimal import Decimal
        from types import SimpleNamespace

        from oxyde.core.wrapper import _prefetch_distinct
        from oxyde.exceptions import FieldLookupError

        first = [{"a": [float("nan"), None], "b": True}]
        equal = [{"b": True, "a": [Decimal("NaN"), None]}]
        different = [{"a": [float("nan"), None], "b": 1}]
        keys = _prefetch_distinct(
            [SimpleNamespace(code=value) for value in (first, None, equal, different)],
            "code",
        )
        assert len(keys) == 2 and keys[0] is first and keys[1] is different
        with pytest.raises(FieldLookupError, match="code"):
            _prefetch_distinct([SimpleNamespace(code=[[set()]])], "code")

    def test_prefetch_generates_prefetch_spec(self):
        """Test that prefetch() stores prefetch paths in QuerySet."""

        class Review(Model):
            id: int | None = Field(default=None, db_pk=True)
            product_id: int = 0
            rating: int = 0

            class Meta:
                is_table = True

        class Product(Model):
            id: int | None = Field(default=None, db_pk=True)
            name: str = ""
            reviews: list[Review] = Field(db_reverse_fk="product_id")

            class Meta:
                is_table = True

        query = Product.objects.prefetch("reviews")

        # Prefetch paths are stored on the QuerySet itself
        assert len(query._prefetch_paths) == 1
        assert "reviews" in query._prefetch_paths

    @pytest.mark.asyncio
    async def test_prefetch_populates_relation(self):
        """Test that prefetch properly populates relation."""

        class Note(Model):
            id: int | None = Field(default=None, db_pk=True)
            task_id: int = 0
            text: str = ""

            class Meta:
                is_table = True

        class Task(Model):
            id: int | None = Field(default=None, db_pk=True)
            title: str = ""
            notes: list[Note] = Field(db_reverse_fk="task_id")

            class Meta:
                is_table = True

        base_rows = [(["id", "title"], [[1, "Task 1"]])]
        note_rows = [(["id", "task_id", "text"], [[1, 1, "Note 1"]])]

        stub = StubExecuteClient(base_rows + note_rows)
        tasks = await Task.objects.prefetch("notes").fetch_models(stub)

        assert len(tasks) == 1
        assert len(tasks[0].notes) == 1
        assert tasks[0].notes[0].text == "Note 1"


class TestSelfReferentialRelations:
    """Test self-referential relations."""

    def test_self_referential_fk(self):
        """Test self-referential FK (e.g., parent-child)."""

        class TreeNode(Model):
            id: int | None = Field(default=None, db_pk=True)
            name: str = ""
            parent_id: int | None = None

            class Meta:
                is_table = True

        registered_tables()

        meta = TreeNode._db_meta.field_metadata
        assert "parent_id" in meta

    def test_self_referential_with_reverse_fk(self):
        """Test self-referential with reverse FK."""

        class Category(Model):
            id: int | None = Field(default=None, db_pk=True)
            name: str = ""
            parent_id: int | None = None
            children: list[Category] = Field(db_reverse_fk="parent_id")

            class Meta:
                is_table = True

        field = Category.model_fields["children"]
        assert field.db_reverse_fk == "parent_id"


class TestFKSerialization:
    """Test that FK model fields are excluded from INSERT/UPDATE serialization."""

    def test_fk_model_field_excluded_from_insert(self):
        """Author should not appear in INSERT data."""
        from oxyde.models.serializers import _dump_insert_data

        class Writer(Model):
            id: int | None = Field(default=None, db_pk=True)
            name: str = ""

            class Meta:
                is_table = True

        class Article(Model):
            id: int | None = Field(default=None, db_pk=True)
            title: str = ""
            writer: Writer | None = None

            class Meta:
                is_table = True

        registered_tables()

        article = Article(id=1, title="Test", writer_id=5)

        data = _dump_insert_data(article)

        # writer (FK model field) must NOT be in serialized data
        assert "writer" not in data
        # writer_id (real FK column) must be present
        assert data["writer_id"] == 5
        assert data["title"] == "Test"


class TestRelationValidation:
    """Test relation validation."""

    def test_join_requires_path(self):
        """Test that join() requires at least one path."""

        class SimpleModel(Model):
            id: int | None = Field(default=None, db_pk=True)

            class Meta:
                is_table = True

        with pytest.raises(ValueError):
            SimpleModel.objects.join()

    def test_prefetch_requires_path(self):
        """Test that prefetch() requires at least one path."""

        class SimpleModel(Model):
            id: int | None = Field(default=None, db_pk=True)

            class Meta:
                is_table = True

        with pytest.raises(ValueError):
            SimpleModel.objects.prefetch()


class TestDbFkParameter:
    """Test db_fk parameter for explicit FK target specification."""

    def test_db_fk_with_model_type_targets_pk_by_default(self):
        """Test FK to model type targets PK by default."""

        class Account(Model):
            id: int | None = Field(default=None, db_pk=True)
            name: str = ""

            class Meta:
                is_table = True

        class Profile(Model):
            id: int | None = Field(default=None, db_pk=True)
            account: Account = Field()

            class Meta:
                is_table = True

        registered_tables()

        meta = Profile._db_meta.field_metadata["account"]
        assert meta.foreign_key is not None
        assert meta.foreign_key.target_field == "id"
        assert meta.foreign_key.column_name == "account_id"

    def test_db_fk_with_model_type_targets_custom_field(self):
        """Test FK to model type can target non-PK field via db_fk."""

        class Tenant(Model):
            id: int | None = Field(default=None, db_pk=True)
            uuid: str = Field(db_unique=True)

            class Meta:
                is_table = True

        class Resource(Model):
            id: int | None = Field(default=None, db_pk=True)
            tenant: Tenant = Field(db_fk="uuid", db_on_delete="CASCADE")

            class Meta:
                is_table = True

        registered_tables()

        meta = Resource._db_meta.field_metadata["tenant"]
        assert meta.foreign_key is not None
        assert meta.foreign_key.target_field == "uuid"
        assert (
            meta.foreign_key.column_name == "tenant_uuid"
        )  # {field_name}_{target_field}
        assert meta.foreign_key.on_delete == "CASCADE"

    def test_db_fk_column_naming_with_uuid_pk(self):
        """Test FK column naming when target uses uuid as PK."""

        class Organization(Model):
            uuid: str = Field(db_pk=True)
            name: str = ""

            class Meta:
                is_table = True

        class Member(Model):
            id: int | None = Field(default=None, db_pk=True)
            org: Organization = Field()  # No db_fk - should auto-detect uuid as PK

            class Meta:
                is_table = True

        registered_tables()

        meta = Member._db_meta.field_metadata["org"]
        assert meta.foreign_key is not None
        assert meta.foreign_key.target_field == "uuid"
        assert meta.foreign_key.column_name == "org_uuid"  # {field_name}_{pk_field}


class TestM2MPrefetchExecution:
    """Test M2M prefetch execution (not just metadata)."""

    @pytest.mark.asyncio
    async def test_m2m_prefetch_deduplicates_target_ids_in_first_seen_order(self):
        """Shared targets are fetched once and attached to each linked post."""

        class Tag(Model):
            id: int | None = Field(default=None, db_pk=True)
            name: str = ""

            class Meta:
                is_table = True

        class Post(Model):
            id: int | None = Field(default=None, db_pk=True)
            title: str = ""
            tags: list[Tag] = Field(db_m2m=True, db_through="PostTag")

            class Meta:
                is_table = True

        validated = []

        class PostTag(Model):
            """Through model with proper FK fields (optional for validation)."""

            id: int | None = Field(default=None, db_pk=True)
            # FK fields optional so Pydantic accepts raw rows with just *_id
            post: Post | None = Field(default=None, db_on_delete="CASCADE")
            tag: Tag | None = Field(default=None, db_on_delete="CASCADE")

            @model_validator(mode="after")
            def record_link(self):
                validated.append(self.id)
                return self

            class Meta:
                is_table = True

        registered_tables()

        # Responses: 1) main posts, 2) through table links, 3) target tags
        post_rows = [(["id", "title"], [[1, "Post 1"], [2, "Post 2"], [3, "Post 3"]])]
        link_rows = [(["id", "post_id", "tag_id"], [
            [1, 1, 20], [2, 1, 10], [3, 2, 20], [4, 1, 20],
            [5, 1, None], [6, None, 30], [7, 2, 40],
        ])]
        tag_rows = [(["id", "name"], [[10, "python"], [20, "rust"], [30, "sql"]])]

        from oxyde.queries._result_set import MsgpackResultSet

        class NativeClient(StubExecuteClient):
            async def execute_rows(self, ir):
                self.calls.append(ir)
                return MsgpackResultSet(self.payloads.pop(0))

        stub = NativeClient(post_rows + link_rows + tag_rows)
        posts = await Post.objects.prefetch("tags").fetch_models(stub)

        assert validated == [1, 2, 3, 4, 5, 6, 7]
        assert len(stub.calls) == 3
        assert stub.calls[2]["filter_tree"]["value"] == [20, 10, 30, 40]
        assert {post.id: [tag.name for tag in post.tags] for post in posts} == {
            1: ["rust", "python", "rust"],
            2: ["rust"],
            3: [],
        }
        assert posts[0].tags[0] is posts[0].tags[2] is posts[1].tags[0]


class TestNestedJoinHydration:
    """Test nested JOIN hydration (multi-level)."""

    @pytest.mark.asyncio
    async def test_nested_join_hydrates_correctly(self):
        """Test that nested JOINs hydrate related models at multiple levels."""

        class Country(Model):
            id: int | None = Field(default=None, db_pk=True)
            name: str = ""

            class Meta:
                is_table = True

        class Profile(Model):
            id: int | None = Field(default=None, db_pk=True)
            bio: str = ""
            country: Country | None = None

            class Meta:
                is_table = True

        class User(Model):
            id: int | None = Field(default=None, db_pk=True)
            name: str = ""
            profile: Profile | None = None

            class Meta:
                is_table = True

        registered_tables()

        # Dedup format with nested joins: user -> profile -> country
        dedup_result = (
            ["id", "name"],
            [[1, "Alice"]],
            {
                "profile": {
                    "columns": ["id", "bio"],
                    "data": {10: [10, "Developer"]},
                    "refs": [10],
                },
                "profile__country": {
                    "columns": ["id", "name"],
                    "data": {100: [100, "USA"]},
                    "refs": [100],
                },
            },
        )

        stub = StubExecuteClient([dedup_result])

        # Build query with nested joins
        query = User.objects.join("profile").join("profile__country")
        users = await query.fetch_models(stub)

        assert len(users) == 1
        assert users[0].name == "Alice"
        assert users[0].profile is not None
        assert users[0].profile.bio == "Developer"
        assert users[0].profile.country is not None
        assert users[0].profile.country.name == "USA"
