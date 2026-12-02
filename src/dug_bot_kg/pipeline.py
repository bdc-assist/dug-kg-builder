"""Parallel, bounded-memory build: the same graph as ``KGBuilder.build`` + ``write``.

1. Map: folders are split into contiguous chunks. A worker process builds each
   chunk with its own ``KGBuilder`` and appends the chunk's nodes and edges to
   shard files, hash-partitioned by id into ``buckets``.
2. Merge: each bucket is loaded on its own, and the records for every id are
   folded in chunk order with ``merge_node`` / ``merge_edge``. Those folds are
   associative, so the result matches one sequential pass over all folders.
3. Write: the sorted buckets are k-way merged into ``nodes.jsonl`` and
   ``edges.jsonl``, so peak memory is one bucket per process, not the whole graph.
4. Enrich: graph-wide fields (``enrich.py``) are added in two streaming passes.
"""

import heapq
import logging
import os
import shutil
import time
import zlib
from collections import Counter
from collections.abc import Iterable
from concurrent.futures import ProcessPoolExecutor, as_completed
from contextlib import ExitStack
from pathlib import Path

import orjson

from . import biolink, enrich
from .build import (
    CONCEPTS_FILE,
    ELEMENTS_FILE,
    KGBuilder,
    crawl_folders,
    edge_line,
    edge_sort_key,
    merge_edge,
    merge_node,
    node_line,
    specific_categories,
)

logger = logging.getLogger(__name__)

SHARDS_DIR = "_shards"
DEFAULT_CHUNK_BYTES = 64 * 1024 * 1024
MAX_CHUNK_FOLDERS = 200
CHUNKS_PER_WORKER = 4
DEFAULT_BUCKETS = 64


def bucket_of(record_id: str, buckets: int) -> int:
    # zlib.crc32 is stable across processes; hash() is salted per process.
    return zlib.crc32(record_id.encode()) % buckets


def folder_bytes(folder: Path) -> int:
    return sum((folder / name).stat().st_size for name in (ELEMENTS_FILE, CONCEPTS_FILE)
               if (folder / name).is_file())


def plan_chunks(folders: list[Path], chunk_bytes: int) -> list[tuple[list[Path], int]]:
    """Split folders, in order, into chunks of about ``chunk_bytes`` of input each."""
    chunks, current, size = [], [], 0
    for folder in folders:
        current.append(folder)
        size += folder_bytes(folder)
        if size >= chunk_bytes or len(current) >= MAX_CHUNK_FOLDERS:
            chunks.append((current, size))
            current, size = [], 0
    if current:
        chunks.append((current, size))
    return chunks


# -- map ----------------------------------------------------------------------

def write_shards(shard_dir: Path, kind: str, chunk_index: int, records: Iterable[dict], buckets: int) -> None:
    """Append a chunk's records to this process's shard file for each bucket."""
    lines: dict[int, list[bytes]] = {}
    for record in records:
        lines.setdefault(bucket_of(record["id"], buckets), []).append(
            orjson.dumps([chunk_index, record], option=orjson.OPT_APPEND_NEWLINE))
    for bucket, bucket_lines in lines.items():
        # One file per process, so concurrent workers never append to the same file.
        with open(shard_dir / f"{kind}.{bucket:03d}.{os.getpid()}.jsonl", "ab") as stream:
            stream.writelines(bucket_lines)


def build_chunk(shard_dir: Path, buckets: int, chunk_index: int, folders: list[Path]) -> tuple[int, Counter, list[str]]:
    builder = KGBuilder()
    for folder in folders:
        builder.add_folder_or_record_failure(folder)
    write_shards(shard_dir, "nodes", chunk_index, builder.nodes.values(), buckets)
    write_shards(shard_dir, "edges", chunk_index, builder.edges.values(), buckets)
    return chunk_index, builder.stats, builder.failed_folders


# -- merge --------------------------------------------------------------------

def _fold(shard_paths: list[Path], merge) -> dict[str, tuple[dict, int]]:
    """Fold every record of a bucket in chunk order; returns id -> (record, chunks seen)."""
    records: dict[str, list[tuple[int, dict]]] = {}
    for path in shard_paths:
        with open(path, "rb") as stream:
            for line in stream:
                chunk_index, record = orjson.loads(line)
                records.setdefault(record["id"], []).append((chunk_index, record))
    folded = {}
    for record_id, versions in records.items():
        versions.sort(key=lambda version: version[0])
        first = versions[0][1]
        for _, record in versions[1:]:
            merge(first, record)
        folded[record_id] = (first, len(versions))
    return folded


def merge_edge_bucket(shard_dir: Path, bucket: int) -> tuple[Path, set[str], Counter]:
    edges = _fold(sorted(shard_dir.glob(f"edges.{bucket:03d}.*.jsonl")), merge_edge)
    out = shard_dir / f"merged-edges.{bucket:03d}.jsonl"
    has_part_subjects = set()
    by_predicate = Counter()
    with open(out, "wb") as stream:
        for edge, _ in sorted(edges.values(), key=lambda item: edge_sort_key(item[0])):
            stream.write(edge_line(edge))
            by_predicate[edge["predicate"]] += 1
            if edge["predicate"] == biolink.HAS_PART:
                has_part_subjects.add(edge["subject"])
    return out, has_part_subjects, by_predicate


