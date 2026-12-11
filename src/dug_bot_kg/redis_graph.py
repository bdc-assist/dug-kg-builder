"""Load a KGX graph (``nodes.jsonl`` / ``edges.jsonl``) into a FalkorDB server.

FalkorDB is the maintained fork of RedisGraph: a Redis module with the same
``GRAPH.*`` commands. After the load, Redis ``SAVE`` writes ``dump.rdb``, which a
serving Redis with the same FalkorDB module starts from.

Mapping:
- a node gets one label per Biolink ancestor of its category, mixins included
  (``biolink:Disease`` also gets ``biolink:DiseaseOrPhenotypicFeature``, ...,
  ``biolink:NamedThing``), so a query can match at any level of the hierarchy;
- an edge's predicate is its relationship type;
- every other KGX field becomes a property with the same name and value.
  ``subject``, ``predicate`` and ``object`` are carried by the graph structure,
  not repeated as edge properties. Nodes with synonyms also get ``synonyms_text``
  (see ``FULLTEXT_INDEXES``);
- every distinct name and synonym of a concept also becomes a ``ConceptName`` node
  (``text``, ``concept_id``) with its own full-text index (see ``concept_names``).

Load order: a range index on ``id`` for ``biolink:NamedThing``, the nodes, the
edges (endpoints looked up through that index), the concept names, then the other indexes. A batch
must create exactly as many nodes or edges as it has rows, so a missing endpoint
or a duplicate id stops the load instead of leaving a partial graph.
"""

import logging
import time
from collections import Counter
from collections.abc import Callable, Hashable, Iterable, Iterator
from functools import cache
from pathlib import Path
from urllib.parse import urlsplit

import orjson
from falkordb import FalkorDB, Graph

from . import biolink

logger = logging.getLogger(__name__)

ID_LABEL = biolink.NAMED_THING
EDGE_ENDPOINTS = ("subject", "predicate", "object")
# Full-text indexes per label. FalkorDB doesn't index list properties, so synonyms are searched
# through synonyms_text, a "; "-joined copy the loader adds (the KGX files don't have it).
FULLTEXT_INDEXES = {
    biolink.NAMED_THING: ("name", "synonyms_text"),
    biolink.STUDY_VARIABLE: ("name", "description"),
    biolink.STUDY: ("name", "description"),
}
DUG_ID_LABELS = (biolink.STUDY, biolink.STUDY_VARIABLE)
# One node per distinct (case-insensitive) name or synonym of a concept. In the NamedThing index a
# concept's name and synonyms are one text, so length normalisation ranks well-named concepts low:
# for "covid", COVID-19 (73 synonyms) scores 4.4 and "severe COVID-19" 7.0. Here each name is scored
# on its own. Index scaffolding, not knowledge: it isn't in the KGX files and has no edges.
NAME_LABEL = "ConceptName"
NOT_CONCEPTS = (biolink.STUDY, biolink.STUDY_VARIABLE, biolink.DATASET)
DEFAULT_BATCH_ROWS = 5000
PROGRESS_SECONDS = 30
INDEX_WAIT_SECONDS = 3600
# redis-py's default 5 s read timeout is shorter than SAVE takes for bdc-all-v2 (300 MB).
# Timed-out commands are not retried (redis-py's default), so a write never runs twice.
SOCKET_TIMEOUT = 3600
CONNECT_TIMEOUT = 30
VERIFY_MODES = ("full", "counts", "none")


class LoadError(RuntimeError):
    pass


def quote(name: str) -> str:
    """Backtick-quote a label, relationship type or property name; Biolink CURIEs contain ':'."""
    if not name or "`" in name:
        raise LoadError(f"cannot use {name!r} as a label, type or property name")
    return f"`{name}`"


@cache
def labels_for(categories: tuple[str, ...]) -> tuple[str, ...]:
    """All Biolink ancestors of the categories, mixins included; unknown categories are kept as is."""
    tk = biolink.toolkit()
    labels = {ID_LABEL}
    for category in categories:
        element = tk.get_element(category)
        if element is None:
            labels.add(category)
        else:
            labels.update(tk.get_ancestors(element.name, reflexive=True, formatted=True, mixin=True))
    return tuple(sorted(labels))


