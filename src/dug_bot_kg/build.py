"""Build a KGX graph from Dug annotate_and_index crawl folders.

Shape:
    biolink:Study -[biolink:has_part]-> biolink:StudyVariable
    biolink:Study -[biolink:has_part]-> biolink:Dataset -[biolink:has_part]-> biolink:StudyVariable
        (datasets are the named data dictionaries: RECOVER/BioLINCC forms, dbGaP pht tables)
    (biolink:Study | biolink:StudyVariable) -[biolink:mentions]-> concept (biolink:NamedThing or a subclass)
    concept -[<kg_answers predicate>]-> concept   (edges Dug fetched during concept expansion)
"""

import html
import logging
import re
from collections import Counter
from collections.abc import Iterable
from pathlib import Path
from typing import Any
from urllib.parse import quote

import orjson

from . import biolink, enrich, spans
from .io import load_pickled

logger = logging.getLogger(__name__)

ELEMENTS_FILE = "elements.txt"
CONCEPTS_FILE = "expanded_concepts.txt"
ID_PREFIX = "dbGaP:"
# A local prefix on purpose: these ids are folder names, not dbGaP accessions.
DATASET_PREFIX = "DUG.DATASET:"
# "_categories" holds every category a concept was given, so the choice and the conflict count
# don't depend on folder order; it is dropped on output.
LIST_PROPERTIES = ("category", "synonyms", "programs", "equivalent_identifiers", "dataset_names", "_categories")
SPAN_PROPERTIES = ("matched_spans", "within_word_spans", "span_fields")
# Characters allowed unescaped in the local part of study/variable CURIEs.
CURIE_SAFE = "._-~"
# Characters left as they are in IRIs: URI delimiters and existing %-escapes.
IRI_SAFE = ":/?#[]@!$&'()*+,;=%~"
TAG_RE = re.compile(r"<[^>]+>")
SPACE_RE = re.compile(r"\s+")
# <study>.<version>.<label>.<file stem>.data_dict; the label is a form/table name or a pht accession.
DATA_DICT_RE = re.compile(r"^(phs\d+)\.(v\d+)\.([^.]+)\.([^.]+)\.data_dict$")
PHT_RE = re.compile(r"pht\d+")
PHV_RE = re.compile(r"phv\d+")


def clean_text(text: str | None) -> str:
    """Strip HTML tags/entities and collapse whitespace."""
    if not text:
        return ""
    return SPACE_RE.sub(" ", html.unescape(TAG_RE.sub(" ", text))).strip()


def curie(prefix: str, local: str) -> str:
    """CURIE with spaces and other unsafe characters in the local part percent-encoded."""
    return prefix + quote(local, safe=CURIE_SAFE)


def dbgap_curie(dug_id: str) -> str:
    """CURIE for a Dug study/variable id."""
    return curie(ID_PREFIX, dug_id)


def safe_iri(iri: str | None) -> str | None:
    """Percent-encode spaces and other characters that aren't allowed in a URI."""
    return quote(iri, safe=IRI_SAFE) if iri else None


def dataset_of(folder_name: str) -> dict | None:
    """The dataset a data-dictionary folder holds, or None when the folder isn't a named form or table
    (one variable per folder, the whole study, "unnamed", GapExchange)."""
    match = DATA_DICT_RE.match(folder_name)
    if not match:
        return None
    study, version, label, stem = match.groups()
    if PHV_RE.fullmatch(stem) or stem in (study, "unnamed"):
        return None
    is_table = PHT_RE.fullmatch(label) is not None
    dataset = {"id": curie(DATASET_PREFIX, f"{study}.{version}.{stem}"), "name": stem if is_table else label}
    if is_table:
        dataset["dbgap_table"] = label
    return dataset


def preferred_category(categories: Iterable[str]) -> str:
    """The deepest Biolink class; ties go to the alphabetically first, so the order seen doesn't matter."""
    return min(categories, key=lambda category: (-biolink.category_depth(category), category))


def specific_categories(node: dict) -> list[str]:
    return [c for c in node.get("_categories", node["category"]) if c != biolink.NAMED_THING]


def number(value: str, kind: type) -> int | float | str:
    """Parse a numeric string as ``kind``; "8.0" counts as an int. Unparseable values come back as is."""
    try:
        parsed = float(value)
    except ValueError:
        return value
    if kind is int:
        return int(parsed) if parsed.is_integer() else value
    return parsed


def type_names(types: Any) -> list[str]:
    """Normalise DugIdentifier.types / concept_type (str, list or None) to a list of names."""
    if not types:
        return []
    if isinstance(types, str):
        return [str(types)]
    return [str(t) for t in types if t]


