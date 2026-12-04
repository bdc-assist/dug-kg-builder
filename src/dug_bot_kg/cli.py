"""Command-line entry points: ``uv run build-kg <crawl_dir>... --out <dir>``,
``uv run fetch-node-types <kg_dir> --out <cache.json>`` and
``uv run load-redis-graph <kg_dir> --url redis://host:port``."""

import argparse
import logging
import os
from pathlib import Path

import orjson

from . import nodenorm, pipeline, redis_graph

logger = logging.getLogger("dug_bot_kg")


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        description="Build a Biolink KGX graph (Study/StudyVariable/concepts) from Dug annotate output.")
    parser.add_argument("crawl_dirs", nargs="+", type=Path,
                        help="<dataset>_dataset_pipeline_task_group.crawl_<dataset> directories")
    parser.add_argument("--out", required=True, type=Path, help="Output directory for nodes/edges JSONL")
    parser.add_argument("--workers", type=int, default=os.cpu_count() or 1,
                        help="Worker processes (default: all cores)")
    parser.add_argument("--chunk-mb", type=int, default=pipeline.DEFAULT_CHUNK_BYTES // 2**20,
                        help="Input MB per work unit; bounds each worker's memory (default: %(default)s)")
    parser.add_argument("--buckets", type=int, default=pipeline.DEFAULT_BUCKETS,
                        help="Hash partitions for the merge; more means less memory per merge step "
                             "(default: %(default)s)")
    parser.add_argument("--node-types", type=Path,
                        help="NodeNorm cache from fetch-node-types; types the kg_answers-only NamedThing nodes")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    node_types = nodenorm.load_node_types(args.node_types) if args.node_types else None
    summary = pipeline.run(args.crawl_dirs, args.out, workers=args.workers,
                           chunk_bytes=args.chunk_mb * 2**20, buckets=args.buckets, node_types=node_types)
    logger.info("Wrote %d nodes, %d edges to %s in %ds (%d failed folders)",
                summary["nodes"], summary["edges"], args.out, summary["seconds"],
                len(summary["failed_folders"]))
    print(orjson.dumps(summary, option=orjson.OPT_INDENT_2).decode())


def load_redis_graph(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        description="Load a KGX graph built by build-kg into a FalkorDB (Redis graph) server.")
    parser.add_argument("kg_dir", type=Path, help="Directory with nodes.jsonl and edges.jsonl")
    parser.add_argument("--url", default=os.environ.get("FALKORDB_URL", "redis://localhost:6379"),
                        help="Server URL; defaults to $FALKORDB_URL, else %(default)s. "
                             "Prefer the variable for passwords, which show up in ps otherwise")
    parser.add_argument("--graph", help="Graph name (default: the KG directory's name)")
    parser.add_argument("--replace", action="store_true", help="Delete an existing graph of that name first")
    parser.add_argument("--batch-rows", type=int, default=redis_graph.DEFAULT_BATCH_ROWS,
                        help="Nodes or edges per query (default: %(default)s)")
    parser.add_argument("--verify", choices=redis_graph.VERIFY_MODES, default="full",
                        help="full: read every node and edge back and compare with the KGX records; "
                             "counts: compare node, edge, label and type counts only (default: %(default)s)")
    parser.add_argument("--save", action="store_true",
                        help="Run Redis SAVE after loading and report where the server wrote the RDB file")
    parser.add_argument("--verify-only", action="store_true",
                        help="Load nothing; verify an existing graph (e.g. one restored from dump.rdb) "
                             "against the KG")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    summary = redis_graph.run(args.kg_dir, args.url, args.graph or args.kg_dir.resolve().name,
                              replace=args.replace, batch_rows=args.batch_rows, verify=args.verify,
                              save_rdb=args.save, verify_only=args.verify_only)
    logger.info("%s graph %s: %d nodes, %d edges in %ds", "Verified" if args.verify_only else "Loaded",
                summary["graph"], summary["nodes"], summary["edges"], summary["seconds"]["total"])
    print(orjson.dumps(summary, option=orjson.OPT_INDENT_2).decode())


def fetch_node_types(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        description="Look up Biolink types for a built KG's untyped (NamedThing) nodes in NodeNorm.")
    parser.add_argument("kg_dir", type=Path, help="Directory with nodes.jsonl")
    parser.add_argument("--out", required=True, type=Path, help="Cache file to write (JSON)")
    parser.add_argument("--url", default=nodenorm.NODENORM_URL, help="NodeNorm base URL (default: %(default)s)")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    cache = nodenorm.fetch_node_types(args.kg_dir, args.out, args.url)
    print(orjson.dumps({"out": str(args.out), "status": cache["status"], **nodenorm.summarize(cache["types"])},
                       option=orjson.OPT_INDENT_2).decode())
