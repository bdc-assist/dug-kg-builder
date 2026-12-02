"""Post-merge enrichment of a written KG, shared by the sequential and parallel builds.

These need graph-wide counts, so they can't be computed while folders are processed:
- categories for untyped (``biolink:NamedThing``) nodes, from a NodeNorm cache (``nodenorm.py``);
- ``confidence_tier`` on every mentions edge;
- ``program_frequency`` on variable mentions: the highest share, over the variable's programs, of
  that program's variables that mention the same concept (a hub / IDF signal).

``nodes.jsonl`` and ``edges.jsonl`` are rewritten in place, keeping their order.
"""

import os
from collections import Counter
from pathlib import Path

import orjson

from . import biolink, build


def confidence_tier(edge: dict, object_is_taxon: bool) -> int:
    """Evidence tier of a mentions edge. A heuristic: there are no gold labels, so no measured precision.

    3: no whole-word span (none found, or only inside longer words), spans only in study boilerplate,
       or an OrganismTaxon sharing no word with the text (e.g. "time" -> Timema);
    1: otherwise, the annotator's first candidate for its span, or the name/a synonym appears verbatim;
    2: the other candidates.
    """
    whole_word = set(edge.get("matched_spans") or []) - set(edge.get("within_word_spans") or [])
    if (not whole_word or edge.get("span_fields") == ["boilerplate"]
            or (object_is_taxon and edge.get("lexical_support") == "none")):
        return 3
    if edge.get("candidate_rank") == 1 or edge.get("lexical_support") == "exact":
        return 1
    return 2


def category_from_types(types: list[str]) -> str | None:
    """First NodeNorm type (most specific first) that is a Biolink 4.2.2 category."""
    return next((category for name in types if (category := biolink.category_for(name))), None)


def _replace(path: Path, lines) -> None:
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "wb") as stream:
        stream.writelines(lines)
    os.replace(tmp, path)


def run(out_dir: Path, node_types: dict[str, list[str]] | None = None) -> dict:
    nodes_path, edges_path = out_dir / "nodes.jsonl", out_dir / "edges.jsonl"
    by_category: Counter = Counter()
    typed: Counter = Counter()
    variable_programs: dict[str, tuple[str, ...]] = {}
    program_size: Counter = Counter()
    taxa: set[str] = set()

    def nodes():
        with open(nodes_path, "rb") as stream:
            for line in stream:
                node = orjson.loads(line)
                if node_types is not None and node["category"] == [biolink.NAMED_THING]:
                    category = category_from_types(node_types.get(node["id"], []))
                    typed["applied" if category else
                          "no_biolink_category" if node["id"] in node_types else "not_in_cache"] += 1
                    if category:
                        node["category"] = [category]
                        line = build.node_line(node)
                category = node["category"][0]
                by_category[category] += 1
                if category == biolink.STUDY_VARIABLE and node.get("programs"):
                    variable_programs[node["id"]] = tuple(node["programs"])
                    program_size.update(node["programs"])
                elif category == biolink.ORGANISM_TAXON:
                    taxa.add(node["id"])
                yield line

    _replace(nodes_path, nodes())

    mentions: Counter = Counter()  # (concept, program) -> variables of that program mentioning it
    with open(edges_path, "rb") as stream:
        for line in stream:
            edge = orjson.loads(line)
            if edge["predicate"] == biolink.MENTIONS and edge["subject"] in variable_programs:
                for program in variable_programs[edge["subject"]]:
                    mentions[edge["object"], program] += 1

    tiers: Counter = Counter()
    lexical: Counter = Counter()
    rank_one = 0

    def edges():
        nonlocal rank_one
        with open(edges_path, "rb") as stream:
            for line in stream:
                edge = orjson.loads(line)
                if edge["predicate"] != biolink.MENTIONS:
                    yield line
                    continue
                edge["confidence_tier"] = confidence_tier(edge, edge["object"] in taxa)
                if programs := variable_programs.get(edge["subject"]):
                    edge["program_frequency"] = round(
                        max(mentions[edge["object"], p] / program_size[p] for p in programs), 6)
                tiers[edge["confidence_tier"]] += 1
                lexical[edge.get("lexical_support")] += 1
                rank_one += edge.get("candidate_rank") == 1
                yield build.edge_line(edge)

    _replace(edges_path, edges())

    summary = {
        "nodes_by_category": dict(by_category.most_common()),
        "mentions_by_tier": {str(tier): tiers[tier] for tier in sorted(tiers)},
        "mentions_by_lexical_support": dict(lexical.most_common()),
        "mentions_candidate_rank_1": rank_one,
    }
    if node_types is not None:
        summary["named_thing_typing"] = dict(typed)
    return summary
