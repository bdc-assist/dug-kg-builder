"""Fixtures that jsonpickle-encode objects shaped like Dug's, so tests exercise
real ``py/object`` / ``py/state`` / ``py/id`` output rather than hand-written JSON."""

import gzip
from pathlib import Path

import jsonpickle
import pytest


class _Pydantic:
    """Pickles like a pydantic v2 model: state wrapped in ``__dict__``."""

    def __init__(self, **fields):
        self.__dict__.update(fields)

    def __getstate__(self):
        return {"__dict__": dict(self.__dict__), "__pydantic_fields_set__": []}


def _named(name: str, module: str, base: type = _Pydantic) -> type:
    cls = type(name, (base,), {})
    cls.__module__ = module
    return cls


DugStudy = _named("DugStudy", "dug_data_model.v2.study")
DugVariable = _named("DugVariable", "dug_data_model.v2.variable")
DugConcept = _named("DugConcept", "dug_data_model.v2.concept")
DugIdentifier = _named("DugIdentifier", "dug.core.annotators._base", object)
QueryKG = _named("QueryKG", "dug.core.tranql", object)


def identifier(curie, types, synonyms=(), equivalents=(), search_text=()):
    ident = DugIdentifier()
    ident.__dict__.update(id=curie, label=curie, description="", types=types,
                          synonyms=list(synonyms), equivalent_identifiers=list(equivalents),
                          search_text=sorted(search_text), purl=f"http://example.org/{curie}")
    return ident


def concept(curie, name, types, kg_answers=None, search_text=(), **kw):
    # Like Dug, search_terms carries the matched spans as well as the name.
    return DugConcept(id=curie, name=name, description="", type="concept", concept_type=types,
                      search_terms=[name, *search_text],
                      identifiers={curie: identifier(curie, types, search_text=search_text, **kw)},
                      kg_answers=kg_answers or {}, concepts={})


def study(study_id, concepts):
    return DugStudy(id=study_id, name=f"Study {study_id}", description="<p>About covid-19 &amp; more</p>",
                    type="study", programs=["COVID19"], action=f"https://dbgap/{study_id}",
                    parents=[], concepts=concepts)


def variable(var_id, parents, concepts, description="a variable"):
    return DugVariable(id=var_id, name=var_id.split("_", 1)[1].rsplit(".v", 1)[0], description=description,
                       type="variable", programs=["COVID19"], action="", parents=parents,
                       concepts=concepts, data_type="string", is_cde=False)


def kg_answer(subject, obj, predicate, categories):
    answer = QueryKG()
    answer.kg = {"knowledge_graph": {
        "nodes": {subject: {"id": subject, "name": subject, "synonyms": None},
                  obj: {"id": obj, "name": obj, "synonyms": ["alt"]}},
        "edges": {"e1": {"id": "e1", "subject": subject, "object": obj, "predicate": predicate,
                         "category": categories, "primary_knowledge_source": "infores:mondo",
                         "knowledge_level": "not_provided", "agent_type": "not_provided",
                         "publications": []}},
    }}
    return answer


def write_folder(root: Path, name: str, elements, expanded, gzipped=False) -> Path:
    folder = root / name
    folder.mkdir(parents=True)
    for filename, obj in (("elements.txt", elements), ("expanded_concepts.txt", expanded)):
        data = jsonpickle.encode(obj, keys=True).encode()
        (folder / filename).write_bytes(gzip.compress(data) if gzipped else data)
    return folder


@pytest.fixture
def crawl_dir(tmp_path: Path) -> Path:
    """Two data dictionaries of one study that share a variable, plus an empty GapExchange folder."""
    root = tmp_path / "x_dataset_pipeline_task_group.crawl_x"
    covid = concept("MONDO:0100096", "COVID-19", "disease",
                    kg_answers={"k": kg_answer("MONDO:0100096", "HP:0041051", "biolink:has_phenotype",
                                               ["biolink:EntityToPhenotypicFeatureAssociationMixin",
                                                "biolink:DiseaseToPhenotypicFeatureAssociation",
                                                "biolink:Association"])},
                    equivalents=["DOID:0080600"], synonyms=["COVID19"],
                    search_text=["covid-19", "covid-1"])
    ageusia = concept("HP:0041051", "Ageusia", "phenotypic feature", search_text=["loss of taste"])
    gene_thing = concept("UMLS:C1", "Some gene thing", "genomic entity",  # a mixin, not a category
                         search_text=["sympt"])
    il1 = concept("UMLS:C2", "Interleukin-1", "protein", search_text=["interleukin-1"])

    # Same concept object referenced from study and variable -> jsonpickle emits py/id refs.
    write_folder(root, "phs1.v1.dd_a.data_dict",
                 [study("phs1.v1.p1", {covid.id: covid}),
                  variable("phs1_age.v1.p1", ["phs1.v1.p1"], {covid.id: covid, gene_thing.id: gene_thing},
                           description="age at covid-19 symptom onset"),
                  variable("phs1_il-18 (pg_ml).v1.p1", ["phs1.v1.p1"], {il1.id: il1},
                           description="interleukin-18 concentration")],
                 {covid.id: covid, gene_thing.id: gene_thing, il1.id: il1})
    write_folder(root, "phs1.v1.dd_b.data_dict",
                 [study("phs1.v1.p1", {}),
                  variable("phs1_age.v1.p1", ["phs1.v1.p1", "phs1.v2.p1"], {ageusia.id: ageusia},
                           description="age at covid-19 symptom onset")],
                 {ageusia.id: ageusia}, gzipped=True)
    write_folder(root, "GapExchange_phs1.v1.p1", [], {})
    return root
