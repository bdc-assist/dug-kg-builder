"""KG v2: candidate rank, lexical support, tiers, program frequency, ROBOKOP edge fields,
datasets, deterministic categories, IRIs, boilerplate and NodeNorm types."""

import orjson
import pytest
from conftest import DugStudy, DugVariable, QueryKG, concept, variable, write_folder

from dug_bot_kg import biolink, build, enrich, nodenorm, pipeline, spans
from dug_bot_kg.build import KGBuilder

PAIN_VAR = "dbGaP:phs2_PAIN1.v1.p1"
STUDY = "dbGaP:phs2.v1.p1"


def robokop_edges():
    answer = QueryKG()
    common = {"subject": "MONDO:1", "object": "HP:0012531", "predicate": "biolink:has_phenotype",
              "category": ["biolink:DiseaseToPhenotypicFeatureAssociation"],
              "primary_knowledge_source": "infores:hpo-annotations", "knowledge_level": "knowledge_assertion",
              "agent_type": "manual_agent", "reasoner": ["redis:test"], "original_subject": "ORPHA:1"}
    answer.kg = {"knowledge_graph": {
        "nodes": {"MONDO:1": {"id": "MONDO:1", "name": "some disease", "synonyms": None},
                  "HP:0012531": {"id": "HP:0012531", "name": "Pain", "synonyms": None},
                  "X:unknown": {"id": "X:unknown", "name": "unknown thing", "synonyms": None}},
        "edges": {
            "neg": {**common, "id": "neg", "negated": True, "frequency_qualifier": "HP:0040282",
                    "has_count": "8", "has_total": "8.0", "has_percentage": "100.0", "FAERS_llr": 3.5,
                    "has_evidence": ["ECO:0000304"], "complex_context": ["dropped"]},
            "pos": {**common, "id": "pos"},
            "other": {**common, "id": "other", "object": "X:unknown", "predicate": "biolink:related_to"},
        },
    }}
    return {"k": answer}


@pytest.fixture
def v2_crawl(tmp_path):
    root = tmp_path / "y_dataset_pipeline_task_group.crawl_y"
    pain = concept("HP:0012531", "Pain", "phenotypic feature", search_text=["pain"], kg_answers=robokop_edges())
    painless = concept("UMLS:C0234226", "Painless", "phenotypic feature", search_text=["pain"])
    disorder = concept("DOID:0060164", "pain disorder", "disease", search_text=["pain"])
    timema = concept("NCBITaxon:1", "Timema", "organism taxon", search_text=["time"])
    study_concept = concept("UMLS:C2603343", "Study", "activity", search_text=["Study"])
    placeholder = DugStudy(id="phs2.v1.p1", name="Study 2", description="<p>No Study Description Available</p>",
                           type="study", programs=["COVID19"], action="https://dbgap/phs2",
                           parents=[], concepts={study_concept.id: study_concept})
    pain_var = DugVariable(id="phs2_PAIN1.v1.p1", name="PAIN1", description="pain score at time of visit",
                           type="variable", programs=["COVID19"], action="https://dbgap/v.cgi?phv=phs2_PAIN 1",
                           parents=["phs2.v1.p1"], data_type="string", is_cde=False,
                           concepts={c.id: c for c in (pain, painless, disorder, timema)})
    write_folder(root, "phs2.v1.form08.form08.data_dict", [placeholder, pain_var],
                 {c.id: c for c in (pain, painless, disorder, timema, study_concept)})
    phenomenon = concept("UMLS:C9", "a finding", "phenomenon", search_text=["finding"])
    write_folder(root, "phs2.v1.pht000123.Subject_Phenotypes.data_dict",
                 [variable("phs2_AGE.v1.p1", ["phs2.v1.p1"], {phenomenon.id: phenomenon}, "a finding at age")],
                 {phenomenon.id: phenomenon})
    feature = concept("UMLS:C9", "a finding", "phenotypic feature", search_text=["finding"])
    write_folder(root, "phs2.v1.phv00000001.phv00000001.data_dict",
                 [variable("phs2_X.v1.p1", ["phs2.v1.p1"], {feature.id: feature}, "another finding")],
                 {feature.id: feature})
    return root


@pytest.fixture
def v2_kg(v2_crawl, tmp_path):
    builder = KGBuilder()
    builder.build([v2_crawl])
    summary = builder.write(tmp_path / "kg")
    nodes = {n["id"]: n for n in map(orjson.loads, (tmp_path / "kg" / "nodes.jsonl").read_bytes().splitlines())}
    edges = [orjson.loads(line) for line in (tmp_path / "kg" / "edges.jsonl").read_bytes().splitlines()]
    return builder, summary, nodes, edges


