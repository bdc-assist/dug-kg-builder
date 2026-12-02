"""Automatic v1-vs-v2 comparisons that need no judging.

- A1 concept search: curated lay terms and an automatic synonym set;
- A2 variables with no concepts ("dark" variables): how they can be reached;
- A3 the dug-mcp collisions from the roadmap (section 02) and negation;
- A4 query speed against the roadmap's 500 ms target.

Graph questions run against the two served dumps (see /var/local/kebedey/data/serve_dumps.sh); whole-graph
counts are read from the KGX files the dumps were loaded from, which the loader verified record by record.

usage: uv run python eval/auto.py [--out eval/results/auto.json]
"""

import argparse
import collections
import datetime
import json
import random
import statistics
import sys
import time
from pathlib import Path

from dug_bot_kg import biolink, redis_graph, spans
from dug_bot_kg import evaluation as ev

HERE = Path(__file__).resolve().parent
DATA = Path("/var/local/kebedey/data/kg")
MENTIONS = biolink.MENTIONS
NOT_CONCEPT = set(ev.NON_CONCEPT_LABELS)
TARGET_MS = 500
# Exact-match re-ranking looks at this many hits: the index often scores the canonical concept far down
# (e.g. "asthma" -> MONDO:0004979 at rank ~120 of 124), so a top-50 window would miss it.
RERANK_WINDOW = 1000
q = redis_graph.quote

CONCEPT_SEARCH = (
    f"CALL db.idx.fulltext.queryNodes('{biolink.NAMED_THING}', $q) YIELD node, score "
    + "WHERE " + " AND ".join(f"NOT node:{q(label)}" for label in ev.NON_CONCEPT_LABELS)
    + " RETURN node.id, node.name, node.synonyms, score ORDER BY score DESC, node.id LIMIT {k}")
VARIABLE_SEARCH = {  # v1 had variables only in the shared NamedThing index; v2 has their own index
    "v1": (f"CALL db.idx.fulltext.queryNodes('{biolink.NAMED_THING}', $q) YIELD node, score "
           f"WHERE node:{q(biolink.STUDY_VARIABLE)} RETURN node.id ORDER BY score DESC, node.id LIMIT 10"),
    "v2": (f"CALL db.idx.fulltext.queryNodes('{biolink.STUDY_VARIABLE}', $q) YIELD node, score "
           "RETURN node.id ORDER BY score DESC, node.id LIMIT 10"),
}
SV, ST, DS, HP = (q(x) for x in (biolink.STUDY_VARIABLE, biolink.STUDY, biolink.DATASET, biolink.HAS_PART))
NT, M = q(biolink.NAMED_THING), q(MENTIONS)
DARK = {
    "dark_variables": f"MATCH (v:{SV}) WHERE NOT (v)-[:{M}]->() RETURN count(v)",
    "with_description": (f"MATCH (v:{SV}) WHERE NOT (v)-[:{M}]->() AND v.description IS NOT NULL "
                         "AND v.description <> '' RETURN count(v)"),
    "in_a_dataset": f"MATCH (:{DS})-[:{HP}]->(v:{SV}) WHERE NOT (v)-[:{M}]->() RETURN count(DISTINCT v)",
    "in_a_dataset_with_annotated_variable": (
        f"MATCH (d:{DS}) WHERE (d)-[:{HP}]->(:{SV})-[:{M}]->() WITH d "
        f"MATCH (d)-[:{HP}]->(v:{SV}) WHERE NOT (v)-[:{M}]->() RETURN count(DISTINCT v)"),
}
DUG_ID_LOOKUP = f"MATCH (v:{SV} {{dug_id: $id}}) RETURN v.id"
OLD_MCP_LOOKUP = f"MATCH (v:{SV}) WHERE v.id STARTS WITH $id RETURN count(v)"  # dug-mcp collision 1
TOP_VARIABLES = {
    "v1": f"MATCH (c:{NT} {{id: $id}})<-[m:{M}]-(v:{SV}) RETURN v.id, v.name, m.matched_spans LIMIT 50",
    "v2": (f"MATCH (c:{NT} {{id: $id}})<-[m:{M}]-(v:{SV}) WHERE m.confidence_tier <= 2 "
           "RETURN v.id, v.name, m.matched_spans, m.confidence_tier "
           "ORDER BY m.confidence_tier, m.program_frequency LIMIT 50"),
}
STUDY_PARTS = {
    "v1": f"MATCH (s:{ST} {{id: $id}})-[:{HP}]->(v:{SV}) RETURN count(v)",
    "v2": (f"MATCH (s:{ST} {{id: $id}})-[:{HP}]->(d:{DS}) OPTIONAL MATCH (d)-[:{HP}]->(v:{SV}) "
           "RETURN d.id, d.name, count(v)"),
}