def merge_node_bucket(shard_dir: Path, bucket: int, wanted: set[str]) -> tuple[Path, set[str], int, int]:
    """Merge one node bucket; also report which ``wanted`` ids exist (for placeholder studies)."""
    nodes = _fold(sorted(shard_dir.glob(f"nodes.{bucket:03d}.*.jsonl")), merge_node)
    out = shard_dir / f"merged-nodes.{bucket:03d}.jsonl"
    # A variable met in k chunks was a duplicate in k - 1 of them (within-chunk ones are counted by KGBuilder).
    duplicate_variables = conflicts = 0
    with open(out, "wb") as stream:
        for node_id in sorted(nodes):
            node, chunks_seen = nodes[node_id]
            stream.write(node_line(node))
            conflicts += len(specific_categories(node)) > 1
            if node["category"] == [biolink.STUDY_VARIABLE]:
                duplicate_variables += chunks_seen - 1
    return out, wanted & nodes.keys(), duplicate_variables, conflicts


def kway_merge(paths: list[Path], out: Path, key) -> None:
    with ExitStack() as stack, open(out, "wb") as target:
        streams = [stack.enter_context(open(path, "rb")) for path in paths]
        target.writelines(heapq.merge(*streams, key=lambda line: key(orjson.loads(line))))


# -- driver -------------------------------------------------------------------

def run(crawl_dirs: list[Path], out_dir: Path, workers: int = os.cpu_count() or 1,
        chunk_bytes: int = DEFAULT_CHUNK_BYTES, buckets: int = DEFAULT_BUCKETS,
        node_types: dict[str, list[str]] | None = None) -> dict:
    started = time.monotonic()
    out_dir.mkdir(parents=True, exist_ok=True)
    shard_dir = out_dir / SHARDS_DIR
    shutil.rmtree(shard_dir, ignore_errors=True)
    shard_dir.mkdir()

    folders = list(crawl_folders(crawl_dirs))
    # Small inputs still get several chunks per worker, so every core has work.
    input_bytes = sum(map(folder_bytes, folders))
    chunks = plan_chunks(folders, max(1, min(chunk_bytes, input_bytes // (workers * CHUNKS_PER_WORKER))))
    total_bytes = sum(size for _, size in chunks)
    logger.info("%d folders, %.2f GB, %d chunks, %d workers", len(folders), total_bytes / 1e9,
                len(chunks), workers)
    biolink.category_for("named thing")  # load the Biolink schema once here so forked workers inherit it

    stats: Counter = Counter()
    failed: dict[int, list[str]] = {}
    with ProcessPoolExecutor(workers) as pool:
        # Biggest chunks first so the tail is short; results are merged by chunk index, not arrival.
        order = sorted(range(len(chunks)), key=lambda i: -chunks[i][1])
        futures = {pool.submit(build_chunk, shard_dir, buckets, i, chunks[i][0]): chunks[i][1] for i in order}
        done_bytes = done_folders = 0
        last_log = time.monotonic()
        for done, future in enumerate(as_completed(futures), 1):
            chunk_index, chunk_stats, chunk_failed = future.result()
            stats.update(chunk_stats)
            failed[chunk_index] = chunk_failed
            done_bytes += futures[future]
            done_folders += len(chunks[chunk_index][0])
            if time.monotonic() - last_log > 30 or done == len(chunks):
                last_log = time.monotonic()
                elapsed = last_log - started
                rate = done_bytes / max(elapsed, 1e-9)
                logger.info("map %d/%d chunks, %d/%d folders, %.2f/%.2f GB, %.1f MB/s, ETA %.0fs, %d failed",
                            done, len(chunks), done_folders, len(folders), done_bytes / 1e9,
                            total_bytes / 1e9, rate / 1e6, (total_bytes - done_bytes) / max(rate, 1e-9),
                            sum(map(len, failed.values())))

        logger.info("merging %d buckets", buckets)
        edge_results = list(pool.map(merge_edge_bucket, [shard_dir] * buckets, range(buckets)))
        has_part_subjects = set().union(*(subjects for _, subjects, _ in edge_results))
        node_results = list(pool.map(merge_node_bucket, [shard_dir] * buckets, range(buckets),
                                     [has_part_subjects] * buckets))

    # Variables can name a parent study whose DugStudy object was never crawled.
    existing = set().union(*(found for _, found, _, _ in node_results))
    placeholders = sorted(has_part_subjects - existing)
    placeholder_path = shard_dir / "merged-nodes.placeholders.jsonl"
    with open(placeholder_path, "wb") as stream:
        stream.writelines(node_line({"id": study_id, "category": [biolink.STUDY]}) for study_id in placeholders)
    stats["placeholder_studies"] = len(placeholders)
    stats["duplicate_variable_objects"] += sum(duplicates for _, _, duplicates, _ in node_results)
    stats["concept_category_conflicts"] = sum(conflicts for *_, conflicts in node_results)

    logger.info("writing nodes.jsonl and edges.jsonl")
    kway_merge([path for path, *_ in node_results] + [placeholder_path], out_dir / "nodes.jsonl",
               key=lambda node: node["id"])
    kway_merge([path for path, *_ in edge_results], out_dir / "edges.jsonl", key=edge_sort_key)
    shutil.rmtree(shard_dir)
    logger.info("enriching")
    enriched = enrich.run(out_dir, node_types)

    by_category = enriched.pop("nodes_by_category")
    by_predicate = sum((counts for _, _, counts in edge_results), Counter())
    failed_folders = [folder for index in sorted(failed) for folder in failed[index]]
    stats["folders_failed"] = len(failed_folders)
    summary = {
        "nodes": sum(by_category.values()),
        "edges": sum(by_predicate.values()),
        "nodes_by_category": by_category,
        "edges_by_predicate": dict(by_predicate.most_common()),
        "counters": dict(stats),
        "failed_folders": failed_folders,
        "enrich": enriched,
        "input": {"folders": len(folders), "bytes": total_bytes,
                  "crawl_dirs": [str(path) for path in crawl_dirs]},
        "seconds": round(time.monotonic() - started),
    }
    (out_dir / "stats.json").write_bytes(orjson.dumps(summary, option=orjson.OPT_INDENT_2))
    return summary