def as_returned(record: dict) -> dict:
    """A record as FalkorDB returns it: doubles are stored exactly but printed with 15 significant
    digits (e.g. 55.55555555555556 comes back as 55.5555555555556)."""
    return {key: float(f"{value:.15g}") if isinstance(value, float) else value for key, value in record.items()}


def differences(expected: list[dict], got: list[dict]) -> str:
    """The fields that differ, for a readable report; the full records when the counts differ."""
    if len(expected) != len(got):
        return f"expected {len(expected)} records, got {len(got)}: {got!r:.300}"
    return "; ".join(f"{key}: expected {want.get(key)!r:.100}, got {have.get(key)!r:.100}"
                     for want, have in zip(expected, got, strict=True)
                     for key in sorted(set(want) | set(have)) if want.get(key) != have.get(key))


def graph_node(node: dict) -> dict:
    """The properties a KGX node gets in the graph: the record plus derived search fields."""
    if node.get("synonyms"):
        return {**node, "synonyms_text": "; ".join(node["synonyms"])}
    return node


def concept_names(node: dict) -> list[dict]:
    """``ConceptName`` rows for a node: its name and synonyms, once each ignoring case; none for non-concepts."""
    if node["category"][0] in NOT_CONCEPTS:
        return []
    seen, rows = set(), []
    for text in (node.get("name"), *node.get("synonyms", [])):
        if text and text.lower() not in seen:
            seen.add(text.lower())
            rows.append({"text": text, "concept_id": node["id"]})
    return rows


def node_labels(node: dict) -> tuple[str, ...]:
    return labels_for(tuple(node["category"]))


def edge_properties(edge: dict) -> dict:
    return {key: value for key, value in edge.items() if key not in EDGE_ENDPOINTS}


# -- queries ------------------------------------------------------------------

def property_map(keys: Iterable[str]) -> str:
    return "{" + ", ".join(f"{quote(key)}: row.{quote(key)}" for key in keys) + "}"


def node_query(labels: Iterable[str], keys: Iterable[str]) -> str:
    return f"UNWIND $rows AS row CREATE (:{':'.join(map(quote, labels))} {property_map(keys)})"


def edge_query(predicate: str, keys: Iterable[str]) -> str:
    return (f"UNWIND $rows AS row "
            f"MATCH (s:{quote(ID_LABEL)} {{id: row.subject}}) "
            f"MATCH (o:{quote(ID_LABEL)} {{id: row.object}}) "
            f"CREATE (s)-[:{quote(predicate)} {property_map(keys)}]->(o)")


def edge_readback(predicate: str) -> str:
    # Binding both ends before the pattern makes the planner test s->o directly (Expand Into); with
    # (s {id})-[e]->(o {id}) it walks every edge of s, up to ~150k has_part edges per study lookup.
    return (f"UNWIND $pairs AS p "
            f"MATCH (s:{quote(ID_LABEL)} {{id: p[0]}}) MATCH (o:{quote(ID_LABEL)} {{id: p[1]}}) "
            f"WITH p, s, o MATCH (s)-[e:{quote(predicate)}]->(o) RETURN p[0], p[1], properties(e)")


NODE_READBACK = (f"UNWIND $ids AS i MATCH (n:{quote(ID_LABEL)} {{id: i}}) "
                 f"RETURN n.id, labels(n), properties(n)")
ID_COUNTS = f"UNWIND $ids AS i OPTIONAL MATCH (n:{quote(ID_LABEL)} {{id: i}}) RETURN i, count(n)"


# -- input --------------------------------------------------------------------

def read_jsonl(path: Path) -> Iterator[dict]:
    with open(path, "rb") as stream:
        for line in stream:
            yield orjson.loads(line)