def cohort_query(tier_filter: bool) -> str:
    """Studies with variables mentioning both concepts, intersected in Cypher (the fix for collision 5)."""
    where = " WHERE m.confidence_tier <= 2" if tier_filter else ""
    return (f"MATCH (:{NT} {{id: $a}})<-[m:{M}]-(:{SV})<-[:{HP}]-(s:{ST}){where} "
            "WITH collect(DISTINCT s.id) AS first "
            f"MATCH (:{NT} {{id: $b}})<-[m:{M}]-(:{SV})<-[:{HP}]-(s:{ST}){where}"
            + (" AND" if where else " WHERE") + " s.id IN first RETURN DISTINCT s.id")


# dug-mcp's find_cohort_variables today: 20 arbitrary variables per concept, studies intersected in Python.
MCP_COHORT_STEP = (f"MATCH (:{NT} {{id: $id}})<-[:{M}]-(v:{SV}) WITH v LIMIT 20 "
                   f"MATCH (s:{ST})-[:{HP}]->(v) RETURN DISTINCT s.id")
COHORT_PAIRS = [  # (label, concept a, concept b)
    ("asthma + obesity", "MONDO:0004979", "MONDO:0011122"),
    ("hypertension + type 2 diabetes", "MONDO:0005044", "MONDO:0005148"),
    ("heart failure + atrial fibrillation", "MONDO:0005252", "MONDO:0004981"),
    ("COPD + emphysema", "MONDO:0005002", "MONDO:0004849"),
    ("sleep apnea + obesity", "MONDO:0005296", "MONDO:0011122"),
    ("sickle cell disease + stroke", "MONDO:0011382", "MONDO:0005098"),
    ("COVID-19 + fatigue", "MONDO:0100096", "HP:0012378"),
    ("myocardial infarction + hypercholesterolemia", "MONDO:0005068", "HP:0003124"),
    ("smoking + lung cancer", "UMLS:C0037369", "MONDO:0008903"),
    ("insomnia + depressed mood", "MONDO:0013600", "MONDO:0002050"),
]


class Dump:
    def __init__(self, name: str, url: str, graph: str, kg: Path):
        self.name, self.url, self.kg = name, url, kg
        self.graph = redis_graph.connect(url).select_graph(graph)
        self.times: dict[str, list[float]] = collections.defaultdict(list)

    def run(self, query: str, params: dict | None = None, timing: str | None = None) -> list:
        start = time.perf_counter()
        rows = self.graph.ro_query(query, params or {}).result_set
        if timing:
            self.times[timing].append((time.perf_counter() - start) * 1000)
        return rows


def log(message: str) -> None:
    print(f"{datetime.datetime.now():%H:%M:%S} {message}", file=sys.stderr, flush=True)


def latency(values: list[float]) -> dict:
    if not values:
        return {}
    ordered = sorted(values)
    p95 = ordered[min(len(ordered) - 1, round(0.95 * (len(ordered) - 1)))]
    return {"runs": len(values), "p50_ms": round(statistics.median(ordered), 1), "p95_ms": round(p95, 1),
            "max_ms": round(ordered[-1], 1), "under_target": round(sum(v < TARGET_MS for v in values) / len(values), 3)}


# -- KGX scans ------------------------------------------------------------------

