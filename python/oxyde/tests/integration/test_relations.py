"""Integration tests for joins and prefetch (FK, reverse FK, M2M)."""
from __future__ import annotations

import pytest

from oxyde import Field, Model, execute_raw
from oxyde.models.registry import register_table

from .conftest import Author, Post, RenamedChild, RenamedParent, Tag


class ArrayKeyParent(Model):
    id: int | None = Field(default=None, db_pk=True, db_column="parent_pk")
    tags: list[str] = Field(db_unique=True)
    children: list[ArrayKeyChild] = Field(db_reverse_fk="parent_tags")
    labels: list[ArrayKeyLabel] = Field(db_m2m=True, db_through="ArrayKeyLink")

    class Meta:
        is_table = True
        table_name = "array_key_parents"


class ArrayKeyChild(Model):
    id: int | None = Field(default=None, db_pk=True)
    parent: ArrayKeyParent | None = Field(default=None, db_fk="tags")
    parent_tags: list[str] | None = None

    class Meta:
        is_table = True
        table_name = "array_key_children"


class ArrayKeyLabel(Model):
    id: int = Field(db_pk=True)
    code: list[str] = Field(db_unique=True)

    class Meta:
        is_table = True
        table_name = "array_key_labels"


class ArrayKeyLink(Model):
    id: int = Field(db_pk=True)
    parent: ArrayKeyParent | None = Field(default=None, db_fk="tags")
    parent_tags: list[str] | None = None
    label: ArrayKeyLabel | None = Field(default=None, db_fk="code")
    label_code: list[str] | None = None

    class Meta:
        is_table = True
        table_name = "array_key_links"


class TestJoin:
    @pytest.mark.asyncio
    async def test_join_fk(self, db):
        """Join Post → Author via FK."""
        posts = await Post.objects.join("author").order_by("id").all(using=db.name)
        assert len(posts) == 6

        assert posts[0].author is not None
        assert posts[0].author.name == "Alice"
        assert posts[2].author.name == "Bob"

    @pytest.mark.asyncio
    async def test_related_model_with_db_column_renames(self, db):
        """Joined rows hydrate a related model whose pk and list field set
        db_column (result columns are aliased by field name)."""
        rust = await RenamedParent.objects.create(
            name="rust", labels=["a", "b"], using=db.name
        )
        go = await RenamedParent.objects.create(name="go", labels=None, using=db.name)
        await RenamedChild.objects.create(name="r1", parent_id=rust.id, using=db.name)
        await RenamedChild.objects.create(name="r2", parent_id=rust.id, using=db.name)
        await RenamedChild.objects.create(name="g1", parent_id=go.id, using=db.name)

        children = await (
            RenamedChild.objects.join("parent").order_by("id").all(using=db.name)
        )
        assert [(c.name, c.parent.id, c.parent.labels) for c in children] == [
            ("r1", rust.id, ["a", "b"]),
            ("r2", rust.id, ["a", "b"]),
            ("g1", go.id, None),
        ]

        # Filtering through the FK joins the parent the same way.
        children = await (
            RenamedChild.objects.filter(parent__name="rust")
            .order_by("id")
            .all(using=db.name)
        )
        assert [c.name for c in children] == ["r1", "r2"]
        assert children[0].parent.labels == ["a", "b"]

    @pytest.mark.asyncio
    async def test_join_deduplicates_related_rows_referenced_by_an_array_key(self, db):
        register_table(ArrayKeyParent)
        register_table(ArrayKeyChild)
        # Declare the FK inline to avoid PostgreSQL's polymorphic array
        # comparison during ALTER TABLE's existing-row validation.
        await execute_raw(
            "CREATE TABLE array_key_parents "
            "(parent_pk BIGSERIAL PRIMARY KEY, tags TEXT[] NOT NULL UNIQUE)",
            using=db.name,
        )
        await execute_raw(
            "CREATE TABLE array_key_children "
            "(id BIGSERIAL PRIMARY KEY, parent_tags TEXT[] REFERENCES array_key_parents (tags))",
            using=db.name,
        )
        parent = await ArrayKeyParent.objects.create(
            tags=["rust", "python"], using=db.name
        )
        for _ in range(2):
            await ArrayKeyChild.objects.create(parent_tags=parent.tags, using=db.name)
        await ArrayKeyChild.objects.create(parent_tags=None, using=db.name)

        children = await (
            ArrayKeyChild.objects.join("parent").order_by("id").all(using=db.name)
        )
        assert len(children) == 3
        related = children[0].parent
        assert related is not None
        assert (related.id, related.tags) == (parent.id, parent.tags)
        assert children[1].parent is related
        assert children[2].parent is None