def count_lines(path: Path) -> int:
    with open(path, "rb") as stream:
        return sum(block.count(b"\n") for block in iter(lambda: stream.read(1 << 24), b""))


def grouped_batches(records: Iterable[dict], key: Callable[[dict], Hashable],
                    size: int) -> Iterator[tuple[Hashable, list[dict]]]:
    """Batches of at most ``size`` records that share ``key(record)``, in first-seen order of each key."""
    pending: dict[Hashable, list[dict]] = {}
    for record in records:
        group = key(record)
        rows = pending.setdefault(group, [])
        rows.append(record)
        if len(rows) >= size:
            yield group, pending.pop(group)
    yield from pending.items()


def node_group(node: dict) -> tuple[tuple[str, ...], tuple[str, ...]]:
    # Rows in a batch share their keys, so no row ever passes a null property.
    return node_labels(node), tuple(sorted(node))


def edge_group(edge: dict) -> tuple[str, tuple[str, ...]]:
    return edge["predicate"], tuple(sorted(edge_properties(edge)))


def triple_batches(edges: Iterable[dict], size: int) -> Iterator[list[dict]]:
    """Batches of about ``size`` edges that never split one (subject, predicate, object).

    ``edges.jsonl`` is sorted by (subject, predicate, object, id), so the edges of a triple are adjacent.
    """
    batch: list[dict] = []
    for edge in edges:
        if len(batch) >= size and triple(edge) != triple(batch[-1]):
            yield batch
            batch = []
        batch.append(edge)
    if batch:
        yield batch


def triple(edge: dict) -> tuple[str, str, str]:
    return edge["subject"], edge["predicate"], edge["object"]


# -- load ---------------------------------------------------------------------

class Progress:
    def __init__(self, what: str, total: int) -> None:
        self.what, self.total, self.done = what, total, 0
        self.started = self.last_log = time.monotonic()

    def add(self, count: int) -> None:
        self.done += count
        now = time.monotonic()
        if now - self.last_log > PROGRESS_SECONDS or self.done == self.total:
            self.last_log = now
            rate = self.done / max(now - self.started, 1e-9)
            logger.info("%s %d/%d (%.0f/s, ETA %.0fs)", self.what, self.done, self.total, rate,
                        (self.total - self.done) / max(rate, 1e-9))


def check_plan(graph: Graph, query: str, param: str, operations: tuple[str, ...]) -> None:
    """Fail fast if a per-row lookup would scan labels or walk a node's edges instead of seeking."""
    plan = str(graph.explain(query, {param: []}))
    missing = [operation for operation in operations if operation not in plan]
    if plan.count("Index Scan") < 2 or missing:
        raise LoadError(f"query plan lacks two {ID_LABEL} id index scans or {missing}:\n{plan}")


def missing_endpoints(graph: Graph, rows: list[dict]) -> dict[str, int]:
    """Ids among the rows' endpoints that match zero or several nodes."""
    ids = sorted({row[end] for row in rows for end in ("subject", "object")})
    return {node_id: count for node_id, count in graph.ro_query(ID_COUNTS, {"ids": ids}).result_set
            if count != 1}


def load_nodes(graph: Graph, path: Path, batch_rows: int) -> tuple[Counter, int]:
    labels: Counter = Counter()
    progress = Progress("nodes", count_lines(path))
    for (group_labels, keys), rows in grouped_batches(map(graph_node, read_jsonl(path)), node_group, batch_rows):
        created = graph.query(node_query(group_labels, keys), {"rows": rows}).nodes_created
        if created != len(rows):
            raise LoadError(f"created {created} of {len(rows)} nodes with labels {group_labels}")
        for label in group_labels:
            labels[label] += len(rows)
        progress.add(len(rows))
    return labels, progress.done


