import gzip

import jsonpickle
import orjson
import pytest

from dug_bot_kg import biolink
from dug_bot_kg.build import KGBuilder, clean_text, dbgap_curie
from dug_bot_kg.io import DecodeError, decode, load_pickled, read_gzip_or_plain_text
from dug_bot_kg.spans import ml_ready_desc

IL_VAR = "dbGaP:phs1_il-18%20%28pg_ml%29.v1.p1"


class ClassDefinitionName(str):
    """Pickles like linkml_runtime's ClassDefinitionName (py/newargs)."""


ClassDefinitionName.__module__ = "linkml_runtime.linkml_model.meta"


def test_read_gzip_or_plain_text(tmp_path):
    (tmp_path / "plain.txt").write_text("[1]")
    (tmp_path / "gz.txt").write_bytes(gzip.compress(b"[2]"))
    assert read_gzip_or_plain_text(tmp_path / "plain.txt") == "[1]"
    assert read_gzip_or_plain_text(tmp_path / "gz.txt") == "[2]"


def test_load_pickled_resolves_py_id_refs(crawl_dir):
    path = crawl_dir / "phs1.v1.dd_a.data_dict" / "elements.txt"
    assert '"py/id"' in path.read_text()
    study, variable, _ = load_pickled(path)
    assert study["type"] == "study" and study["id"] == "phs1.v1.p1"
    shared = variable["concepts"]["MONDO:0100096"]
    assert shared is study["concepts"]["MONDO:0100096"]
    assert shared["name"] == "COVID-19"
    assert shared["identifiers"]["MONDO:0100096"]["types"] == "disease"
    # Pydantic state is unwrapped: fields only, no __pydantic_fields_set__ etc.
    assert not any(key.startswith("__") for key in study)


def test_load_pickled_empty(tmp_path):
    (tmp_path / "e.txt").write_text("")
    assert load_pickled(tmp_path / "e.txt") is None


def test_decode_str_subclass_tuple_and_set():
    data = orjson.loads(jsonpickle.encode(
        {"types": ClassDefinitionName("information content entity"), "t": ("a", ["b"]), "s": {"x"}}, keys=True))
    assert '"py/newargs"' in orjson.dumps(data).decode()
    decoded = decode(data)
    assert decoded["types"] == "information content entity" and type(decoded["types"]) is str
    assert decoded["t"] == ("a", ["b"])
    assert decoded["s"] == ["x"]


def test_decode_matches_jsonpickle_reference_numbering():
    # Refs count every object, dict and list in jsonpickle's visiting order; tuples and sets don't count.
    inner = {"k": "v"}
    shared = [inner, ("t", [1])]
    data = orjson.loads(jsonpickle.encode([shared, {"x": shared, "y": inner}], keys=True))
    first, second = decode(data)
    assert second["x"] is first and second["y"] is first[0]


@pytest.mark.parametrize("data, message", [
    ([{"py/id": 5}], "py/id 5"),
    ({"a": {"py/reduce": []}}, "unsupported"),
    ({"py/object": "x.Y", "py/newargs": {"py/tuple": [1, 2]}}, "py/newargs"),
])
def test_decode_rejects_unknown_shapes(data, message):
    with pytest.raises(DecodeError, match=message):
        decode(data)

@pytest.mark.parametrize("name, expected", [
    ("phenotypic feature", "biolink:PhenotypicFeature"),
    ("information content entity", "biolink:InformationContentEntity"),
    ("genomic entity", None),  # mixin
    ("not a biolink thing", None),
])
def test_category_for(name, expected):
    assert biolink.category_for(name) == expected


def test_association_category_skips_mixins():
    assert biolink.association_category((
        "biolink:EntityToPhenotypicFeatureAssociationMixin",
        "biolink:DiseaseToPhenotypicFeatureAssociation",
    )) == "biolink:DiseaseToPhenotypicFeatureAssociation"
    assert biolink.association_category(()) == "biolink:Association"


def test_clean_text():
    assert clean_text("<p>About &amp;\n more</p>") == "About & more"


@pytest.fixture
def built(crawl_dir):
    builder = KGBuilder()
    builder.build([crawl_dir])
    return builder


def triples(builder, predicate):
    return {(e["subject"], e["object"]) for e in builder.edges.values() if e["predicate"] == predicate}


def test_nodes_and_categories(built):
    cats = {k: n["category"] for k, n in built.nodes.items()}
    assert cats["dbGaP:phs1.v1.p1"] == ["biolink:Study"]
    assert cats["dbGaP:phs1_age.v1.p1"] == ["biolink:StudyVariable"]
    assert cats["MONDO:0100096"] == ["biolink:Disease"]
    assert cats["UMLS:C1"] == ["biolink:NamedThing"]
    # Seen first as an untyped kg_answers neighbour, then upgraded by its own concept record.
    assert cats["HP:0041051"] == ["biolink:PhenotypicFeature"]
    assert built.nodes["dbGaP:phs1.v1.p1"]["description"] == "About covid-19 & more"
    assert built.nodes["MONDO:0100096"]["equivalent_identifiers"] == ["DOID:0080600"]


