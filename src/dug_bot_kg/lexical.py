"""Lexical mentions: link elements to concepts whose name or synonym appears in their text.

Dug's annotator misses terms it doesn't recognise in that form. It matched no abbreviation at all in
bdc-all-v2: 485 variables say "copd" and 9 link to COPD (MONDO:0005002); none of the 3,863 RECOVER
variables that say "covid" link to COVID-19. This pass adds a ``mentions`` edge wherever one of the
terms below occurs in an element's annotator text as a whole-word phrase (case-insensitive, the same
test as ``lexical_support: exact``) and Dug has no edge for that element and concept:

- names and synonyms of two or more content words, of the disease and phenotype concepts Dug linked
  at least once, except hub concepts;
- reviewed aliases (``resources/lexical_aliases.yaml``): COVID terms and acronyms.

Single words are left out: unfiltered they made most of 4.6M candidate links ("index", "date",
"symptoms", "you"), and Dug already links the common disease words. See decision record 0002.

The edges carry ``link_source: lexical`` and the same span fields as Dug's, so ``enrich`` gives them
tiers and program frequencies like any other mention. ``nodes.jsonl`` and ``edges.jsonl`` are both
sorted by id, so the pass streams them together and writes each element's edges back in order.
"""

import os
import re
from collections import Counter
from collections.abc import Iterable, Iterator
from importlib.resources import files
from pathlib import Path

import orjson
import yaml

from . import biolink, build, spans

LINK_SOURCE = "lexical"
SPAN_PROVENANCE = "lexical_match"
ELEMENT_CATEGORIES = (biolink.STUDY, biolink.STUDY_VARIABLE)
LEXICAL_CATEGORIES = frozenset({"biolink:Disease", "biolink:PhenotypicFeature", "biolink:DiseaseOrPhenotypicFeature"})
# Hub concepts ("Symptom", "Infected") already link to most variables that mention them.
MAX_DUG_VARIABLES = 5000
MAX_TERM_WORDS = 8
WORD_RE = re.compile(r"[^\W_]+")
ALIASES = files("dug_bot_kg") / "resources" / "lexical_aliases.yaml"


def term_key(term: str) -> str:
    """Words of a lower-cased term joined by single spaces: the lookup key for its phrase."""
    return " ".join(WORD_RE.findall(term))


def is_phrase(term: str) -> bool:
    """Two or more content words (3+ characters, not a stopword): "heart attack", not "follow up"."""
    return sum(len(w) >= 3 and w not in spans.STOPWORDS for w in WORD_RE.findall(term.lower())) >= 2


def load_aliases() -> list[dict]:
    """Reviewed extra terms: ``[{"term": ..., "concept": ...}]``."""
    return yaml.safe_load(ALIASES.read_text())["aliases"]


class Matcher:
    """Finds concept terms in text as whole-word, case-insensitive phrases."""

    def __init__(self, terms: Iterable[tuple[str, str]]) -> None:
        """``terms``: (concept id, term) pairs."""
        self.index: dict[str, set[tuple[str, str]]] = {}  # phrase key -> (concept id, lower-cased term)
        for concept_id, term in terms:
            lower = term.lower()
            key = term_key(lower)
            if key and key.count(" ") < MAX_TERM_WORDS:
                self.index.setdefault(key, set()).add((concept_id, lower))
        self.first_words = {key.split(" ", 1)[0] for key in self.index}
        self.max_words = max((key.count(" ") + 1 for key in self.index), default=0)

    def find(self, text: str, start: int = 0) -> dict[str, dict[str, set]]:
        """Concepts whose terms occur in ``text`` at or after ``start``:
        concept id -> {"spans": the matched text as written, "starts": where each match starts}."""
        lower = text.lower()
        if len(lower) != len(text):  # lower() changed the length (e.g. "İ"), so positions would be wrong
            return {}
        words = [(m.group(), m.start(), m.end()) for m in WORD_RE.finditer(lower, start)]
        found: dict[str, dict[str, set]] = {}
        for i, (word, word_start, _) in enumerate(words):
            if word not in self.first_words:
                continue
            for n in range(1, min(self.max_words, len(words) - i) + 1):
                entries = self.index.get(" ".join(w for w, _, _ in words[i:i + n]))
                if not entries:
                    continue
                end = words[i + n - 1][2]
                # The key ignores punctuation; the term must match it too ("covid-19" isn't "covid 19").
                for concept_id, term in entries:
                    if lower[word_start:end] == term:
                        hit = found.setdefault(concept_id, {"spans": set(), "starts": set()})
                        hit["spans"].add(text[word_start:end])
                        hit["starts"].add(word_start)
        return found