def load_edges(graph: Graph, path: Path, batch_rows: int) -> Counter:
    types: Counter = Counter()
    progress = Progress("edges", count_lines(path))
    checked = set()
    for (predicate, keys), edges in grouped_batches(read_jsonl(path), edge_group, batch_rows):
        query = edge_query(predicate, keys)
        if predicate not in checked:
            check_plan(graph, query, "rows", ())
            checked.add(predicate)
        rows = [{key: value for key, value in edge.items() if key != "predicate"} for edge in edges]
        created = graph.query(query, {"rows": rows}).relationships_created
        if created != len(rows):
            raise LoadError(f"created {created} of {len(rows)} {predicate} edges; "
                            f"endpoint ids not matching exactly one node: {missing_endpoints(graph, rows)}")
        types[predicate] += len(rows)
        progress.add(len(rows))
    return types


def load_names(graph: Graph, path: Path, batch_rows: int) -> int:
    query = f"UNWIND $rows AS row CREATE (:{quote(NAME_LABEL)} {{text: row.text, concept_id: row.concept_id}})"
    rows, created = [], 0

    def flush() -> None:
        nonlocal rows, created
        done = graph.query(query, {"rows": rows}).nodes_created
        if done != len(rows):
            raise LoadError(f"created {done} of {len(rows)} {NAME_LABEL} nodes")
        created, rows = created + done, []

    for node in read_jsonl(path):
        rows += concept_names(node)
        if len(rows) >= batch_rows:
            flush()
    if rows:
        flush()
    logger.info("%d concept names", created)
    return created


def index_status(graph: Graph) -> list[dict]:
    rows = graph.ro_query("CALL db.indexes() YIELD label, properties, types, entitytype, status").result_set
    return [dict(zip(("label", "properties", "types", "entitytype", "status"), row)) for row in rows]


def wait_for_indexes(graph: Graph, timeout: float = INDEX_WAIT_SECONDS) -> list[dict]:
    started = time.monotonic()
    while True:
        indexes = index_status(graph)
        pending = [index["label"] for index in indexes if index["status"] != "OPERATIONAL"]
        if not pending:
            return indexes
        if time.monotonic() - started > timeout:
            raise LoadError(f"indexes still building after {timeout:.0f}s: {pending}")
        logger.info("waiting for %d indexes to finish building", len(pending))
        time.sleep(min(30, 2 + (time.monotonic() - started) / 10))


def create_indexes(graph: Graph, labels: Iterable[str]) -> None:
    for label in labels:
        graph.query(f"CREATE INDEX FOR (n:{quote(label)}) ON (n.id)")
    for label in DUG_ID_LABELS:
        graph.query(f"CREATE INDEX FOR (n:{quote(label)}) ON (n.dug_id)")
    for label, properties in FULLTEXT_INDEXES.items():
        fields = ", ".join(f"n.{quote(name)}" for name in properties)
        graph.query(f"CREATE FULLTEXT INDEX FOR (n:{quote(label)}) ON ({fields})")
    graph.query(f"CREATE FULLTEXT INDEX FOR (n:{quote(NAME_LABEL)}) ON (n.text)")


# -- verify -------------------------------------------------------------------

def scalar(graph: Graph, query: str) -> int:
    return graph.ro_query(query).result_set[0][0]


def verify_counts(graph: Graph, labels: Counter, types: Counter, nodes: int) -> list[str]:
    problems = []
    nodes += labels[NAME_LABEL]
    actual_nodes = scalar(graph, "MATCH (n) RETURN count(n)")
    actual_edges = scalar(graph, "MATCH ()-[e]->() RETURN count(e)")
    if actual_nodes != nodes:
        problems.append(f"graph has {actual_nodes} nodes, KG has {nodes} (with {NAME_LABEL} nodes)")
    if actual_edges != sum(types.values()):
        problems.append(f"graph has {actual_edges} edges, KG has {sum(types.values())}")
    for label, expected in sorted(labels.items()):
        actual = scalar(graph, f"MATCH (n:{quote(label)}) RETURN count(n)")
        if actual != expected:
            problems.append(f"label {label}: graph {actual}, expected {expected}")
    for predicate, expected in sorted(types.items()):
        actual = scalar(graph, f"MATCH ()-[e:{quote(predicate)}]->() RETURN count(e)")
        if actual != expected:
            problems.append(f"type {predicate}: graph {actual}, expected {expected}")
    return problems