def test_duplicate_variable_merged(built):
    assert built.stats["duplicate_variable_objects"] == 1
    assert triples(built, biolink.MENTIONS) >= {
        ("dbGaP:phs1_age.v1.p1", "MONDO:0100096"),
        ("dbGaP:phs1_age.v1.p1", "UMLS:C1"),
        ("dbGaP:phs1_age.v1.p1", "HP:0041051"),
        ("dbGaP:phs1.v1.p1", "MONDO:0100096"),
    }


def test_has_part_and_placeholder_study(built):
    assert triples(built, biolink.HAS_PART) == {
        ("dbGaP:phs1.v1.p1", "dbGaP:phs1_age.v1.p1"),
        ("dbGaP:phs1.v2.p1", "dbGaP:phs1_age.v1.p1"),
        ("dbGaP:phs1.v1.p1", IL_VAR),
    }
    assert built.nodes["dbGaP:phs1.v2.p1"] == {"id": "dbGaP:phs1.v2.p1", "category": ["biolink:Study"]}
    assert built.stats["placeholder_studies"] == 1


def test_kg_answer_edge(built):
    [edge] = [e for e in built.edges.values() if e["predicate"] == "biolink:has_phenotype"]
    assert (edge["subject"], edge["object"]) == ("MONDO:0100096", "HP:0041051")
    assert edge["category"] == ["biolink:DiseaseToPhenotypicFeatureAssociation"]
    assert edge["primary_knowledge_source"] == "infores:mondo"
    assert "publications" not in edge


def test_folder_counts(built):
    assert built.stats["folders_processed"] == 2
    assert built.stats["folders_empty"] == 1
    assert built.failed_folders == []


def test_write_is_consistent(built, tmp_path):
    summary = built.write(tmp_path / "out")
    nodes = [orjson.loads(line) for line in (tmp_path / "out" / "nodes.jsonl").read_bytes().splitlines()]
    edges = [orjson.loads(line) for line in (tmp_path / "out" / "edges.jsonl").read_bytes().splitlines()]
    ids = {n["id"] for n in nodes}
    assert len(ids) == len(nodes) == summary["nodes"]
    assert all(e["subject"] in ids and e["object"] in ids for e in edges)
    assert all(e["predicate"] for e in edges)


def mention(builder, subject, obj):
    [edge] = [e for e in builder.edges.values()
              if e["predicate"] == biolink.MENTIONS and (e["subject"], e["object"]) == (subject, obj)]
    return edge


def test_dbgap_curie_encodes_unsafe_characters():
    assert dbgap_curie("phs1_age.v1.p1") == "dbGaP:phs1_age.v1.p1"
    assert dbgap_curie("phs1_il-18 (pg_ml).v1.p1") == IL_VAR


def test_unsafe_variable_id_keeps_dug_id(built):
    node = built.nodes[IL_VAR]
    assert node["dug_id"] == "phs1_il-18 (pg_ml).v1.p1"
    assert built.stats["variable_ids_percent_encoded"] == 1
    assert ("dbGaP:phs1.v1.p1", IL_VAR) in triples(built, biolink.HAS_PART)


def test_concept_synonyms_exclude_matched_spans(built):
    assert built.nodes["MONDO:0100096"]["synonyms"] == ["COVID19"]
    assert "synonyms" not in built.nodes["UMLS:C1"] or built.nodes["UMLS:C1"]["synonyms"] == []


def test_mentions_carry_reconstructed_spans(built):
    edge = mention(built, "dbGaP:phs1_age.v1.p1", "MONDO:0100096")
    assert edge["matched_spans"] == ["covid-1", "covid-19"]
    assert edge["within_word_spans"] == ["covid-1"]  # only ever inside "covid-19"
    assert edge["span_fields"] == ["description"]
    assert edge["span_provenance"] == "reconstructed_from_pooled_search_text"
    assert "aggregator_knowledge_source" not in edge


def test_within_word_fragment_flagged(built):
    edge = mention(built, "dbGaP:phs1_age.v1.p1", "UMLS:C1")
    assert edge["matched_spans"] == ["sympt"] and edge["within_word_spans"] == ["sympt"]
    edge = mention(built, IL_VAR, "UMLS:C2")
    assert edge["within_word_spans"] == ["interleukin-1"]  # inside "interleukin-18"


def test_span_not_found_and_merge_across_folders(built):
    # Ageusia's span never occurs in the variable text; the edge exists but has no spans.
    edge = mention(built, "dbGaP:phs1_age.v1.p1", "HP:0041051")
    assert "matched_spans" not in edge
    assert built.stats["mentions_span_not_found"] == 1


def test_study_mentions_use_raw_description(built):
    edge = mention(built, "dbGaP:phs1.v1.p1", "MONDO:0100096")
    assert edge["matched_spans"] == ["covid-1", "covid-19"]
    assert edge["span_fields"] == ["description"]


def test_ml_ready_desc_matches_dug():
    v = {"type": "variable", "name": "cd40l", "description": "cluster of differentiation 40 ligand concentration"}
    assert ml_ready_desc(v) == ("cd40l (cd 40 l): cluster of differentiation 40 ligand concentration", 17)
    v["name"] = "age"
    assert ml_ready_desc(v)[0] == "age: cluster of differentiation 40 ligand concentration"