def element_links(matcher: Matcher, element: dict, linked: set[str]) -> list[dict]:
    """New lexical mentions edges for one element node, skipping concepts in ``linked``."""
    text, prefix_len, prefix_field = spans.annotator_text(
        {"type": "variable" if element["category"][0] == biolink.STUDY_VARIABLE else "study",
         "name": element.get("name") or "", "description": element.get("description") or ""})
    # Spans only in study boilerplate would be tier 3, so don't look there.
    start = prefix_len if prefix_field == "boilerplate" else 0
    edges = []
    for concept_id, hit in sorted(matcher.find(text, start).items()):
        if concept_id in linked:
            continue
        edges.append(biolink.make_edge(
            element["id"], biolink.MENTIONS, concept_id, biolink.MENTIONS_PROVENANCE,
            matched_spans=sorted(hit["spans"]),
            span_fields=sorted({prefix_field if s < prefix_len else "description" for s in hit["starts"]}),
            lexical_support="exact", span_provenance=SPAN_PROVENANCE, link_source=LINK_SOURCE))
    return edges


def _read(path: Path) -> Iterator[dict]:
    with open(path, "rb") as stream:
        for line in stream:
            yield orjson.loads(line)


def select_terms(nodes_path: Path, edges_path: Path, aliases: list[dict]) -> tuple[list[tuple[str, str]], dict]:
    """The (concept, term) pairs to look for, and counts of what was kept."""
    concept_ids, candidates, studies = set(), {}, set()
    for node in _read(nodes_path):
        category = node["category"][0]
        if category == biolink.STUDY:
            studies.add(node["id"])
        elif category not in (biolink.STUDY_VARIABLE, biolink.DATASET):
            concept_ids.add(node["id"])
            if category in LEXICAL_CATEGORIES:
                candidates[node["id"]] = node
    dug_variables: Counter = Counter()
    mentioned = set()
    for edge in _read(edges_path):
        if edge["predicate"] == biolink.MENTIONS and edge.get("link_source") != LINK_SOURCE:
            mentioned.add(edge["object"])
            dug_variables[edge["object"]] += edge["subject"] not in studies
    stats: Counter = Counter()
    terms = []
    for concept_id, node in candidates.items():
        if concept_id not in mentioned:
            continue
        if dug_variables[concept_id] > MAX_DUG_VARIABLES:
            stats["concepts_skipped_hub"] += 1
            continue
        for term in {node.get("name"), *node.get("synonyms", [])} - {None, ""}:
            phrase = is_phrase(term)
            stats["terms_phrase" if phrase else "terms_skipped"] += 1
            if phrase:
                terms.append((concept_id, term))
    for alias in aliases:
        present = alias["concept"] in concept_ids
        stats["terms_alias" if present else "aliases_missing_concept"] += 1
        if present:
            terms.append((alias["concept"], alias["term"]))
    stats["concepts"] = len({concept_id for concept_id, _ in terms})
    return terms, dict(sorted(stats.items()))


def add_links(nodes_path: Path, edges_path: Path, matcher: Matcher) -> Counter:
    """Rewrite ``edges_path`` with lexical mentions added; returns the new edges per concept."""
    added: Counter = Counter()
    elements = (n for n in _read(nodes_path) if n["category"][0] in ELEMENT_CATEGORIES)
    element = next(elements, None)

    def with_links(group: list[dict]) -> list[bytes]:
        """``element``'s edges plus its new lexical ones, in ``edges.jsonl`` order."""
        new = element_links(matcher, element, {e["object"] for e in group if e["predicate"] == biolink.MENTIONS})
        added.update(e["object"] for e in new)
        return [build.edge_line(e) for e in sorted(group + new, key=build.edge_sort_key)]

    tmp = edges_path.with_name(edges_path.name + ".tmp")
    with open(tmp, "wb") as out:
        def write_group(subject: str, group: list[dict]) -> None:
            nonlocal element
            # Elements without edges of their own sort before this subject.
            while element is not None and element["id"] < subject:
                out.writelines(with_links([]))
                element = next(elements, None)
            if element is not None and element["id"] == subject:
                out.writelines(with_links(group))
                element = next(elements, None)
            else:
                out.writelines(map(build.edge_line, group))

        group: list[dict] = []
        for edge in _read(edges_path):
            if group and edge["subject"] != group[0]["subject"]:
                write_group(group[0]["subject"], group)
                group = []
            group.append(edge)
        if group:
            write_group(group[0]["subject"], group)
        while element is not None:
            out.writelines(with_links([]))
            element = next(elements, None)
    os.replace(tmp, edges_path)
    return added


def run(nodes_path: Path, edges_path: Path) -> dict:
    """Add lexical mentions to a written KG; returns the summary for ``stats.json``."""
    terms, summary = select_terms(nodes_path, edges_path, load_aliases())
    added = add_links(nodes_path, edges_path, Matcher(terms))
    summary["edges_added"] = sum(added.values())
    summary["top_concepts"] = dict(added.most_common(20))
    return summary
