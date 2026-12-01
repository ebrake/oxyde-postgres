"""Measure peak client RSS for two-hop ORM reads in a fresh PostgreSQL 18 container.

Run with the project's Python environment and a release build, for example
`python scripts/benchmark_nested_rows.py prefetch` or use `join`.
For 50,000 authors, add `--authors 50000 --requests 1`. On the prefetch path
add `--authors-per-batch 8191`. Eight posts per author produce 65,528 bind
parameters in the comment query, just below the driver limit of 65,535.
"""

import argparse
import asyncio
import resource
import sys
from statistics import median
from time import perf_counter

from testcontainers.postgres import PostgresContainer

from oxyde.db import AsyncDatabase
from oxyde.queries.raw import execute_raw
from oxyde.tests.integration.conftest import Author, Comment, Post, _ensure_tables


async def run(
    url: str, kind: str, authors: int, requests: int, authors_per_batch: int | None
) -> None:
    posts = authors * 8
    comments = posts * 8
    async with AsyncDatabase(url, name="nested") as db:
        await _ensure_tables(db)
        for sql in (
            f"INSERT INTO authors (id,name,email) SELECT i,'author',i::text FROM generate_series(1,{authors}) i",
            f"INSERT INTO posts (id,author_id,title) SELECT i,1+(i-1)/8,'post' FROM generate_series(1,{posts}) i",
            f"INSERT INTO comments (id,post_id,body) SELECT i,1+(i-1)/8,'comment' FROM generate_series(1,{comments}) i",
        ):
            await execute_raw(sql, client=db)
        if kind == "prefetch":
            query = Author.objects.prefetch("posts__comments").order_by("id")
        elif kind == "join":
            query = Comment.objects.join("post__author").order_by("id")
        else:
            raise ValueError(kind)
        durations_ms = []
        for _ in range(requests):
            start_time = perf_counter()
            if authors_per_batch is None:
                rows = await query.all(client=db)
            else:
                # The fixture has contiguous IDs. Keep every completed batch live
                # so the high-water mark includes the full hydrated graph.
                rows = []
                for start in range(0, authors, authors_per_batch):
                    batch = query.filter(
                        id__gt=start, id__lte=start + authors_per_batch
                    )
                    rows.extend(await batch.all(client=db))
            durations_ms.append(1000 * (perf_counter() - start_time))
            if kind == "prefetch":
                assert len(rows) == authors
                for expected, author in enumerate(rows, 1):
                    assert isinstance(author, Author) and author.id == expected
                    assert sorted(p.id or 0 for p in author.posts) == list(
                        range(8 * expected - 7, 8 * expected + 1)
                    )
                    for post in author.posts:
                        assert post.id is not None
                        assert sorted(c.id or 0 for c in post.comments) == list(
                            range(8 * post.id - 7, 8 * post.id + 1)
                        )
            else:
                assert len(rows) == comments
                for expected, comment in enumerate(rows, 1):
                    assert isinstance(comment, Comment) and comment.id == expected
                    assert isinstance(comment.post, Post)
                    assert isinstance(comment.post.author, Author)
                    assert comment.post.id == 1 + (expected - 1) // 8
                    assert comment.post.author.id == 1 + (expected - 1) // 64
            del rows
        print(f"{kind}: {median(durations_ms):.3f} ms per graph hydration")
        peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        # macOS reports bytes, Linux reports KiB.
        print(
            f"{kind}: {peak / (1024**2 if sys.platform == 'darwin' else 1024):.6f} MiB peak RSS"
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("workload", choices=("join", "prefetch"))
    parser.add_argument("--authors", type=int, default=500)
    parser.add_argument("--requests", type=int, default=35)
    parser.add_argument(
        "--authors-per-batch", type=int, help="prefetch in batches of this many authors"
    )
    args = parser.parse_args()
    if args.authors < 1 or args.requests < 1:
        parser.error("--authors and --requests must be positive")
    if args.authors_per_batch is not None and (
        args.workload != "prefetch" or args.authors_per_batch < 1
    ):
        parser.error("--authors-per-batch requires prefetch and a positive batch size")
    with PostgresContainer("postgres:18-alpine") as pg:
        url = pg.get_connection_url().replace("postgresql+psycopg2:", "postgresql:")
        asyncio.run(
            run(url, args.workload, args.authors, args.requests, args.authors_per_batch)
        )