def scan_nodes(kg: Path) -> dict:
    concepts, variables, studies = {}, {}, []
    for node in redis_graph.read_jsonl(kg / "nodes.jsonl"):
        category = node["category"][0]
        if category == biolink.STUDY_VARIABLE:
            variables[node["id"]] = (node.get("dug_id"), node.get("description") or "")
        elif category == biolink.STUDY:
            studies.append(node["id"])
        elif category not in NOT_CONCEPT:
            concepts[node["id"]] = (category, node.get("name") or "", node.get("synonyms") or [])
    return {"concepts": concepts, "variables": variables, "studies": studies}


def scan_edges(kg: Path, concept_category: dict[str, str], variable_ids: set[str]) -> dict:
    """Mention evidence, sibling groups (collision 4) and ROBOKOP negation, from one pass."""
    out = collections.Counter()
    groups: dict[tuple, list[int]] = {}  # (variable, spans) -> [all, tier<=2, tier1, rank1 exact]
    variable_mentions = collections.Counter()
    mentioned, negated = set(), set()
    for edge in redis_graph.read_jsonl(kg / "edges.jsonl"):
        if edge["predicate"] != MENTIONS:
            if edge.get("primary_knowledge_source") != "infores:dbgap":
                out["kg_answer_edges"] += 1
                if edge.get("negated"):
                    negated.add((edge["subject"], edge["predicate"], edge["object"]))
            continue
        out["mentions"] += 1
        subject = edge["subject"]
        mentioned.add(subject)
        out["with_spans"] += bool(edge.get("matched_spans"))
        out["with_tier"] += "confidence_tier" in edge
        out["with_lexical_support"] += "lexical_support" in edge
        if subject not in variable_ids or concept_category.get(edge["object"]) is None:
            continue
        if edge.get("matched_spans"):
            variable_mentions[edge["object"]] += 1
            key = (subject, tuple(edge["matched_spans"]))
            counts = groups.setdefault(key, [0, 0, 0, 0])
            tier = edge.get("confidence_tier")
            counts[0] += 1
            counts[1] += tier is not None and tier <= 2
            counts[2] += tier == 1
            counts[3] += edge.get("candidate_rank") == 1 and edge.get("lexical_support") == "exact"
    return {"counts": out, "groups": groups, "variable_mentions": variable_mentions,
            "mentioned": mentioned, "negated": negated}


def v1_triples(kg: Path, wanted: set) -> set:
    found = set()
    for edge in redis_graph.read_jsonl(kg / "edges.jsonl"):
        triple = (edge["subject"], edge["predicate"], edge["object"])
        if triple in wanted:
            found.add(triple)
    return found


# -- A1 search ------------------------------------------------------------------

def search(dump: Dump, text: str, k: int) -> list[tuple]:
    terms = ev.fts_terms(text)
    if not terms:
        return []
    return [(row[0], row[1], row[2]) for row in
            dump.run(CONCEPT_SEARCH.format(k=k), {"q": terms}, timing="text_to_concepts")]


def search_runs(dumps: list[Dump], queries: list[dict]) -> list[dict]:
    """Rank of the expected concept per query and dump, with and without exact-match re-ranking."""
    rows = []
    for query in queries:
        row = {"query": query["query"], "expected": query["expected"]}
        for dump in dumps:
            hits = search(dump, query["query"], RERANK_WINDOW)
            ranked = [hit[0] for hit in hits][:10]
            reranked = ev.exact_first(query["query"], hits)[:10]
            row[dump.name] = ev.rank_of(ranked, query["acceptable"])
            row[f"{dump.name}_canonical"] = ev.rank_of(ranked, [query["expected"]])
            row[f"{dump.name}_exact_first"] = ev.rank_of(reranked, query["acceptable"])
        rows.append(row | {k: query[k] for k in query if k not in row and k != "acceptable"})
    return rows


def summarize_search(rows: list[dict], names: list[str], by: str | None = None) -> dict:
    groups = collections.defaultdict(list)
    for row in rows:
        groups["all"].append(row)
        if by:
            groups[row[by]].append(row)
    return {group: {variant: ev.search_metrics([row[variant] for row in members])
                    for name in names for variant in (name, f"{name}_canonical", f"{name}_exact_first")}
            for group, members in groups.items()}