class TestPrefetch:
    @pytest.mark.asyncio
    async def test_array_foreign_keys_group_reverse_and_m2m_rows(self, db, monkeypatch):
        for model in (ArrayKeyParent, ArrayKeyChild, ArrayKeyLabel, ArrayKeyLink):
            register_table(model)
        for stmt in [
            "CREATE TABLE array_key_parents (parent_pk int PRIMARY KEY, tags text[] UNIQUE)",
            "CREATE TABLE array_key_children (id int PRIMARY KEY, parent_tags text[] REFERENCES array_key_parents(tags))",
            "CREATE TABLE array_key_labels (id int PRIMARY KEY, code text[] UNIQUE)",
            "CREATE TABLE array_key_links (id int PRIMARY KEY, parent_tags text[] REFERENCES array_key_parents(tags), label_code text[] REFERENCES array_key_labels(code))",
            "INSERT INTO array_key_parents VALUES (1, '{a,b}'), (2, '{}'), (3, '{b,a}')",
            "INSERT INTO array_key_children VALUES (1, '{a,b}'), (2, '{a,b}'), (3, NULL), (4, '{}')",
            "INSERT INTO array_key_labels VALUES (1, '{x,y}')",
            "INSERT INTO array_key_links VALUES (1, '{a,b}', '{x,y}'), (2, '{}', '{x,y}'), (3, '{a,b}', '{x,y}'), (4, '{b,a}', NULL)",
        ]:
            await execute_raw(stmt, client=db)

        bound = {}
        execute_rows = db.execute_rows

        async def capture(ir):
            if ir.get("filter_tree"):
                bound[ir["table"]] = ir["filter_tree"]["value"]
            return await execute_rows(ir)

        monkeypatch.setattr(db, "execute_rows", capture)
        parents = (
            await ArrayKeyParent.objects.order_by("id")
            .prefetch("children", "labels")
            .all(client=db)
        )
        assert [{child.id for child in p.children} for p in parents] == [
            {1, 2},
            {4},
            set(),
        ]
        assert [[label.id for label in p.labels] for p in parents] == [[1, 1], [1], []]
        assert parents[0].labels[0] is parents[0].labels[1] is parents[1].labels[0]
        assert bound == {
            "array_key_children": [["a", "b"], [], ["b", "a"]],
            "array_key_links": [["a", "b"], [], ["b", "a"]],
            "array_key_labels": [["x", "y"]],
        }

    @pytest.mark.asyncio
    async def test_prefetch_one_to_many(self, db):
        """Prefetch Author → Posts (one-to-many)."""
        authors = await (
            Author.objects.prefetch("posts").order_by("id").all(using=db.name)
        )
        assert len(authors) == 3

        alice = authors[0]
        assert alice.name == "Alice"
        assert len(alice.posts) == 2
        assert {p.title for p in alice.posts} == {"Rust Patterns", "Async Python"}

        charlie = authors[2]
        assert len(charlie.posts) == 2

    @pytest.mark.asyncio
    async def test_prefetch_with_filter(self, db):
        """Prefetch comments only for filtered posts."""
        posts = await (
            Post.objects.filter(id=1).prefetch("comments").all(using=db.name)
        )
        assert len(posts) == 1
        assert len(posts[0].comments) == 2
        bodies = {c.body for c in posts[0].comments}
        assert bodies == {"Great read!", "Thanks for sharing"}

    @pytest.mark.asyncio
    async def test_prefetch_m2m(self, db):
        """Prefetch Post → Tags via M2M through PostTag."""
        posts = await (
            Post.objects.filter(id__in=[1, 2, 3])
            .prefetch("tags")
            .order_by("id")
            .all(using=db.name)
        )
        assert len(posts) == 3

        rust_patterns = posts[0]
        tag_names = {t.name for t in rust_patterns.tags}
        assert tag_names == {"Python", "Rust"}

        async_python = posts[1]
        assert {t.name for t in async_python.tags} == {"Python"}

        quantum = posts[2]
        assert {t.name for t in quantum.tags} == {"SQL"}


class RequiredPost(Model):
    id: int = Field(db_pk=True)
    tags: list[Tag] = Field(db_m2m=True, db_through="RequiredPostTag")

    class Meta:
        is_table = True
        table_name = "posts"


class RequiredPostTag(Model):
    id: int = Field(db_pk=True)
    article: RequiredPost = Field(db_column="post_id")
    label: Tag = Field(db_column="tag_id")

    class Meta:
        is_table = True
        table_name = "post_tags"


