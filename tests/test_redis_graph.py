import os
import uuid

import orjson
import pytest

from dug_bot_kg import pipeline, redis_graph
from dug_bot_kg.redis_graph import LoadError


def test_labels_for_includes_ancestors_and_mixins():
    labels = redis_graph.labels_for(("biolink:Disease",))
    assert labels == tuple(sorted(labels))
    assert {"biolink:Disease", "biolink:DiseaseOrPhenotypicFeature", "biolink:ThingWithTaxon",
            "biolink:NamedThing", "biolink:Entity"} <= set(labels)


def test_labels_for_unknown_category_is_kept_with_named_thing():
    assert redis_graph.labels_for(("biolink:NotAClass",)) == ("biolink:NamedThing", "biolink:NotAClass")


def test_quote_rejects_backticks_and_empty_names():
    assert redis_graph.quote("biolink:has_part") == "`biolink:has_part`"
    for name in ("", "a`b"):
        with pytest.raises(LoadError):
            redis_graph.quote(name)


def test_queries():
    assert redis_graph.node_query(["biolink:Entity", "biolink:Study"], ["id", "name"]) == (
        "UNWIND $rows AS row CREATE (:`biolink:Entity`:`biolink:Study` "
        "{`id`: row.`id`, `name`: row.`name`})")
    assert redis_graph.edge_query("biolink:mentions", ["id"]) == (
        "UNWIND $rows AS row MATCH (s:`biolink:NamedThing` {id: row.subject}) "
        "MATCH (o:`biolink:NamedThing` {id: row.object}) "
        "CREATE (s)-[:`biolink:mentions` {`id`: row.`id`}]->(o)")


def test_grouped_batches_keeps_groups_apart_and_bounded():
    records = [{"g": g, "i": i} for i, g in enumerate("aabab" "bbb")]
    batches = list(redis_graph.grouped_batches(records, lambda r: r["g"], size=2))
    assert [(g, [r["i"] for r in rows]) for g, rows in batches] == [
        ("a", [0, 1]), ("b", [2, 4]), ("b", [5, 6]), ("a", [3]), ("b", [7])]


def test_triple_batches_never_split_a_triple():
    edges = [{"subject": s, "predicate": "p", "object": o, "id": str(i)}
             for i, (s, o) in enumerate(["ab", "ab", "ab", "ac", "bc", "bc"])]
    batches = list(redis_graph.triple_batches(edges, size=2))
    assert [[e["id"] for e in batch] for batch in batches] == [["0", "1", "2"], ["3", "4", "5"]]


@pytest.fixture
def kg_dir(crawl_dir, tmp_path):
    pipeline.run([crawl_dir], tmp_path / "kg", workers=1)
    return tmp_path / "kg"


def test_concept_names_once_each_ignoring_case():
    node = {"id": "X:1", "category": ["biolink:Disease"], "name": "COPD", "synonyms": ["copd", "COPD - lung", ""]}
    assert [row["text"] for row in redis_graph.concept_names(node)] == ["COPD", "COPD - lung"]
    assert redis_graph.concept_names({"id": "V:1", "category": ["biolink:StudyVariable"], "name": "x"}) == []


def test_built_kg_batches_have_uniform_keys(kg_dir):
    nodes = list(redis_graph.read_jsonl(kg_dir / "nodes.jsonl"))
    batches = list(redis_graph.grouped_batches(nodes, redis_graph.node_group, size=3))
    assert sum(len(rows) for _, rows in batches) == len(nodes)
    for (labels, keys), rows in batches:
        assert all(tuple(sorted(row)) == keys and redis_graph.node_labels(row) == labels for row in rows)


# -- against a live server: set FALKORDB_TEST_URL, e.g. redis://localhost:6390 ----------------

TEST_URL = os.environ.get("FALKORDB_TEST_URL")
needs_server = pytest.mark.skipif(not TEST_URL, reason="FALKORDB_TEST_URL not set")


@pytest.fixture
def graph_name():
    from falkordb import FalkorDB
    name = f"dug_bot_kg_test_{uuid.uuid4().hex[:8]}"
    yield name
    db = FalkorDB.from_url(TEST_URL)
    if name in db.list_graphs():
        db.select_graph(name).delete()


@needs_server
def test_load_and_read_back_everything(kg_dir, graph_name):
    stats = orjson.loads((kg_dir / "stats.json").read_bytes())
    summary = redis_graph.run(kg_dir, TEST_URL, graph_name, batch_rows=3, verify="full")
    assert summary["nodes"] == summary["verify"]["nodes_read_back"] == stats["nodes"]
    assert summary["edges"] == summary["verify"]["edges_read_back"] == stats["edges"]
    assert summary["edges_by_type"] == stats["edges_by_predicate"]
    assert summary["verify"]["problems"] == []
    assert summary["nodes_by_label"]["ConceptName"] == sum(
        map(len, map(redis_graph.concept_names, redis_graph.read_jsonl(kg_dir / "nodes.jsonl"))))
    assert all(index["status"] == "OPERATIONAL" for index in summary["indexes"])
    with pytest.raises(LoadError, match="already exists"):
        redis_graph.run(kg_dir, TEST_URL, graph_name, verify="none")
    again = redis_graph.run(kg_dir, TEST_URL, graph_name, verify_only=True)
    assert (again["nodes"], again["edges"], again["verify"]["problems"]) == (stats["nodes"], stats["edges"], [])