def curated_queries(path: Path, concepts: dict) -> list[dict]:
    queries = []
    for line in path.read_text().splitlines()[1:]:
        if not line.strip():
            continue
        text, expected, also, kind = (line.split("\t") + ["", "", "", ""])[:4]
        acceptable = [expected] + [x for x in also.split("|") if x]
        missing = [x for x in acceptable if x not in concepts]
        if missing:
            raise SystemExit(f"lay_terms.tsv: {missing} for {text!r} are not concepts in the v2 KG")
        queries.append({"query": text, "expected": expected, "acceptable": acceptable, "kind": kind})
    return queries


def synonym_queries(concepts: dict, n: int, rng: random.Random) -> tuple[list[dict], int]:
    """Concepts queried by a synonym that shares no word with their name (favours v2 by construction)."""
    owners = collections.defaultdict(set)
    for cid, (_, name, synonyms) in concepts.items():
        for term in [name, *synonyms]:
            owners[ev.normalized(term)].add(cid)
    eligible = []
    for cid in sorted(concepts):
        category, name, synonyms = concepts[cid]
        name_tokens = spans.tokens(name)
        options = sorted({s for s in synonyms if spans.tokens(s) and len(s) >= 4 and len(s.split()) <= 8
                          and spans.tokens(s).isdisjoint(name_tokens)})
        if options:
            eligible.append((cid, category, options))
    picked = rng.sample(eligible, min(n, len(eligible)))
    queries = []
    for cid, category, options in picked:
        synonym = rng.choice(options)
        queries.append({"query": synonym, "expected": cid, "acceptable": [cid], "kind": category,
                        "ambiguous": len(owners[ev.normalized(synonym)]) > 1})
    return queries, len(eligible)


def variable_text_queries(variables: dict, dark: list[str], n: int, rng: random.Random) -> list[dict]:
    """Dark variables queried by three words of their own description; any variable with the same
    description counts as a hit, since identical texts can't be told apart."""
    by_text = collections.defaultdict(list)
    for vid, (_, description) in variables.items():
        by_text[ev.normalized(description)].append(vid)
    candidates = [v for v in dark if len(spans.tokens(variables[v][1])) >= 3]
    queries = []
    for vid in rng.sample(candidates, min(n, len(candidates))):
        description = variables[vid][1]
        words = []
        for word in ev.normalized(description).split():
            if word in spans.tokens(word) and word not in words:
                words.append(word)
        queries.append({"query": " ".join(words[:3]), "expected": vid,
                        "acceptable": by_text[ev.normalized(description)]})
    return queries


# -- main -----------------------------------------------------------------------