def verify_nodes(graph: Graph, path: Path, batch_rows: int, problems: list[str], limit: int = 20) -> int:
    """Read every node back by id; labels and properties must equal the KGX record (plus derived fields)."""
    checked = 0
    progress = Progress("verify nodes", count_lines(path))
    batch: list[dict] = []

    def check(batch: list[dict]) -> None:
        found: dict[str, list] = {}
        for node_id, labels, properties in graph.ro_query(NODE_READBACK, {"ids": [n["id"] for n in batch]}).result_set:
            found.setdefault(node_id, []).append((sorted(labels), dict(properties)))
        for node in batch:
            copies = found.get(node["id"], [])
            want = as_returned(graph_node(node))
            if copies != [(list(node_labels(node)), want)] and len(problems) < limit:
                if len(copies) != 1:
                    problems.append(f"node {node['id']}: expected 1 copy, got {len(copies)}")
                elif copies[0][0] != list(node_labels(node)):
                    problems.append(f"node {node['id']}: labels {copies[0][0]}, expected {list(node_labels(node))}")
                else:
                    problems.append(f"node {node['id']}: {differences([want], [copies[0][1]])}")
        progress.add(len(batch))

    for node in read_jsonl(path):
        batch.append(node)
        if len(batch) >= batch_rows:
            check(batch)
            checked, batch = checked + len(batch), []
    if batch:
        check(batch)
        checked += len(batch)
    return checked


def verify_edges(graph: Graph, path: Path, batch_rows: int, problems: list[str], limit: int = 20) -> int:
    """Read every edge back by (subject, predicate, object); properties must equal the KGX records."""
    checked = 0
    progress = Progress("verify edges", count_lines(path))
    planned = set()
    for batch in triple_batches(read_jsonl(path), batch_rows):
        expected: dict[tuple, list] = {}
        pairs: dict[str, list] = {}
        for edge in batch:
            if triple(edge) not in expected:
                pairs.setdefault(edge["predicate"], []).append([edge["subject"], edge["object"]])
            expected.setdefault(triple(edge), []).append(edge_properties(edge))
        actual: dict[tuple, list] = {}
        for predicate, predicate_pairs in pairs.items():
            query = edge_readback(predicate)
            if predicate not in planned:
                check_plan(graph, query, "pairs", ("Expand Into",))
                planned.add(predicate)
            for subject, obj, properties in graph.ro_query(query, {"pairs": predicate_pairs}).result_set:
                actual.setdefault((subject, predicate, obj), []).append(dict(properties))
        for key, records in expected.items():
            records = sorted(map(as_returned, records), key=lambda record: record["id"])
            got = sorted(actual.get(key, []), key=lambda record: record.get("id", ""))
            if got != records and len(problems) < limit:
                problems.append(f"edges {key}: {differences(records, got)}")
        checked += len(batch)
        progress.add(len(batch))
    return checked


# -- driver -------------------------------------------------------------------

def redacted(url: str) -> str:
    parts = urlsplit(url)
    if parts.password:
        parts = parts._replace(netloc=parts.netloc.replace(f":{parts.password}@", ":***@"))
    return parts.geturl()


def server_info(db: FalkorDB) -> dict:
    # FalkorDB clients decode responses, so names and values are str.
    return {"redis_version": db.connection.info("server").get("redis_version"),
            "modules": [{key: module.get(key) for key in ("name", "ver", "path")}
                        for module in db.connection.module_list()]}


def connect(url: str) -> FalkorDB:
    return FalkorDB.from_url(url, socket_timeout=SOCKET_TIMEOUT, socket_connect_timeout=CONNECT_TIMEOUT)


def save(db: FalkorDB) -> str:
    """Blocking SAVE (no fork, so no copy-on-write memory spike); returns the RDB path on the server."""
    db.connection.execute_command("SAVE")
    config = db.connection.config_get("dir") | db.connection.config_get("dbfilename")
    return str(Path(config["dir"]) / config["dbfilename"])


