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
NAMED_THING = "biolink:NamedThing"
ASSOCIATION = "biolink:Association"

HAS_PART = "biolink:has_part"
MENTIONS = "biolink:mentions"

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


def edge_id(subject: str, predicate: str, obj: str, source: str) -> str:
    key = f"{subject}|{predicate}|{obj}|{source}".encode()
    return hashlib.blake2b(key, digest_size=16).hexdigest()


def make_edge(subject: str, predicate: str, obj: str, provenance: dict, **props) -> dict:
    edge = {
        "id": edge_id(subject, predicate, obj, provenance["primary_knowledge_source"]),
        "subject": subject,
        "predicate": predicate,
        "object": obj,
        **provenance,
    }
    edge.update({k: v for k, v in props.items() if v not in (None, "", [])})
    return edge