def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--v1-url", default="redis://127.0.0.1:6391")
    parser.add_argument("--v2-url", default="redis://127.0.0.1:6392")
    parser.add_argument("--v1-graph", default="bdc-all")
    parser.add_argument("--v2-graph", default="bdc-all-v2")
    parser.add_argument("--v1-kg", type=Path, default=DATA / "bdc-all")
    parser.add_argument("--v2-kg", type=Path, default=DATA / "bdc-all-v2")
    parser.add_argument("--lay-terms", type=Path, default=HERE / "queries" / "lay_terms.tsv")
    parser.add_argument("--seed", type=int, default=20261202)
    parser.add_argument("--out", type=Path, default=HERE / "results" / "auto.json")
    args = parser.parse_args()
    started = time.time()
    rng = random.Random(args.seed)
    v1 = Dump("v1", args.v1_url, args.v1_graph, args.v1_kg)
    v2 = Dump("v2", args.v2_url, args.v2_graph, args.v2_kg)
    dumps, names = [v1, v2], ["v1", "v2"]
    report: dict = {"meta": {"seed": args.seed, "started": datetime.datetime.now().isoformat(timespec="seconds"),
                             "v1": {"url": redis_graph.redacted(args.v1_url), "graph": args.v1_graph, "kg": str(args.v1_kg)},
                             "v2": {"url": redis_graph.redacted(args.v2_url), "graph": args.v2_graph, "kg": str(args.v2_kg)}}}

    log("scanning KGX files")
    nodes = {name: scan_nodes(dump.kg) for name, dump in zip(names, dumps)}
    concepts = nodes["v2"]["concepts"]
    edges = scan_edges(args.v2_kg, {cid: c[0] for cid, c in concepts.items()}, set(nodes["v2"]["variables"]))
    v1_edges = scan_edges(args.v1_kg, {cid: c[0] for cid, c in nodes["v1"]["concepts"].items()},
                          set(nodes["v1"]["variables"]))

    # A1: concept search
    log("A1 concept search")
    curated = search_runs(dumps, curated_queries(args.lay_terms, concepts))
    synonym_set, eligible = synonym_queries(concepts, 500, rng)
    synonyms = search_runs(dumps, synonym_set)
    variables = nodes["v2"]["variables"]
    dark = sorted(set(variables) - edges["mentioned"])
    variable_rows = []
    for query in variable_text_queries(variables, dark, 200, rng):
        row = {"query": query["query"], "expected": query["expected"]}
        for dump in dumps:
            found = [r[0] for r in dump.run(VARIABLE_SEARCH[dump.name], {"q": ev.fts_terms(query["query"])},
                                            timing="text_to_variables")]
            row[dump.name] = ev.rank_of(found, query["acceptable"])
        variable_rows.append(row)
    report["a1_search"] = {
        "curated": {"summary": summarize_search(curated, names, by="kind"), "queries": curated},
        "synonyms": {"eligible_concepts": eligible,
                     "summary": summarize_search(synonyms, names, by="ambiguous"),
                     "by_category": summarize_search(synonyms, names, by="kind"),
                     "misses_v2": [r for r in synonyms if r["v2"] is None][:25]},
        "variable_text": {"summary": {name: ev.search_metrics([r[name] for r in variable_rows]) for name in names},
                          "examples": variable_rows[:10]},
    }

    # A2: dark variables
    log("A2 dark variables")
    report["a2_dark_variables"] = {dump.name: {key: dump.run(query)[0][0] for key, query in DARK.items()}
                                   for dump in dumps}
    report["a2_dark_variables"]["variable_index"] = {"v1": "shared biolink:NamedThing(name, description)",
                                                     "v2": "own biolink:StudyVariable(name, description)"}

    # A3: dug-mcp collisions
    log("A3 C1 id lookup")
    sample_ids = rng.sample(sorted(v for v, (dug_id, _) in variables.items() if dug_id), 1000)
    c1 = {}
    for dump in dumps:
        hits, budget_end = 0, time.time() + 120
        for vid in sample_ids:
            hits += len(dump.run(DUG_ID_LOOKUP, {"id": variables[vid][0]}, timing="dug_id_lookup")) == 1
            if time.time() > budget_end:
                break
        runs = len(dump.times["dug_id_lookup"])
        c1[dump.name] = {"lookups": runs, "found": hits} | latency(dump.times["dug_id_lookup"])
        c1[dump.name]["old_mcp_prefix_lookup_hits"] = sum(
            dump.run(OLD_MCP_LOOKUP, {"id": variables[vid][0]})[0][0] for vid in sample_ids[:10])
    report["a3_c1_id_lookup"] = c1

    log("A3 C2 types, C4 fan-out, C6 evidence, negation")
    report["a3_c2_types"] = {}
    for name in names:
        cats = collections.Counter(c[0] for c in nodes[name]["concepts"].values())
        total = sum(cats.values())
        report["a3_c2_types"][name] = {"concepts": total, "named_thing_only": cats[biolink.NAMED_THING],
                                       "specific_share": round(1 - cats[biolink.NAMED_THING] / total, 4)}
    sizes = [counts for counts in edges["groups"].values()]
    report["a3_c4_fanout"] = {
        "groups": len(sizes),
        "mean_concepts_per_group": {"all (v1)": round(statistics.mean(c[0] for c in sizes), 3),
                                    "tier<=2": round(statistics.mean(c[1] for c in sizes), 3),
                                    "tier1": round(statistics.mean(c[2] for c in sizes), 3)},
        "groups_with_more_than_one": {"all (v1)": sum(c[0] > 1 for c in sizes),
                                      "tier<=2": sum(c[1] > 1 for c in sizes),
                                      "tier1": sum(c[2] > 1 for c in sizes)},
        "groups_with_no_tier1": sum(c[2] == 0 for c in sizes),
        "groups_whose_rank1_is_exact": sum(c[3] > 0 for c in sizes),
    }
    report["a3_c6_evidence"] = {name: {k: e["counts"][k] for k in ("mentions", "with_spans", "with_tier",
                                                                   "with_lexical_support")}
                                for name, e in (("v1", v1_edges), ("v2", edges))}
    shown_positive = v1_triples(args.v1_kg, edges["negated"])
    report["a3_negation"] = {"v2_negated_edges": len(edges["negated"]),
                             "same_triples_in_v1_without_negated": len(shown_positive),
                             "v1_edges_with_negated_field": len(v1_edges["negated"])}

    log("A3 C5 cohort intersection")
    c5 = []
    for label, a, b in COHORT_PAIRS:
        row = {"pair": label, "a": a, "b": b}
        row["v1_all_mentions"] = sorted(r[0] for r in v1.run(cohort_query(False), {"a": a, "b": b}, "cohort"))
        row["v2_all_mentions"] = sorted(r[0] for r in v2.run(cohort_query(False), {"a": a, "b": b}))
        row["v2_tier_le_2"] = sorted(r[0] for r in v2.run(cohort_query(True), {"a": a, "b": b}, "cohort"))
        first = {r[0] for r in v1.run(MCP_COHORT_STEP, {"id": a})}
        second = {r[0] for r in v1.run(MCP_COHORT_STEP, {"id": b})}
        row["v1_mcp_today"] = sorted(first & second)
        row["mcp_today_false_negatives"] = len(set(row["v1_all_mentions"]) - (first & second))
        c5.append(row)
    report["a3_c5_cohort"] = [{k: (len(v) if isinstance(v, list) else v) for k, v in row.items()} for row in c5]

    # A4: speed
    log("A4 speed")
    hubs = [cid for cid, n in edges["variable_mentions"].most_common() if n >= 50]
    speed_concepts = rng.sample(hubs, min(50, len(hubs)))
    speed_studies = rng.sample(sorted(nodes["v2"]["studies"]), 50)
    for dump in dumps:
        dump.run(TOP_VARIABLES[dump.name], {"id": speed_concepts[0]})  # warm-up
        for cid in speed_concepts:
            dump.run(TOP_VARIABLES[dump.name], {"id": cid}, timing="concept_to_top50_variables")
        for sid in speed_studies:
            dump.run(STUDY_PARTS[dump.name], {"id": sid}, timing="study_parts")
        for _ in range(4):  # cohort: 10 pairs already timed once in C5; 4 more rounds
            for _, a, b in COHORT_PAIRS:
                dump.run(cohort_query(dump.name == "v2"), {"a": a, "b": b}, timing="cohort")
    report["a4_speed"] = {key: {dump.name: latency(dump.times[key]) for dump in dumps}
                          for key in sorted({k for dump in dumps for k in dump.times})}
    report["a4_speed"]["notes"] = {
        "study_parts": "v1: study -> variables count; v2: study -> datasets -> variable counts",
        "cohort": "v1 over all mentions, v2 over tier <= 2 (C5 runs included)",
        "concept_to_top50_variables": "v1 unordered (no fields to order by); v2 tier <= 2, ordered",
        "text_to_concepts": f"A1 queries, top {RERANK_WINDOW} retrieved",
        "dug_id_lookup": "v1 has no dug_id index (label scan); v2 has one",
    }
    report["meta"]["seconds"] = round(time.time() - started)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, indent=1, default=str))
    log(f"wrote {args.out}")


if __name__ == "__main__":
    main()
