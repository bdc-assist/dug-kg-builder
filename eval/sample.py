"""Build the blind judging items for the tests that need a human-style call.

- B1 mention precision: a seeded sample of mentions, the same number per confidence tier, spread over
  programs in proportion to their mentions.
- B2 ranking: for a seeded set of concepts, the top 10 variables as dug-mcp lists them today on the v1 dump
  (no ORDER BY) and as v2's evidence fields order them; the union is judged.

Judges see the element text, the matched spans and the concept, never the tier, rank or lexical support;
those go in a separate key file. Items are shuffled and split into judge batches that share an overlap set.

usage: uv run python eval/sample.py
"""

import argparse
import collections
import json
import random
from pathlib import Path

from dug_bot_kg import biolink, redis_graph, spans
from dug_bot_kg import evaluation as ev

HERE = Path(__file__).resolve().parent
DATA = Path("/var/local/kebedey/data/kg")
q = redis_graph.quote
SV, NT, M = q(biolink.STUDY_VARIABLE), q(biolink.NAMED_THING), q(biolink.MENTIONS)
TOP10 = {
    "v1": f"MATCH (c:{NT} {{id: $id}})<-[:{M}]-(v:{SV}) RETURN v.id LIMIT 10",  # dug-mcp today
    "v2": (f"MATCH (c:{NT} {{id: $id}})<-[m:{M}]-(v:{SV}) RETURN v.id ORDER BY m.confidence_tier, "
           "CASE m.lexical_support WHEN 'exact' THEN 0 WHEN 'token' THEN 1 ELSE 2 END, "
           "coalesce(m.candidate_rank, 99), m.program_frequency, v.id LIMIT 10"),
}
CATEGORY_GROUPS = {  # B2 concept quota per group
    "disease": ({"biolink:Disease"}, 8),
    "phenotype": ({"biolink:PhenotypicFeature", "biolink:ClinicalFinding"}, 8),
    "chemical": ({"biolink:ChemicalEntity", "biolink:SmallMolecule", "biolink:Drug", "biolink:MolecularMixture",
                  "biolink:ChemicalMixture", "biolink:ComplexMolecularMixture", "biolink:Protein"}, 4),
    "anatomy": ({"biolink:AnatomicalEntity", "biolink:GrossAnatomicalStructure", "biolink:Cell",
                 "biolink:CellularComponent"}, 3),
}
OTHER_QUOTA, HUBS = 4, 3
MIN_MENTIONS = 50
TEXT_LIMIT, CONTEXT = 1500, 160
FIELDS = ("confidence_tier", "lexical_support", "candidate_rank", "candidate_count", "program_frequency",
          "span_fields", "within_word_spans")


def load_nodes(kg: Path) -> tuple[dict, dict]:
    elements, concepts = {}, {}
    for node in redis_graph.read_jsonl(kg / "nodes.jsonl"):
        category = node["category"][0]
        if category in (biolink.STUDY_VARIABLE, biolink.STUDY):
            elements[node["id"]] = {"type": "variable" if category == biolink.STUDY_VARIABLE else "study",
                                    "name": node.get("name") or "", "description": node.get("description") or "",
                                    "program": min(node.get("programs") or ["?"])}
        elif category != biolink.DATASET:
            concepts[node["id"]] = {"id": node["id"], "name": node.get("name") or "", "category": category,
                                    "synonyms": (node.get("synonyms") or [])[:6],
                                    "description": (node.get("description") or "")[:300]}
    return elements, concepts


def mentions(kg: Path):
    for edge in redis_graph.read_jsonl(kg / "edges.jsonl"):
        if edge["predicate"] == biolink.MENTIONS:
            yield edge


def contexts(text: str, matched: list[str]) -> list[str]:
    out = []
    for span in matched:
        start = text.find(span)
        if start != -1:
            left, right = max(0, start - CONTEXT), min(len(text), start + len(span) + CONTEXT)
            out.append(("…" if left else "") + text[left:right] + ("…" if right < len(text) else ""))
    return out


def blind_item(edge: dict, element: dict, concept: dict) -> dict:
    """What a judge sees: no tier, rank, lexical support or frequency."""
    if element["type"] == "variable":
        text, _ = spans.ml_ready_desc(element)
    else:
        text = element["description"]
    matched = edge.get("matched_spans") or []
    item = {"element_type": element["type"], "element_name": element["name"],
            "text": text[:TEXT_LIMIT] + ("…" if len(text) > TEXT_LIMIT else ""),
            "matched_spans": matched, "concept": concept}
    if len(text) > TEXT_LIMIT:
        item["span_contexts"] = contexts(text, matched)
    return item


