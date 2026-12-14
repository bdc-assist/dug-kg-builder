"""Lexical mentions: phrase and alias matches added where Dug's annotator missed them."""

import orjson
import pytest
from conftest import DugStudy, concept, variable, write_folder

from dug_bot_kg import biolink, build, lexical, pipeline
from dug_bot_kg.build import KGBuilder

COPD = "MONDO:0005002"
SEEN, PHRASE, ACRONYM, DARK, INSIDE = (f"dbGaP:phs9_{n}.v1.p1" for n in ("SEEN", "PHRASE", "ACRONYM", "DARK", "INSIDE"))
STUDY = "dbGaP:phs9.v1.p1"


def test_matcher_whole_words_any_case_same_punctuation():
    matcher = lexical.Matcher([("C:1", "heart attack"), ("C:2", "COVID-19"), ("C:3", "COPD")])
    found = matcher.find("Heart  Attack? had COVID 19, copd; COPDGene")
    assert set(found) == {"C:3"}  # two spaces and "COVID 19" don't match; "COPDGene" isn't a whole word
    found = matcher.find("Heart attack after covid-19 (COPD)")
    assert {c: sorted(h["spans"]) for c, h in found.items()} == {
        "C:1": ["Heart attack"], "C:2": ["covid-19"], "C:3": ["COPD"]}
    assert matcher.find("COPD then copd", start=5)["C:3"]["spans"] == {"copd"}


def test_is_phrase():
    assert [lexical.is_phrase(t) for t in ("heart attack", "shortness of breath", "follow up", "do not",
                                           "Pain", "COPD", "a finding")] == [True, True, False, False,
                                                                            False, False, False]


@pytest.fixture
def lexical_crawl(tmp_path):
    root = tmp_path / "z_dataset_pipeline_task_group.crawl_z"
    copd = concept(COPD, "chronic obstructive pulmonary disease", "disease", synonyms=["COPD"],
                   search_text=["chronic obstructive pulmonary disease"])
    other = concept("HP:0012735", "Cough", "phenotypic feature", search_text=["cough"])
    study = DugStudy(id="phs9.v1.p1", name="Lung study", type="study", programs=["BioLINCC"], parents=[],
                     action="", concepts={},
                     description="Data Access NOTE: COPD data differs from many other dbGaP accessions. "
                                 "A cohort with chronic obstructive pulmonary disease.")
    elements = [
        study,
        variable("phs9_SEEN.v1.p1", ["phs9.v1.p1"], {copd.id: copd}, "chronic obstructive pulmonary disease"),
        variable("phs9_PHRASE.v1.p1", ["phs9.v1.p1"], {other.id: other},
                 "cough or Chronic Obstructive Pulmonary Disease"),
        variable("phs9_ACRONYM.v1.p1", ["phs9.v1.p1"], {other.id: other}, "have you ever had copd? cough"),
        variable("phs9_DARK.v1.p1", ["phs9.v1.p1"], {}, "COPD exacerbations"),
        variable("phs9_INSIDE.v1.p1", ["phs9.v1.p1"], {}, "copdgene visit"),
    ]
    write_folder(root, "phs9.v1.dd.data_dict", elements, {copd.id: copd, other.id: other})
    return root


@pytest.fixture
def lexical_kg(lexical_crawl, tmp_path):
    builder = KGBuilder()
    builder.build([lexical_crawl])
    summary = builder.write(tmp_path / "kg")
    edges = [orjson.loads(line) for line in (tmp_path / "kg" / "edges.jsonl").read_bytes().splitlines()]
    return summary, edges


def copd_mentions(edges):
    return {e["subject"]: e for e in edges if e["predicate"] == biolink.MENTIONS and e["object"] == COPD}


def test_lexical_mentions_fill_annotator_gaps(lexical_kg):
    summary, edges = lexical_kg
    found = copd_mentions(edges)
    assert set(found) == {SEEN, PHRASE, ACRONYM, DARK, STUDY}
    assert "link_source" not in found[SEEN]  # Dug's own edge, not duplicated
    for subject in (PHRASE, ACRONYM, DARK, STUDY):
        edge = found[subject]
        assert (edge["link_source"], edge["lexical_support"], edge["confidence_tier"]) == ("lexical", "exact", 1)
        assert edge["span_provenance"] == lexical.SPAN_PROVENANCE and "candidate_rank" not in edge
        assert "program_frequency" in edge or subject == STUDY
    assert found[PHRASE]["matched_spans"] == ["Chronic Obstructive Pulmonary Disease"]
    assert found[ACRONYM]["matched_spans"] == ["copd"]  # the reviewed alias
    assert found[DARK]["span_fields"] == ["description"]
    # "COPD" in the Data Access NOTE is boilerplate; only the real description counts.
    assert found[STUDY]["matched_spans"] == ["chronic obstructive pulmonary disease"]
    assert summary["enrich"]["lexical"]["edges_added"] == 4
    assert edges == sorted(edges, key=build.edge_sort_key)


def test_hub_concepts_are_skipped(lexical_crawl, tmp_path, monkeypatch):
    monkeypatch.setattr(lexical, "MAX_DUG_VARIABLES", 0)
    monkeypatch.setattr(lexical, "load_aliases", list)
    builder = KGBuilder()
    builder.build([lexical_crawl])
    summary = builder.write(tmp_path / "kg")
    assert summary["enrich"]["lexical"]["edges_added"] == 0
    assert summary["enrich"]["lexical"]["concepts_skipped_hub"] == 2


def test_parallel_build_has_the_same_lexical_mentions(lexical_crawl, lexical_kg, tmp_path):
    _, edges = lexical_kg
    pipeline.run([lexical_crawl], tmp_path / "parallel", workers=2)
    assert (tmp_path / "parallel" / "edges.jsonl").read_bytes() == b"".join(map(build.edge_line, edges))


def test_aliases_name_one_concept_each_and_parse():
    aliases = lexical.load_aliases()
    assert all(set(a) == {"term", "concept"} and a["term"] and ":" in a["concept"] for a in aliases)
    assert len({(a["term"].lower(), a["concept"]) for a in aliases}) == len(aliases)