@pytest.mark.asyncio
async def test_prefetch_required_foreign_keys_projects_stored_columns(db, monkeypatch):
    for model in (Tag, RequiredPost, RequiredPostTag):
        register_table(model, overwrite=True)
    await execute_raw("INSERT INTO post_tags (post_id, tag_id) VALUES (1, 1)", client=db)
    link_queries = []
    execute_rows = db.execute_rows

    async def capture(ir):
        if ir["table"] == "post_tags":
            link_queries.append(ir["cols"])
        return await execute_rows(ir)

    monkeypatch.setattr(db, "execute_rows", capture)
    posts = await RequiredPost.objects.prefetch("tags").order_by("id").all(client=db)
    assert link_queries == [["post_id", "tag_id"]]
    first_ids = [tag.id for tag in posts[0].tags]
    assert len(first_ids) == 3 and first_ids.count(1) == 2 and 2 in first_ids
    shared = posts[1].tags[0]
    assert all(tag is shared for tag in posts[0].tags if tag.id == shared.id)
    assert posts[-1].tags == []


class CollatedParent(Model):
    code: str
    children: list[CollatedChild] = Field(db_reverse_fk="parent")
    labels: list[CollatedLabel] = Field(db_m2m=True, db_through="CollatedLink")

    class Meta:
        is_table = True
        table_name = "collated_parents"
        primary_key = ("code",)


class CollatedLabel(Model):
    code: str

    class Meta:
        is_table = True
        table_name = "collated_labels"
        primary_key = ("code",)


class CollatedChild(Model):
    id: int = Field(db_pk=True)
    parent: CollatedParent | None = None

    class Meta:
        is_table = True
        table_name = "collated_children"


class CollatedLink(Model):
    id: int = Field(db_pk=True)
    parent: CollatedParent | None = None
    label: CollatedLabel | None = None

    class Meta:
        is_table = True
        table_name = "collated_links"


@pytest.mark.asyncio
@pytest.mark.parametrize("case_insensitive", [True, False])
async def test_prefetch_uses_database_equality_for_collated_keys(db, case_insensitive):
    for model in (CollatedParent, CollatedLabel, CollatedChild, CollatedLink):
        register_table(model, overwrite=True)
    assert CollatedParent._db_meta.pk_field is None
    fk = CollatedChild._db_meta.field_metadata["parent"].foreign_key
    assert fk is not None and fk.target_field == "code"
    parent_collation = "bench_ci" if case_insensitive else '"C"'
    child_collation = "bench_ci" if case_insensitive else "bench_de"
    parent_ref = "abc" if case_insensitive else "ABC"
    repeated_ref = "aBc" if case_insensitive else "ABC"
    target_ref = "target" if case_insensitive else "TARGET"
    second_ref = "dEf" if case_insensitive else "DEF"
    for stmt in [
        "CREATE COLLATION bench_ci (provider=icu,locale='und-u-ks-level2',deterministic=false)",
        "CREATE COLLATION bench_de (provider=icu,locale='de-u-ks-level2')",
        f"CREATE TABLE collated_parents (code text COLLATE {parent_collation} PRIMARY KEY)",
        f"CREATE TABLE collated_labels (code text COLLATE {parent_collation} PRIMARY KEY)",
        f"CREATE TABLE collated_children (id bigint PRIMARY KEY, parent_code text COLLATE {child_collation} REFERENCES collated_parents(code))",
        f"CREATE TABLE collated_links (id bigint PRIMARY KEY, parent_code text COLLATE {child_collation} REFERENCES collated_parents(code), label_code text COLLATE {child_collation} REFERENCES collated_labels(code))",
        "INSERT INTO collated_parents VALUES ('ABC'),('DEF')",
        "INSERT INTO collated_labels VALUES ('TARGET')",
        f"INSERT INTO collated_children VALUES (1,'{parent_ref}'),(2,NULL)",
        f"INSERT INTO collated_links VALUES (1,'{parent_ref}','{target_ref}'),(2,'{repeated_ref}','{target_ref}'),(3,'{second_ref}',NULL)",
    ]:
        await execute_raw(stmt, client=db)

    class BytesOnlyClient:
        async def execute(self, ir):
            return await db.execute(ir)

    for client in (db, BytesOnlyClient()):
        parents = (
            await CollatedParent.objects.prefetch("children", "labels")
            .order_by("code")
            .all(client=client)
        )
        first, last = parents
        assert first.code == "ABC" and [child.id for child in first.children] == [1]
        assert getattr(first.children[0], "parent_code") == parent_ref
        assert [label.code for label in first.labels] == ["TARGET", "TARGET"]
        assert first.labels[0] is first.labels[1]
        assert last.code == "DEF" and last.children == [] and last.labels == []