def mention(edges, subject, obj):
    [edge] = [e for e in edges if e["predicate"] == biolink.MENTIONS and (e["subject"], e["object"]) == (subject, obj)]
    return edge


def test_candidate_rank_lexical_support_and_tier(v2_kg):
    _, _, _, edges = v2_kg
    pain, painless, disorder, timema = (mention(edges, PAIN_VAR, c) for c in
                                        ("HP:0012531", "UMLS:C0234226", "DOID:0060164", "NCBITaxon:1"))
    assert [(e["candidate_rank"], e["candidate_count"]) for e in (pain, painless, disorder)] == [(1, 3), (2, 3), (3, 3)]
    assert [e["lexical_support"] for e in (pain, painless, disorder)] == ["exact", "none", "token"]
    assert [e["confidence_tier"] for e in (pain, painless, disorder)] == [1, 2, 2]
    # "time" -> Timema: a whole-word span, but a taxon that shares no word with the text.
    assert (timema["candidate_rank"], timema["lexical_support"], timema["confidence_tier"]) == (1, "none", 3)
    # Rank 1 alone isn't tier 1: "another finding" -> "a finding" shares only a word.
    finding = mention(edges, "dbGaP:phs2_X.v1.p1", "UMLS:C9")
    assert (finding["candidate_rank"], finding["lexical_support"], finding["confidence_tier"]) == (1, "token", 2)


def test_program_frequency(v2_kg):
    _, _, _, edges = v2_kg
    # Three COVID19 variables; one mentions Pain, two mention UMLS:C9.
    assert mention(edges, PAIN_VAR, "HP:0012531")["program_frequency"] == round(1 / 3, 6)
    assert mention(edges, "dbGaP:phs2_X.v1.p1", "UMLS:C9")["program_frequency"] == round(2 / 3, 6)
    assert "program_frequency" not in mention(edges, STUDY, "UMLS:C2603343")


def test_placeholder_study_mention_is_boilerplate(v2_kg):
    _, summary, _, edges = v2_kg
    edge = mention(edges, STUDY, "UMLS:C2603343")
    assert edge["span_fields"] == ["boilerplate"]
    assert edge["confidence_tier"] == 3
    assert summary["enrich"]["mentions_by_tier"] == {"1": 2, "2": 3, "3": 2}


def test_robokop_fields_qualifiers_and_ids(v2_kg):
    builder, _, _, edges = v2_kg
    phenotype = [e for e in edges if e["predicate"] == "biolink:has_phenotype"]
    negated = next(e for e in phenotype if e.get("negated"))
    positive = next(e for e in phenotype if not e.get("negated"))
    assert len(phenotype) == 2 and negated["id"] != positive["id"]
    assert positive["id"] == biolink.edge_id("MONDO:1", "biolink:has_phenotype", "HP:0012531",
                                             "infores:hpo-annotations")  # unqualified ids are unchanged
    assert (negated["frequency_qualifier"], negated["has_count"], negated["has_total"], negated["has_percentage"],
            negated["FAERS_llr"], negated["has_evidence"], negated["original_subject"]) == (
        "HP:0040282", 8, 8, 100.0, 3.5, ["ECO:0000304"], "ORPHA:1")
    assert "reasoner" not in negated and "complex_context" not in negated
    assert builder.stats["kg_answer_negated_records"] == 1


def test_robokop_fields_are_biolink_slots():
    tk = biolink.toolkit()
    assert [f for f in biolink.KG_ANSWER_EDGE_FIELDS if tk.get_element(f) is None] == ["FAERS_llr"]


def test_dataset_nodes_and_edges(v2_kg):
    _, _, nodes, edges = v2_kg
    form = nodes["DUG.DATASET:phs2.v1.form08"]
    table = nodes["DUG.DATASET:phs2.v1.Subject_Phenotypes"]
    assert form["category"] == ["biolink:Dataset"] and form["name"] == "form08"
    assert (table["name"], table["dbgap_table"]) == ("Subject_Phenotypes", "pht000123")
    assert not any(n["id"].endswith("phv00000001") for n in nodes.values())  # one-variable folders aren't datasets
    has_part = {(e["subject"], e["object"]) for e in edges if e["predicate"] == biolink.HAS_PART}
    assert {(STUDY, form["id"]), (form["id"], PAIN_VAR), (STUDY, PAIN_VAR)} <= has_part
    assert nodes[PAIN_VAR]["dataset_names"] == ["form08"]


