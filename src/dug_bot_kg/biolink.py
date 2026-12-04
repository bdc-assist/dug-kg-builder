"""Biolink Model lookups and KGX node/edge constructors.

bmt normally downloads the Biolink YAML and predicate map from
raw.githubusercontent.com at startup; that host is unreachable from some
RENCI machines, so the matching 4.2.2 files are vendored in ``resources/``.
"""

import hashlib
from functools import cache
from importlib.resources import files

import yaml
from bmt import Toolkit
from linkml_runtime.utils.schemaview import SchemaView

STUDY = "biolink:Study"
STUDY_VARIABLE = "biolink:StudyVariable"
DATASET = "biolink:Dataset"
NAMED_THING = "biolink:NamedThing"
ORGANISM_TAXON = "biolink:OrganismTaxon"
ASSOCIATION = "biolink:Association"

HAS_PART = "biolink:has_part"
MENTIONS = "biolink:mentions"

# Raw kg_answers (TRAPI) edge fields carried into the KG besides id/subject/predicate/object and
# provenance: the Biolink slots ROBOKOP sends, plus FAERS_llr. Dropped: reasoner (always
# ["redis:test"]), hetio_source, drugmechdb_path_id, complex_context.
QUALIFIER_FIELDS = ("negated", "qualified_predicate", "object_aspect_qualifier", "object_direction_qualifier",
                    "frequency_qualifier", "onset_qualifier", "sex_qualifier")
KG_ANSWER_EDGE_FIELDS = (*QUALIFIER_FIELDS, "has_evidence", "has_percentage", "has_quotient", "has_count",
                         "has_total", "original_subject", "original_object", "provided_by", "FAERS_llr")
# ROBOKOP sends these as strings; Biolink's ranges are double / integer.
NUMERIC_FIELDS = {"has_percentage": float, "has_quotient": float, "has_count": int, "has_total": int}

# Provenance for the edges this project asserts itself (kg_answers edges keep their own).
HAS_PART_PROVENANCE = {
    "primary_knowledge_source": "infores:dbgap",
    "knowledge_level": "knowledge_assertion",
    "agent_type": "manual_agent",
}
MENTIONS_PROVENANCE = {
    "primary_knowledge_source": "infores:dbgap",
    "knowledge_level": "not_provided",
    "agent_type": "text_mining_agent",
}


class LocalToolkit(Toolkit):
    """bmt Toolkit built from local schema files instead of GitHub URLs."""

    def __init__(self, schema: str, predicate_map: str) -> None:
        self.view = SchemaView(schema)
        with open(predicate_map) as stream:
            self.pmap = yaml.safe_load(stream)


@cache
def toolkit() -> Toolkit:
    resources = files("dug_bot_kg") / "resources"
    return LocalToolkit(
        str(resources / "biolink-model.yaml"),
        str(resources / "predicate_mapping.yaml"),
    )


@cache
def category_for(type_name: str) -> str | None:
    """Map a Dug/Biolink type name ("phenotypic feature") to a Biolink class CURIE.

    Returns None for unknown names and for mixins, which are not valid categories.
    """
    tk = toolkit()
    element = tk.get_element(type_name)
    if element is None or not tk.is_category(element.name):
        return None
    return element.class_uri


@cache
def association_category(categories: tuple[str, ...]) -> str:
    """Pick the first concrete association class from a TRAPI edge's category list."""
    tk = toolkit()
    for curie in categories:
        element = tk.get_element(curie)
        if element is None or tk.is_mixin(element.name):
            continue
        if ASSOCIATION in tk.get_ancestors(element.name, formatted=True):
            return element.class_uri
    return ASSOCIATION


@cache
def is_predicate(curie: str) -> bool:
    return toolkit().is_predicate(curie)


@cache
def category_depth(curie: str) -> int:
    """Number of is_a ancestors of a class, itself included; 0 for names Biolink doesn't know."""
    tk = toolkit()
    element = tk.get_element(curie)
    return len(tk.get_ancestors(element.name, reflexive=True, mixin=False)) if element else 0


def edge_id(subject: str, predicate: str, obj: str, source: str, qualifiers: dict | None = None) -> str:
    """Stable edge id. Qualifiers (and negated=true) are part of it, so a negated or qualified
    statement never merges with the plain one; edges without them keep their old ids."""
    key = f"{subject}|{predicate}|{obj}|{source}"
    for name, value in sorted((qualifiers or {}).items()):
        if value not in (None, False, ""):
            key += f"|{name}={value}"
    return hashlib.blake2b(key.encode(), digest_size=16).hexdigest()


def make_edge(subject: str, predicate: str, obj: str, provenance: dict, qualifiers: dict | None = None,
              **props) -> dict:
    edge = {
        "id": edge_id(subject, predicate, obj, provenance["primary_knowledge_source"], qualifiers),
        "subject": subject,
        "predicate": predicate,
        "object": obj,
        **provenance,
    }
    edge.update({k: v for k, v in props.items() if v not in (None, "", [])})
    return edge