def expected_counts(kg_dir: Path) -> tuple[Counter, Counter, int]:
    labels: Counter = Counter()
    nodes = 0
    for node in read_jsonl(kg_dir / "nodes.jsonl"):
        labels.update(node_labels(node))
        labels[NAME_LABEL] += len(concept_names(node))
        nodes += 1
    types = Counter(edge["predicate"] for edge in read_jsonl(kg_dir / "edges.jsonl"))
    return labels, types, nodes


def load(graph: Graph, kg_dir: Path, batch_rows: int, timings: dict) -> tuple[Counter, Counter, int]:
    graph.query(f"CREATE INDEX FOR (n:{quote(ID_LABEL)}) ON (n.id)")
    phase = time.monotonic()
    labels, nodes = load_nodes(graph, kg_dir / "nodes.jsonl", batch_rows)
    timings["nodes"] = round(time.monotonic() - phase)
    phase = time.monotonic()
    types = load_edges(graph, kg_dir / "edges.jsonl", batch_rows)
    timings["edges"] = round(time.monotonic() - phase)
    phase = time.monotonic()
    labels[NAME_LABEL] = load_names(graph, kg_dir / "nodes.jsonl", batch_rows)
    timings["names"] = round(time.monotonic() - phase)
    create_indexes(graph, sorted(set(labels) - {ID_LABEL, NAME_LABEL}))
    return labels, types, nodes


def run(kg_dir: Path, url: str, graph_name: str, replace: bool = False,
        batch_rows: int = DEFAULT_BATCH_ROWS, verify: str = "full", save_rdb: bool = False,
        verify_only: bool = False) -> dict:
    """Load ``kg_dir`` into ``graph_name``; with ``verify_only``, check an existing graph against it instead."""
    if verify not in VERIFY_MODES:
        raise ValueError(f"verify must be one of {VERIFY_MODES}")
    started = time.monotonic()
    timings = {}
    db = connect(url)
    exists = graph_name in db.list_graphs()
    graph = db.select_graph(graph_name)
    if verify_only:
        if not exists:
            raise LoadError(f"graph {graph_name!r} does not exist")
        labels, types, nodes = expected_counts(kg_dir)
    else:
        if exists:
            if not replace:
                raise LoadError(f"graph {graph_name!r} already exists; pass replace=True to drop it first")
            logger.info("deleting existing graph %s", graph_name)
            graph.delete()
        labels, types, nodes = load(graph, kg_dir, batch_rows, timings)

    phase = time.monotonic()
    indexes = wait_for_indexes(graph)
    timings["indexes"] = round(time.monotonic() - phase)

    problems: list[str] = []
    verified = {"mode": verify}
    if verify != "none":
        phase = time.monotonic()
        problems += verify_counts(graph, labels, types, nodes)
        if verify == "full":
            verified["nodes_read_back"] = verify_nodes(graph, kg_dir / "nodes.jsonl", batch_rows, problems)
            verified["edges_read_back"] = verify_edges(graph, kg_dir / "edges.jsonl", batch_rows, problems)
        timings["verify"] = round(time.monotonic() - phase)
    verified["problems"] = problems
    if problems:
        raise LoadError("verification failed:\n" + "\n".join(problems))

    memory = db.connection.info("memory")
    summary = {
        "graph": graph_name,
        "server": {"url": redacted(url), **server_info(db)},
        "kg_dir": str(kg_dir),
        "nodes": nodes,
        "edges": sum(types.values()),
        "nodes_by_label": dict(labels.most_common()),
        "edges_by_type": dict(types.most_common()),
        "indexes": indexes,
        "verify": verified,
        "used_memory_bytes": memory.get("used_memory"),
        "seconds": timings,
    }
    if save_rdb:
        phase = time.monotonic()
        summary["rdb"] = save(db)
        timings["save"] = round(time.monotonic() - phase)
    timings["total"] = round(time.monotonic() - started)
    return summary