@needs_server
@pytest.mark.parametrize("tamper", [
    "MATCH (n:`biolink:StudyVariable`) WITH n LIMIT 1 SET n.name = 'tampered'",
    "MATCH ()-[e:`biolink:mentions`]->() WITH e LIMIT 1 SET e.span_provenance = NULL",
    "MATCH (n:`biolink:Study`) WITH n LIMIT 1 REMOVE n:`biolink:Study`",
    "MATCH (n:`biolink:Study`) WITH n LIMIT 1 CREATE (n)-[:`biolink:has_part`]->(n)",
])
def test_verify_detects_changes(kg_dir, graph_name, tamper):
    from falkordb import FalkorDB
    redis_graph.run(kg_dir, TEST_URL, graph_name, verify="none")
    FalkorDB.from_url(TEST_URL).select_graph(graph_name).query(tamper)
    with pytest.raises(LoadError, match="verification failed"):
        redis_graph.run(kg_dir, TEST_URL, graph_name, verify_only=True)


@needs_server
def test_verify_only_needs_the_graph(kg_dir, graph_name):
    with pytest.raises(LoadError, match="does not exist"):
        redis_graph.run(kg_dir, TEST_URL, graph_name, verify_only=True)


def write_kg(path, nodes, edges):
    path.mkdir()
    for name, records in (("nodes", nodes), ("edges", edges)):
        (path / f"{name}.jsonl").write_bytes(b"".join(orjson.dumps(r) + b"\n" for r in records))
    return path


@needs_server
def test_awkward_values_round_trip(tmp_path, graph_name):
    text = 'quote " backslash \\ \\" newline \n tab \t unicode ünï 🙂 â€™ ` braces {x} $rows'
    nodes = [{"id": "X:1", "category": ["biolink:Disease"], "name": text, "synonyms": [text, "b"]},
             {"id": "X:2", "category": ["biolink:Study"], "name": "s", "is_cde": False}]
    edges = [{"id": "e1", "subject": "X:2", "predicate": "biolink:mentions", "object": "X:1",
              "matched_spans": [text], "candidate_rank": 1, "program_frequency": 0.333333, "negated": True,
              "FAERS_llr": 38.81, "has_count": 0,
              "has_percentage": 55.55555555555556, "has_quotient": 0.1 + 0.2}]  # 17 digits; FalkorDB prints 15
    summary = redis_graph.run(write_kg(tmp_path / "kg", nodes, edges), TEST_URL, graph_name)
    assert summary["verify"]["problems"] == []


@needs_server
def test_connect_allows_long_commands():
    kwargs = redis_graph.connect(TEST_URL).connection.connection_pool.connection_kwargs
    assert kwargs["socket_timeout"] == redis_graph.SOCKET_TIMEOUT  # not redis-py's 5 s default


@needs_server
def test_search_indexes(tmp_path, graph_name):
    from falkordb import FalkorDB
    nodes = [{"id": "MONDO:0005068", "category": ["biolink:Disease"], "name": "myocardial infarction",
              "synonyms": ["heart attack", "MI"]},
             {"id": "dbGaP:phs1_HA.v1.p1", "category": ["biolink:StudyVariable"], "name": "HA",
              "dug_id": "phs1_HA.v1.p1", "description": "history of heart attack"},
             {"id": "dbGaP:phs1.v1.p1", "category": ["biolink:Study"], "name": "A cardiac cohort",
              "dug_id": "phs1.v1.p1"}]
    redis_graph.run(write_kg(tmp_path / "kg", nodes, []), TEST_URL, graph_name)
    graph = FalkorDB.from_url(TEST_URL).select_graph(graph_name)

    def search(label, text):
        return [row[0] for row in graph.ro_query(
            "CALL db.idx.fulltext.queryNodes($label, $text) YIELD node RETURN node.id", {"label": label, "text": text}
        ).result_set]

    assert search("biolink:NamedThing", "attack") == ["MONDO:0005068"]  # via synonyms_text
    assert search("biolink:StudyVariable", "attack") == ["dbGaP:phs1_HA.v1.p1"]
    assert search("biolink:Study", "cardiac") == ["dbGaP:phs1.v1.p1"]
    names = graph.ro_query("CALL db.idx.fulltext.queryNodes('ConceptName', 'attack') YIELD node "
                           "RETURN node.text, node.concept_id").result_set
    assert names == [["heart attack", "MONDO:0005068"]]  # scored as its own text, not with "MI"
    plan = str(graph.explain("MATCH (v:`biolink:StudyVariable` {dug_id: 'phs1_HA.v1.p1'}) RETURN v"))
    assert "Index Scan" in plan


@needs_server
def test_missing_endpoint_stops_the_load(tmp_path, graph_name):
    nodes = [{"id": "X:1", "category": ["biolink:Disease"]}]
    edges = [{"id": "e1", "subject": "X:1", "predicate": "biolink:related_to", "object": "X:404"}]
    with pytest.raises(LoadError, match="X:404"):
        redis_graph.run(write_kg(tmp_path / "kg", nodes, edges), TEST_URL, graph_name)
