"""Contract checks on a served KG v2 dump: what README's "KG v2 contract" promises dug-mcp.

Opt-in: set FALKORDB_DUMP_URL (e.g. redis://127.0.0.1:6392) and KG_DUMP_GRAPH (e.g. bdc-all-v2). Read-only.
The edge checks scan every edge, so each takes up to half a minute on the full graph.
"""

import os

import pytest

from dug_bot_kg import biolink, redis_graph
from dug_bot_kg.evaluation import NON_CONCEPT_LABELS, fts_terms

URL = os.environ.get("FALKORDB_DUMP_URL")
GRAPH = os.environ.get("KG_DUMP_GRAPH")
pytestmark = pytest.mark.skipif(not (URL and GRAPH), reason="FALKORDB_DUMP_URL and KG_DUMP_GRAPH not set")

q = redis_graph.quote
M, HP = q(biolink.MENTIONS), q(biolink.HAS_PART)
SV, ST, DS, NT = (q(x) for x in (biolink.STUDY_VARIABLE, biolink.STUDY, biolink.DATASET, biolink.NAMED_THING))
MAX_UNTYPED_CONCEPTS = 2000  # 1,989 in bdc-all-v2; NodeNorm has no usable class for the rest


@pytest.fixture(scope="module")
def graph():
    return redis_graph.connect(URL).select_graph(GRAPH)


def one(graph, query: str, params: dict | None = None) -> list:
    return graph.ro_query(query, params or {}).result_set[0]


def test_every_mention_carries_valid_evidence(graph):
    total, bad_tier, bad_lexical, bad_rank, bad_frequency = one(graph, (
        f"MATCH ()-[m:{M}]->() RETURN count(m), "
        "sum(CASE WHEN m.confidence_tier IN [1, 2, 3] THEN 0 ELSE 1 END), "
        "sum(CASE WHEN m.lexical_support IN ['exact', 'token', 'none'] THEN 0 ELSE 1 END), "
        "sum(CASE WHEN m.candidate_rank IS NOT NULL AND (m.candidate_count IS NULL OR m.candidate_rank < 1 "
        "OR m.candidate_rank > m.candidate_count) THEN 1 ELSE 0 END), "
        "sum(CASE WHEN m.program_frequency IS NOT NULL AND (m.program_frequency <= 0 OR m.program_frequency > 1) "
        "THEN 1 ELSE 0 END)"))
    assert total > 0
    assert (bad_tier, bad_lexical, bad_rank, bad_frequency) == (0, 0, 0, 0)


def test_negated_edges_never_share_an_id_with_a_positive_twin(graph):
    negated, clashes = one(graph, (
        "MATCH (s)-[n]->(o) WHERE n.negated = true "
        "OPTIONAL MATCH (s)-[p]->(o) WHERE type(p) = type(n) AND p.id = n.id AND coalesce(p.negated, false) = false "
        "RETURN count(DISTINCT n), count(p)"))
    assert negated > 0  # 81 in bdc-all-v2: if this drops to 0, the ROBOKOP fields were lost
    assert clashes == 0


def test_datasets_have_one_study_and_some_variables(graph):
    datasets, not_one_parent, empty = one(graph, (
        f"MATCH (d:{DS}) OPTIONAL MATCH (s:{ST})-[:{HP}]->(d) WITH d, count(s) AS parents "
        f"OPTIONAL MATCH (d)-[:{HP}]->(v:{SV}) WITH d, parents, count(v) AS variables "
        "RETURN count(d), sum(CASE WHEN parents = 1 THEN 0 ELSE 1 END), sum(CASE WHEN variables > 0 THEN 0 ELSE 1 END)"))
    assert datasets > 0
    assert (not_one_parent, empty) == (0, 0)


def test_dataset_names_match_dataset_edges(graph):
    members, missing_name = one(graph, (
        f"MATCH (d:{DS})-[:{HP}]->(v:{SV}) "
        "RETURN count(v), sum(CASE WHEN d.name IN v.dataset_names THEN 0 ELSE 1 END)"))
    orphans = one(graph, f"MATCH (v:{SV}) WHERE v.dataset_names IS NOT NULL AND NOT (:{DS})-[:{HP}]->(v) "
                         "RETURN count(v)")[0]
    assert members > 0
    assert (missing_name, orphans) == (0, 0)


def test_iris_are_encoded(graph):
    assert one(graph, "MATCH (n) WHERE n.iri CONTAINS ' ' RETURN count(n)")[0] == 0


def test_concepts_are_typed(graph):
    untyped = one(graph, f"MATCH (n:{NT}) WHERE n.category[0] = $nt RETURN count(n)", {"nt": biolink.NAMED_THING})[0]
    assert untyped <= MAX_UNTYPED_CONCEPTS


def test_indexes(graph):
    indexes = redis_graph.index_status(graph)
    assert indexes and all(index["status"] == "OPERATIONAL" for index in indexes)
    types = {(index["label"], prop): kinds for index in indexes for prop, kinds in index["types"].items()}
    for label, props in redis_graph.FULLTEXT_INDEXES.items():
        assert all("FULLTEXT" in types.get((label, prop), []) for prop in props), label
    for label in redis_graph.DUG_ID_LABELS:
        assert "RANGE" in types.get((label, "dug_id"), []), label
    assert "RANGE" in types.get((biolink.DATASET, "id"), [])
    plan = str(graph.explain(f"MATCH (v:{SV} {{dug_id: 'x'}}) RETURN v"))
    assert "Index Scan" in plan


def test_synonym_search_finds_myocardial_infarction(graph):
    not_concepts = " AND ".join(f"NOT node:{q(label)}" for label in NON_CONCEPT_LABELS)
    rows = graph.ro_query(
        f"CALL db.idx.fulltext.queryNodes($label, $text) YIELD node, score WHERE {not_concepts} "
        "RETURN node.id ORDER BY score DESC LIMIT 10",
        {"label": biolink.NAMED_THING, "text": fts_terms("heart attack")}).result_set
    assert "MONDO:0005068" in [row[0] for row in rows]


def test_contract_example_returns_ranked_evidence(graph):
    rows = graph.ro_query(
        f"MATCH (c:{NT} {{id: $concept}})<-[m:{M}]-(v:{SV}) WHERE m.confidence_tier <= 2 "
        "RETURN v.id, m.matched_spans, m.lexical_support, m.confidence_tier "
        "ORDER BY m.confidence_tier, m.program_frequency LIMIT 50", {"concept": "MONDO:0004979"}).result_set
    assert rows and rows[0][3] == 1
    assert [row[3] for row in rows] == sorted(row[3] for row in rows)