def test_dataset_of_folder_names():
    assert build.dataset_of("phs3.v1.Nox PSG Report.Nox_PSG_Report.data_dict")["name"] == "Nox PSG Report"
    for name in ("phs3.v1.phs3.phs3.data_dict", "phs3.v1.phs3.unnamed.data_dict",
                 "phs3.v1.phv00000001.phv00000001.data_dict", "GapExchange_phs3.v1.p1", "phs1.v1.dd_a.data_dict"):
        assert build.dataset_of(name) is None, name


def test_category_conflict_is_order_independent(v2_crawl):
    folders = sorted(p for p in v2_crawl.iterdir())
    categories = set()
    for order in (folders, folders[::-1]):
        builder = KGBuilder()
        for folder in order:
            builder.add_folder(folder)
        categories.add(builder.nodes["UMLS:C9"]["category"][0])
        assert builder.summary()["counters"]["concept_category_conflicts"] == 1
    assert categories == {"biolink:PhenotypicFeature"}  # deeper than biolink:Phenomenon


def test_iri_spaces_are_encoded(v2_kg):
    _, _, nodes, _ = v2_kg
    assert nodes[PAIN_VAR]["iri"] == "https://dbgap/v.cgi?phv=phs2_PAIN%201"


def test_boilerplate_length():
    access = ('Data Access NOTE: Please refer to the "Authorized Access" section below for information about '
              'how access to the data from this accession differs from many other dbGaP accessions. ')
    assert spans.boilerplate_length(access + "Objective: heart failure") == len(access.rstrip())
    topmed = ("This study is part of the NHLBI Trans-Omics for Precision Medicine (TOPMed) Whole Genome "
              "Sequencing Program. More text. Please check ... whether it applies to this study accession.")
    assert spans.boilerplate_length(topmed + " The study") == len(topmed)
    assert spans.boilerplate_length("<p>No Study Description Available</p>") == 37
    assert spans.boilerplate_length("A real description") == 0


def test_lexical_support_rules():
    def support(text, *terms):
        terms = [t.lower() for t in terms]
        return spans.lexical_support(text.lower(), spans.tokens(text), terms, set().union(*map(spans.tokens, terms)))
    assert support("Systolic blood pressure (mmHg)", "Blood Pressure") == "exact"
    assert support("pressure readings", "Blood Pressure") == "token"
    assert support("time of visit", "Timema") == "none"
    assert support("the and of it", "and the other at") == "none"  # stopwords and short words aren't shared words
    assert support("painless", "pain") == "none"  # inside a longer word isn't a phrase match


def test_parallel_matches_sequential_with_node_types(v2_crawl, tmp_path):
    types = {"MONDO:1": ["biolink:Disease", "biolink:DiseaseOrPhenotypicFeature"], "X:unknown": []}
    builder = KGBuilder()
    builder.build([v2_crawl])
    builder.write(tmp_path / "sequential", node_types=types)
    summary = pipeline.run([v2_crawl], tmp_path / "parallel", workers=2, chunk_bytes=1, buckets=3, node_types=types)
    for name in ("nodes.jsonl", "edges.jsonl"):
        assert (tmp_path / "parallel" / name).read_bytes() == (tmp_path / "sequential" / name).read_bytes()
    nodes = {n["id"]: n for n in map(orjson.loads, (tmp_path / "parallel" / "nodes.jsonl").read_bytes().splitlines())}
    assert nodes["MONDO:1"]["category"] == ["biolink:Disease"]
    assert nodes["X:unknown"]["category"] == ["biolink:NamedThing"]
    assert summary["enrich"]["named_thing_typing"] == {"applied": 1, "no_biolink_category": 1}
    assert summary["nodes_by_category"]["biolink:Disease"] == 2  # DOID:0060164 and MONDO:1


def test_fetch_node_types_writes_cache(v2_kg, tmp_path, monkeypatch):
    calls = []

    def fake_request(url, payload=None, timeout=120):
        calls.append(url)
        if url.endswith("/status"):
            return {"babel_version": "test"}
        return {curie: ({"type": ["biolink:Disease"]} if curie == "MONDO:1" else None) for curie in payload["curies"]}

    monkeypatch.setattr(nodenorm, "_request", fake_request)
    cache = nodenorm.fetch_node_types(tmp_path / "kg", tmp_path / "types.json")
    assert cache["types"] == {"MONDO:1": ["biolink:Disease"], "X:unknown": []}
    assert nodenorm.load_node_types(tmp_path / "types.json") == cache["types"]
    assert cache["status"] == {"babel_version": "test"}
    assert enrich.category_from_types(["biolink:NotAType", "biolink:Disease"]) == "biolink:Disease"