def first_category(*candidates: Any) -> str:
    for types in candidates:
        for name in type_names(types):
            if category := biolink.category_for(name):
                return category
    return biolink.NAMED_THING


def edge_sort_key(edge: dict) -> tuple[str, str, str, str]:
    return edge["subject"], edge["predicate"], edge["object"], edge["id"]


def _canonical_line(record: dict, leading: tuple[str, ...]) -> bytes:
    # Merging appends late-arriving keys, so key order would depend on input order; fix it here.
    ordered = {key: record[key] for key in leading if key in record}
    ordered.update(sorted((k, v) for k, v in record.items() if k not in ordered))
    return orjson.dumps(ordered, option=orjson.OPT_APPEND_NEWLINE)


def node_line(node: dict) -> bytes:
    """One nodes.jsonl line; empty and private (``_``) properties are dropped."""
    return _canonical_line({k: v for k, v in node.items() if v not in (None, "", []) and not k.startswith("_")},
                           ("id", "category", "name", "description"))


def edge_line(edge: dict) -> bytes:
    return _canonical_line(edge, ("id", "subject", "predicate", "object"))


def crawl_folders(crawl_dirs: Iterable[Path]) -> Iterable[Path]:
    """Yield every per-data-dictionary folder that holds an elements.txt."""
    for crawl_dir in crawl_dirs:
        for folder in sorted(Path(crawl_dir).iterdir()):
            if (folder / ELEMENTS_FILE).is_file():
                yield folder


def merge_node(existing: dict, node: dict) -> None:
    """Fold a later record of the same node into ``existing``.

    Applied in input order this is associative, so per-chunk partial merges can
    be combined chunk by chunk and give the same result as one sequential pass.
    The category is the preferred one of all seen (a bare kg_answers neighbour is
    NamedThing, which always loses), so it doesn't depend on that order at all.
    """
    categories = {*existing["category"], *node["category"]}
    for key, value in node.items():
        if key in LIST_PROPERTIES and key != "category":
            existing[key] = sorted(set(existing.get(key, [])) | set(value))
        elif not existing.get(key) and value not in (None, ""):
            existing[key] = value
    existing["category"] = [preferred_category(categories | set(existing.get("_categories", [])))]


def merge_edge(existing: dict, edge: dict) -> None:
    """Fold a later record of the same edge into ``existing`` (associative, like ``merge_node``)."""
    for key, value in edge.items():
        if key == "candidate_rank":
            # The best position any folder gave the concept, with that folder's group size.
            new = (value, -edge["candidate_count"])
            if "candidate_rank" not in existing or new < (existing["candidate_rank"], -existing["candidate_count"]):
                existing["candidate_rank"], existing["candidate_count"] = value, edge["candidate_count"]
        elif key == "lexical_support":
            existing[key] = max(existing.get(key, value), value, key=spans.LEXICAL_ORDER.index)
        elif isinstance(value, list) and key != "category":
            # Spans, publications, evidence: keep everything any folder saw.
            existing[key] = sorted(set(existing.get(key, [])) | set(value))
        elif key not in existing and key != "candidate_count":
            existing[key] = value


