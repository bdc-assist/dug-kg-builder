"""Propose acronym aliases for review (resources/lexical_aliases.yaml).

Dug's annotator matched no acronym in bdc-all-v2, so acronyms reach the lexical pass only as reviewed
aliases. A candidate is an all-capitals synonym (3-6 characters) of a disease or phenotype concept
whose letters are the initials of one of the concept's own multi-word names ("COPD" for "chronic
obstructive pulmonary disease"). The test drops upper-cased words ("TIME", "PAIN") and stray synonyms,
but not acronyms that are also words or mean something else in BDC text (WAS, ALL, PID, CRF): review
each line before adding it.

usage: uv run python eval/acronym_candidates.py <kg dir>   # unreviewed candidates, most matches first
"""

import argparse
import re
from collections import Counter
from pathlib import Path

import yaml

from dug_bot_kg import lexical
from dug_bot_kg.redis_graph import read_jsonl

SMALL_WORDS = {"of", "and", "the", "in", "to", "by", "on", "a", "an", "for", "with", "or"}
ACRONYM_RE = re.compile(r"[A-Z][A-Z0-9]{2,5}")


def initials(term: str) -> set[str]:
    words = lexical.WORD_RE.findall(term.lower())
    return {"".join(w[0] for w in words), "".join(w[0] for w in words if w not in SMALL_WORDS)}


def candidates(nodes: Path) -> list[tuple[str, str, str]]:
    """(acronym, concept id, concept name) for every acronym that passes the initials test."""
    found = []
    for node in read_jsonl(nodes):
        if node["category"][0] not in lexical.LEXICAL_CATEGORIES:
            continue
        terms = {node.get("name"), *node.get("synonyms", [])} - {None, ""}
        names = set().union(*(initials(t) for t in terms if len(lexical.WORD_RE.findall(t)) >= 2))
        found += [(t, node["id"], node.get("name") or "") for t in sorted(terms)
                  if ACRONYM_RE.fullmatch(t) and t.lower() in names]
    return found


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("kg", type=Path)
    args = parser.parse_args()
    aliased = {(a["term"].lower(), a["concept"]) for a in lexical.load_aliases()}
    rejected = {term.lower() for term in yaml.safe_load(lexical.ALIASES.read_text()).get("rejected", [])}
    found = [c for c in candidates(args.kg / "nodes.jsonl")
             if (c[0].lower(), c[1]) not in aliased and not {c[0].lower(), f"{c[0]} {c[1]}".lower()} & rejected]
    matcher = lexical.Matcher((concept_id, term) for term, concept_id, _ in found)
    matches: Counter = Counter()
    for node in read_jsonl(args.kg / "nodes.jsonl"):
        if node["category"][0] in lexical.ELEMENT_CATEGORIES:
            text = f"{node.get('name') or ''} {node.get('description') or ''}"
            for concept_id, hit in matcher.find(text).items():
                matches.update((span.lower(), concept_id) for span in hit["spans"])
    rows = sorted(found, key=lambda c: (-matches[c[0].lower(), c[1]], c[0]))
    for term, concept_id, name in rows:
        print(f"{matches[term.lower(), concept_id]:>7}  {term:<7} {concept_id:<16} {name}")
    print(f"{len(rows)} unreviewed candidates; the first column counts matches in element text")


if __name__ == "__main__":
    main()