def pick_concepts(counts: collections.Counter, concepts: dict, rng: random.Random) -> list[str]:
    hubs = [cid for cid, _ in counts.most_common(HUBS)]
    eligible = sorted(cid for cid, n in counts.items() if n >= MIN_MENTIONS and cid not in hubs)
    picked, grouped = list(hubs), set()
    for categories, quota in CATEGORY_GROUPS.values():
        members = [cid for cid in eligible if concepts[cid]["category"] in categories]
        grouped.update(members)
        picked += rng.sample(members, min(quota, len(members)))
    others = [cid for cid in eligible if cid not in grouped]
    picked += rng.sample(others, min(OTHER_QUOTA, len(others)))
    return picked


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--kg", type=Path, default=DATA / "bdc-all-v2")
    parser.add_argument("--v1-url", default="redis://127.0.0.1:6391")
    parser.add_argument("--v2-url", default="redis://127.0.0.1:6392")
    parser.add_argument("--v1-graph", default="bdc-all")
    parser.add_argument("--v2-graph", default="bdc-all-v2")
    parser.add_argument("--per-tier", type=int, default=150)
    parser.add_argument("--judges", type=int, default=4)
    parser.add_argument("--overlap", type=int, default=50)
    parser.add_argument("--seed", type=int, default=20261202)
    parser.add_argument("--out", type=Path, default=HERE / "judging")
    args = parser.parse_args()
    rng = random.Random(args.seed)
    elements, concepts = load_nodes(args.kg)

    # Pass 1: stratum sizes for B1, variable-mention counts for picking B2 concepts.
    strata = collections.Counter()
    variable_mentions = collections.Counter()
    for edge in mentions(args.kg):
        element = elements.get(edge["subject"])
        if element is None or edge["object"] not in concepts:
            continue
        strata[(edge["confidence_tier"], element["program"])] += 1
        if element["type"] == "variable":
            variable_mentions[edge["object"]] += 1
    sizes = {}
    for tier in (1, 2, 3):
        weights = {program: n for (t, program), n in strata.items() if t == tier}
        sizes |= {(tier, program): k for program, k in ev.allocate(args.per_tier, weights).items()}

    # B2: the two top-10 lists per concept, from the dumps.
    chosen = pick_concepts(variable_mentions, concepts, rng)
    graphs = {"v1": redis_graph.connect(args.v1_url).select_graph(args.v1_graph),
              "v2": redis_graph.connect(args.v2_url).select_graph(args.v2_graph)}
    lists = {cid: {name: [row[0] for row in graph.ro_query(TOP10[name], {"id": cid}).result_set]
                   for name, graph in graphs.items()} for cid in chosen}
    wanted = {(vid, cid) for cid, by_dump in lists.items() for ids in by_dump.values() for vid in ids}

    # Pass 2: reservoir samples for B1 and the B2 edges.
    reservoirs = ev.Reservoirs(sizes, args.seed)
    b2_edges = {}
    for edge in mentions(args.kg):
        element = elements.get(edge["subject"])
        if element is None or edge["object"] not in concepts:
            continue
        reservoirs.offer((edge["confidence_tier"], element["program"]), edge)
        if (edge["subject"], edge["object"]) in wanted:
            b2_edges[(edge["subject"], edge["object"])] = edge

    items, keys = {}, {}

    def add(edge: dict) -> str:
        iid = ev.item_id(args.seed, edge["id"])
        if iid not in items:
            items[iid] = {"item": iid} | blind_item(edge, elements[edge["subject"]], concepts[edge["object"]])
            keys[iid] = {"item": iid, "edge_id": edge["id"], "subject": edge["subject"], "object": edge["object"],
                         "program": elements[edge["subject"]]["program"], "b1": False, "b2": []} | {
                field: edge.get(field) for field in FIELDS}
        return iid

    for (tier, program), sample in sorted(reservoirs.samples.items(), key=lambda kv: str(kv[0])):
        for edge in sample:
            keys[add(edge)]["b1"] = True
    b2_lists = {}
    for cid, by_dump in lists.items():
        b2_lists[cid] = {"name": concepts[cid]["name"], "category": concepts[cid]["category"],
                         "variable_mentions": variable_mentions[cid]}
        for name, ids in by_dump.items():
            b2_lists[cid][name] = []
            for position, vid in enumerate(ids, 1):
                iid = add(b2_edges[(vid, cid)])
                keys[iid]["b2"].append({"concept": cid, "list": name, "position": position})
                b2_lists[cid][name].append(iid)

    # Shuffle, then batches that share an overlap set (for agreement between judges).
    order = sorted(items)
    rng.shuffle(order)
    overlap, rest = order[:args.overlap], order[args.overlap:]
    batches = [overlap + rest[i::args.judges] for i in range(args.judges)]
    args.out.mkdir(parents=True, exist_ok=True)

    def write(name: str, rows) -> None:
        (args.out / name).write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows))

    write("items.jsonl", (items[i] for i in order))
    write("key.jsonl", (keys[i] for i in order))
    for n, batch in enumerate(batches, 1):
        batch = list(batch)
        rng.shuffle(batch)
        write(f"batch-{n}.jsonl", (items[i] for i in batch))
    (args.out / "b2_lists.json").write_text(json.dumps(b2_lists, indent=1))
    (args.out / "sample.json").write_text(json.dumps({
        "seed": args.seed, "items": len(items), "b1_items": sum(k["b1"] for k in keys.values()),
        "b2_concepts": len(lists), "b2_items": sum(bool(k["b2"]) for k in keys.values()),
        "overlap": overlap, "batch_sizes": [len(b) for b in batches],
        "b1_strata": {f"{t}|{p}": k for (t, p), k in sorted(sizes.items(), key=str) if k},
        "tier_mentions": {str(t): sum(n for (tt, _), n in strata.items() if tt == t) for t in (1, 2, 3)},
    }, indent=1))
    print(json.dumps({"items": len(items), "batches": [len(b) for b in batches]}))


if __name__ == "__main__":
    main()
