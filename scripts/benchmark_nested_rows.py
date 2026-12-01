"""Measure ORM reads against a dedicated PostgreSQL 18 instance.

Use the project's Python environment and a release build. Run `join`,
`flat-join`, `flat-chain`, `prefetch`, or `text-prefetch` as the first argument.
Use `release-reads` for the standard workloads in the changelog comparison.
Add `--compare LABEL=PATH` for each baseline. PATH contains the baseline's
`oxyde` package and its built extension. Use `--trials 6` for a balanced
comparison of the current build and two baselines.

For a 50,000-author prefetch, use `--authors 50000 --requests 1` and
`--authors-per-batch 8191`. Eight posts per author produce 65,528 bind
parameters in the comment query, just below the driver limit of 65,535.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import resource
import subprocess
import sys
from dataclasses import asdict, dataclass
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from statistics import median
from time import perf_counter

from oxyde import Field, Model
from oxyde.db import AsyncDatabase
from oxyde.models.registry import register_table
from oxyde.queries.raw import execute_raw


def load_fixtures() -> None:
    # Wheels exclude the integration fixtures. Use the same models for every
    # build, including comparisons against a package extracted from a wheel.
    tests = Path(__file__).resolve().parents[1] / "python" / "oxyde" / "tests"
    spec = spec_from_file_location("oxyde.tests", tests / "__init__.py")
    assert spec is not None and spec.loader is not None
    package = module_from_spec(spec)
    sys.modules[spec.name] = package
    spec.loader.exec_module(package)


@dataclass(frozen=True)
class Workload:
    kind: str
    authors: int
    requests: int
    authors_per_batch: int | None = None

    @property
    def name(self) -> str:
        return (
            f"{self.kind}-{self.authors}"
            if self.kind in ("join", "flat-join", "prefetch")
            else self.kind
        )


RELEASE_READS = (
    Workload("text-prefetch", 0, 30),
    Workload("join", 500, 35),
    Workload("flat-join", 500, 35),
    Workload("flat-chain", 0, 13),
    Workload("join", 50_000, 1),
    Workload("prefetch", 50_000, 1, 8191),
)


class ChainNode(Model):
    id: int = Field(db_pk=True)
    label: str
    parent: ChainNode | None = None

    class Meta:
        is_table = True
        table_name = "bench_chain_nodes"


async def seed(db: AsyncDatabase, workloads: tuple[Workload, ...]) -> None:
    from oxyde.tests.integration.conftest import _ensure_tables

    authors = max(w.authors for w in workloads)
    if authors:
        await _ensure_tables(db)
        for sql in (
            f"INSERT INTO authors (id,name,email) SELECT i,'author',i::text FROM generate_series(1,{authors}) i",
            f"INSERT INTO posts (id,author_id,title) SELECT i,1+(i-1)/8,'post' FROM generate_series(1,{authors * 8}) i",
            f"INSERT INTO comments (id,post_id,body) SELECT i,1+(i-1)/8,'comment' FROM generate_series(1,{authors * 64}) i",
        ):
            await execute_raw(sql, client=db)
    if any(w.kind == "flat-chain" for w in workloads):
        await execute_raw(
            "CREATE TABLE bench_chain_nodes (id bigint PRIMARY KEY, label text, parent_id bigint)",
            client=db,
        )
        await execute_raw(
            "INSERT INTO bench_chain_nodes SELECT i,'node',CASE WHEN i > 1 THEN 1+(i-2)/8 END FROM generate_series(1,64000) i",
            client=db,
        )
    if any(w.kind == "text-prefetch" for w in workloads):
        for sql in (
            'CREATE TABLE collated_parents (code text COLLATE "C" PRIMARY KEY)',
            'CREATE TABLE collated_children (id bigint PRIMARY KEY, parent_code text COLLATE "C" REFERENCES collated_parents(code))',
            "INSERT INTO collated_parents SELECT i::text FROM generate_series(1,1000) i",
            "INSERT INTO collated_children SELECT i, ((i-1)%1000+1)::text FROM generate_series(1,40000) i",
        ):
            await execute_raw(sql, client=db)
    await execute_raw("ANALYZE", client=db)
    await execute_raw("CREATE EXTENSION pg_prewarm", client=db)


async def measure(
    url: str, workload: Workload, fixture_authors: int
) -> dict[str, float]:
    from oxyde.tests.integration.conftest import Author, Comment
    from oxyde.tests.integration.test_relations import CollatedChild, CollatedParent

    kind = workload.kind
    if kind == "text-prefetch":
        for model in (CollatedParent, CollatedChild):
            register_table(model, overwrite=True)
        query = CollatedParent.objects.prefetch("children").order_by("code")
        expected_count = 1_000
    elif kind == "flat-chain":
        register_table(ChainNode, overwrite=True)
        query = ChainNode.objects.join("__".join(["parent"] * 8)).order_by("id")
        expected_count = 64_000
    elif kind == "prefetch":
        query = Author.objects.prefetch("posts__comments").order_by("id")
        expected_count = workload.authors
    else:
        query = Comment.objects.join("post__author").order_by("id")
        expected_count = workload.authors * 64
    if workload.authors and workload.authors < fixture_authors:
        query = query.filter(id__lte=expected_count)

    durations_ms = []
    async with AsyncDatabase(url, name="nested") as db:
        for _ in range(workload.requests):
            start_time = perf_counter()
            if kind.startswith("flat-"):
                rows = await query.fetch_rows(db)
            elif (batch_size := workload.authors_per_batch) is None:
                rows = await query.all(client=db)
            else:
                # Keep every completed batch live so the peak includes the full graph.
                rows = []
                for start in range(0, workload.authors, batch_size):
                    batch = query.filter(id__gt=start, id__lte=start + batch_size)
                    rows.extend(await batch.all(client=db))
            durations_ms.append(1000 * (perf_counter() - start_time))

            assert len(rows) == expected_count
            for index in (0, len(rows) // 2, len(rows) - 1):
                row = rows[index]
                expected = index + 1
                if kind == "text-prefetch":
                    assert isinstance(row, CollatedParent)
                    assert len(row.children) == 40
                    assert all(
                        getattr(child, "parent_code") == row.code
                        for child in row.children
                    )
                elif kind == "flat-chain":
                    assert isinstance(row, dict)
                    ancestor: int | None = expected
                    assert row["id"] == ancestor
                    for depth in range(1, 9):
                        ancestor = (
                            1 + (ancestor - 2) // 8
                            if ancestor is not None and ancestor > 1
                            else None
                        )
                        assert row["parent__" * depth + "id"] == ancestor
                elif kind == "flat-join":
                    assert isinstance(row, dict)
                    assert row["id"] == expected
                    assert row["post__id"] == 1 + index // 8
                    assert row["post__author__id"] == 1 + index // 64
                elif kind == "prefetch":
                    assert isinstance(row, Author) and row.id == expected
                    assert sorted(post.id or 0 for post in row.posts) == list(
                        range(8 * index + 1, 8 * index + 9)
                    )
                    for post in row.posts:
                        assert post.id is not None
                        assert sorted(
                            comment.id or 0 for comment in post.comments
                        ) == list(range(8 * post.id - 7, 8 * post.id + 1))
                else:
                    assert isinstance(row, Comment) and row.id == expected
                    assert row.post is not None and row.post.author is not None
                    assert row.post.id == 1 + index // 8
                    assert row.post.author.id == 1 + index // 64
            del row, rows
        peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    # macOS reports bytes, Linux reports KiB.
    rss_mib = peak / (1024**2 if sys.platform == "darwin" else 1024)
    return {"latency_ms": median(durations_ms), "peak_mib": rss_mib}


async def run_session(
    url: str,
    workloads: tuple[Workload, ...],
    builds: list[tuple[str, str | None]],
    trials: int,
) -> None:
    fixture_authors = max(w.authors for w in workloads)
    async with AsyncDatabase(url, name="benchmark_setup") as db:
        await seed(db, workloads)
        version = await execute_raw("SHOW server_version", client=db)
        print(
            f"Fixture seeded and analyzed on PostgreSQL {version[0]['server_version']}",
            flush=True,
        )
        for workload in workloads:
            samples: dict[str, list[dict[str, float]]] = {
                name: [] for name, _ in builds
            }
            for trial in range(trials):
                # Rotate build positions and reverse direction for the second
                # cycle with three or more builds to balance predecessor order.
                cycle, offset = divmod(trial, len(builds))
                order = builds[::-1] if len(builds) > 2 and cycle % 2 else builds
                for name, path in order[offset:] + order[:offset]:
                    # Warm the same heap and index pages in the server before each
                    # worker. Setup and warm-up run outside the measured process.
                    await execute_raw(
                        "SELECT pg_prewarm(oid, 'read') FROM pg_class "
                        "WHERE relnamespace = 'public'::regnamespace "
                        "AND relkind IN ('r', 'i') ORDER BY relname",
                        client=db,
                    )
                    env = dict(os.environ)
                    if path is not None:
                        env["PYTHONPATH"] = path
                    env["OXYDE_BENCHMARK_WORKER"] = json.dumps(
                        [url, asdict(workload), fixture_authors]
                    )
                    worker = subprocess.run(
                        [sys.executable, __file__],
                        env=env,
                        stdout=subprocess.PIPE,
                        text=True,
                        check=True,
                    )
                    sample = json.loads(worker.stdout)
                    samples[name].append(sample)
                    print(
                        f"{workload.name} trial {trial + 1} {name} "
                        f"{sample['latency_ms']:.3f} ms {sample['peak_mib']:.3f} MiB",
                        flush=True,
                    )
            for name, results in samples.items():
                latency = median(sample["latency_ms"] for sample in results)
                rss = median(sample["peak_mib"] for sample in results)
                print(
                    f"{workload.name} median {name} {latency:.3f} ms {rss:.3f} MiB",
                    flush=True,
                )


def main() -> None:
    from testcontainers.postgres import PostgresContainer

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "workload",
        choices=(
            "release-reads",
            "join",
            "flat-join",
            "flat-chain",
            "prefetch",
            "text-prefetch",
        ),
    )
    parser.add_argument("--authors", type=int, default=500)
    parser.add_argument("--requests", type=int, default=35)
    parser.add_argument("--authors-per-batch", type=int)
    parser.add_argument("--trials", type=int, default=1)
    parser.add_argument("--compare", action="append", default=[], metavar="LABEL=PATH")
    args = parser.parse_args()
    if min(args.authors, args.requests, args.trials) < 1:
        parser.error("--authors, --requests, and --trials must be positive")
    if args.authors_per_batch is not None and (
        args.workload != "prefetch" or args.authors_per_batch < 1
    ):
        parser.error("--authors-per-batch requires prefetch and a positive batch size")

    builds: list[tuple[str, str | None]] = [("current", None)]
    for comparison in args.compare:
        name, _, path = comparison.partition("=")
        if not name or not path or not (Path(path) / "oxyde").is_dir():
            parser.error("--compare expects LABEL=PATH with an oxyde package in PATH")
        if any(name == label for label, _ in builds):
            parser.error(f"duplicate build label {name!r}")
        builds.append((name, path))

    authors = 0 if args.workload in ("flat-chain", "text-prefetch") else args.authors
    workloads = (
        RELEASE_READS
        if args.workload == "release-reads"
        else (Workload(args.workload, authors, args.requests, args.authors_per_batch),)
    )
    with PostgresContainer("postgres:18-alpine") as pg:
        url = pg.get_connection_url().replace("postgresql+psycopg2:", "postgresql:")
        asyncio.run(run_session(url, workloads, builds, args.trials))


if __name__ == "__main__":
    load_fixtures()
    if worker := os.environ.get("OXYDE_BENCHMARK_WORKER"):
        url, values, fixture_authors = json.loads(worker)
        print(
            json.dumps(asyncio.run(measure(url, Workload(**values), fixture_authors)))
        )
    else:
        main()