class KGBuilder:
    def __init__(self) -> None:
        self.nodes: dict[str, dict] = {}
        self.edges: dict[str, dict] = {}
        self.stats: Counter = Counter()
        self.failed_folders: list[str] = []
        # (curie, concept object) -> lexical terms, so a folder's concepts are added and tokenized once.
        self._concept_terms: dict[tuple[str, int], tuple[list[str], set[str]]] = {}

    # -- graph primitives -------------------------------------------------

    def add_node(self, node: dict) -> None:
        existing = self.nodes.get(node["id"])
        if existing is None:
            self.nodes[node["id"]] = node
        else:
            merge_node(existing, node)

    def add_edge(self, edge: dict) -> None:
        existing = self.edges.setdefault(edge["id"], edge)
        if existing is not edge:
            merge_edge(existing, edge)

    # -- Dug element mapping ----------------------------------------------

    def add_study(self, study: dict) -> str:
        node_id = dbgap_curie(study["id"])
        self.add_node({
            "id": node_id,
            "dug_id": study["id"],
            "category": [biolink.STUDY],
            "name": study.get("name"),
            "description": clean_text(study.get("description")),
            "programs": list(study.get("programs") or []),
            "iri": safe_iri(study.get("action")),
        })
        return node_id

    def add_variable(self, variable: dict, dataset: dict | None = None) -> str:
        node_id = dbgap_curie(variable["id"])
        if node_id in self.nodes:
            self.stats["duplicate_variable_objects"] += 1
        if node_id != ID_PREFIX + variable["id"]:
            self.stats["variable_ids_percent_encoded"] += 1
        programs = list(variable.get("programs") or [])
        self.add_node({
            "id": node_id,
            "dug_id": variable["id"],
            "category": [biolink.STUDY_VARIABLE],
            "name": variable.get("name"),
            "description": clean_text(variable.get("description")),
            "data_type": variable.get("data_type"),
            "is_cde": variable.get("is_cde"),
            "programs": programs,
            "iri": safe_iri(variable.get("action")),
            "dataset_names": [dataset["name"]] if dataset else [],
        })
        for parent in variable.get("parents") or []:
            self.add_edge(biolink.make_edge(
                dbgap_curie(parent), biolink.HAS_PART, node_id, biolink.HAS_PART_PROVENANCE))
            if dataset:
                self.add_edge(biolink.make_edge(
                    dbgap_curie(parent), biolink.HAS_PART, dataset["id"], biolink.HAS_PART_PROVENANCE))
        if dataset:
            self.add_node({**dataset, "category": [biolink.DATASET], "programs": programs})
            self.add_edge(biolink.make_edge(dataset["id"], biolink.HAS_PART, node_id, biolink.HAS_PART_PROVENANCE))
        return node_id

    def add_mentions(self, element_id: str, element: dict, expanded: dict[str, dict]) -> None:
        text, prefix_len, prefix_field = spans.annotator_text(element)
        text_lower, text_tokens = text.lower(), spans.tokens(text)
        links = []
        for curie, embedded in (element.get("concepts") or {}).items():
            concept = expanded.get(curie)
            if concept is None:
                self.stats["concepts_missing_from_expanded"] += 1
                concept = embedded
            key = (curie, id(concept))
            if key not in self._concept_terms:
                self._concept_terms[key] = self.add_concept(curie, concept)
            terms_lower, term_tokens = self._concept_terms[key]
            located = spans.locate_spans(text, spans.pooled_spans(embedded) | spans.pooled_spans(concept),
                                         prefix_len, prefix_field)
            self.stats["mentions_span_found" if located["matched_spans"] else "mentions_span_not_found"] += 1
            if located["within_word_spans"]:
                self.stats["mentions_with_within_word_span"] += 1
            links.append((curie, located, spans.lexical_support(text_lower, text_tokens, terms_lower, term_tokens)))
        ranks = spans.candidate_ranks([tuple(located["matched_spans"]) for _, located, _ in links])
        for (curie, located, lexical), rank in zip(links, ranks, strict=True):
            self.add_edge(biolink.make_edge(
                element_id, biolink.MENTIONS, curie, biolink.MENTIONS_PROVENANCE,
                **located, **rank, lexical_support=lexical, span_provenance=spans.SPAN_PROVENANCE))

    def add_concept(self, curie: str, concept: dict) -> tuple[list[str], set[str]]:
        """Add a concept node; returns its lower-cased name and synonyms and their words, for lexical support."""
        identifiers = concept.get("identifiers") or {}
        primary = identifiers.get(curie) or next(iter(identifiers.values()), None) or {}
        # Only identifier synonyms: Dug appends matched spans to concept.search_terms.
        synonyms = set()
        equivalents = set()
        for identifier in identifiers.values():
            synonyms.update(identifier.get("synonyms") or [])
            equivalents.update(identifier.get("equivalent_identifiers") or [])
        category = first_category(
            primary.get("types"),
            concept.get("concept_type"),
            *(i.get("types") for i in identifiers.values()),
        )
        name = concept.get("name") or primary.get("label")
        synonyms = sorted(s for s in synonyms if s)
        self.add_node({
            "id": curie,
            "category": [category],
            "_categories": [category],
            "name": name,
            "description": clean_text(concept.get("description") or primary.get("description")),
            "synonyms": synonyms,
            "equivalent_identifiers": sorted(equivalents),
            "iri": safe_iri(primary.get("purl") or concept.get("action")),
        })
        terms = [term.lower() for term in (name, *synonyms) if term]
        return terms, set().union(*map(spans.tokens, terms))

    def add_kg_answers(self, concept: dict) -> None:
        for answer in (concept.get("kg_answers") or {}).values():
            kg = (answer.get("kg") or {}).get("knowledge_graph") or {}
            for node_id, node in (kg.get("nodes") or {}).items():
                self.add_node({
                    "id": node_id,
                    "category": [biolink.NAMED_THING],
                    "name": node.get("name"),
                    "synonyms": sorted(node.get("synonyms") or []),
                })
            for edge in (kg.get("edges") or {}).values():
                predicate = edge.get("predicate")
                if not biolink.is_predicate(predicate or ""):
                    self.stats["kg_answer_edges_invalid_predicate"] += 1
                provenance = {
                    "primary_knowledge_source": edge.get("primary_knowledge_source") or "infores:unknown",
                    "aggregator_knowledge_source": edge.get("aggregator_knowledge_source"),
                    "knowledge_level": edge.get("knowledge_level") or "not_provided",
                    "agent_type": edge.get("agent_type") or "not_provided",
                }
                fields = {}
                for name in biolink.KG_ANSWER_EDGE_FIELDS:
                    value = edge.get(name)
                    if value in (None, "", []):
                        continue
                    if name in biolink.NUMERIC_FIELDS and isinstance(value, str):
                        value = number(value, biolink.NUMERIC_FIELDS[name])
                        if isinstance(value, str):
                            self.stats["kg_answer_numbers_unparsed"] += 1
                    fields[name] = value
                if fields.get("negated"):
                    self.stats["kg_answer_negated_records"] += 1
                self.add_edge(biolink.make_edge(
                    edge["subject"], predicate, edge["object"],
                    {k: v for k, v in provenance.items() if v},
                    qualifiers={k: fields[k] for k in biolink.QUALIFIER_FIELDS if k in fields},
                    category=[biolink.association_category(tuple(edge.get("category") or []))],
                    publications=edge.get("publications"),
                    original_edge_id=edge.get("id"),
                    **fields,
                ))

    # -- folder processing ------------------------------------------------

    def add_folder(self, folder: Path) -> None:
        elements = load_pickled(folder / ELEMENTS_FILE) or []
        concepts_path = folder / CONCEPTS_FILE
        expanded = (load_pickled(concepts_path) if concepts_path.is_file() else None) or {}
        if not elements:
            self.stats["folders_empty"] += 1
            return
        self._concept_terms.clear()  # keyed by object id, which is only valid while this folder is loaded
        dataset = dataset_of(folder.name)
        for element in elements:
            element_type = element.get("type")
            if element_type == "study":
                element_id = self.add_study(element)
            elif element_type == "variable":
                element_id = self.add_variable(element, dataset)
            else:
                self.stats[f"elements_skipped_{element_type}"] += 1
                continue
            self.add_mentions(element_id, element, expanded)
        for concept in expanded.values():
            self.add_kg_answers(concept)
        self.stats["folders_processed"] += 1

    def add_folder_or_record_failure(self, folder: Path) -> None:
        """Add a folder; a file that can't be read or decoded (e.g. truncated) is logged, not fatal."""
        try:
            self.add_folder(folder)
        except Exception:
            logger.exception("Failed to process %s", folder)
            self.failed_folders.append(str(folder))

    def build(self, crawl_dirs: Iterable[Path]) -> None:
        for folder in crawl_folders(crawl_dirs):
            self.add_folder_or_record_failure(folder)
        self.add_placeholder_studies()

    def add_placeholder_studies(self) -> None:
        """Variables can name a parent study whose DugStudy object was never crawled."""
        for edge in self.edges.values():
            if edge["predicate"] == biolink.HAS_PART and edge["subject"] not in self.nodes:
                self.nodes[edge["subject"]] = {"id": edge["subject"], "category": [biolink.STUDY]}
                self.stats["placeholder_studies"] += 1

    # -- output -------------------------------------------------------------

    def summary(self) -> dict:
        conflicts = sum(len(specific_categories(n)) > 1 for n in self.nodes.values())
        return {
            "nodes": len(self.nodes),
            "edges": len(self.edges),
            "nodes_by_category": dict(Counter(n["category"][0] for n in self.nodes.values()).most_common()),
            "edges_by_predicate": dict(Counter(e["predicate"] for e in self.edges.values()).most_common()),
            "counters": {**self.stats, "concept_category_conflicts": conflicts},
            "failed_folders": self.failed_folders,
        }

    def write(self, out_dir: Path, node_types: dict | None = None) -> dict:
        out_dir.mkdir(parents=True, exist_ok=True)
        with open(out_dir / "nodes.jsonl", "wb") as stream:
            stream.writelines(node_line(self.nodes[node_id]) for node_id in sorted(self.nodes))
        with open(out_dir / "edges.jsonl", "wb") as stream:
            edges = sorted(self.edges.values(), key=edge_sort_key)
            stream.writelines(edge_line(edge) for edge in edges)
        summary = self.summary()
        enriched = enrich.run(out_dir, node_types)
        summary["nodes_by_category"] = enriched.pop("nodes_by_category")
        summary["enrich"] = enriched
        (out_dir / "stats.json").write_bytes(orjson.dumps(summary, option=orjson.OPT_INDENT_2))
        return summary
