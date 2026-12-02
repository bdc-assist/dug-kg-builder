"""Score the judged items (B1 mention precision, B2 ranking) and the team's audit of Claude's labels.

Inputs in eval/judging/: key.jsonl and b2_lists.json (from sample.py), labels-*.jsonl (one file per Claude
judge batch), and optionally audit-labels.jsonl (team labels: {"item", "reviewer", "label"}).

usage: uv run python eval/score.py                      # writes eval/results/judged.json
       uv run python eval/score.py --pick-audit 100     # writes judging/audit.jsonl for the review page
"""

import argparse
import collections
import itertools
import json
import math
import random
from pathlib import Path

from dug_bot_kg import evaluation as ev

HERE = Path(__file__).resolve().parent
LABELS = ("exact", "related", "wrong", "unsure")
GAIN = {"exact": 2, "related": 1, "wrong": 0, "unsure": 0}
KAPPA_FLOOR = 0.6


def read_jsonl(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def claude_labels(judging: Path) -> tuple[dict[str, str], dict[str, dict[str, str]]]:
    """Final label per item (majority across judges, ties to the earliest batch) and each judge's labels."""
    by_judge = {}
    for path in sorted(judging.glob("labels-*.jsonl")):
        rows = read_jsonl(path)
        bad = [row for row in rows if row.get("label") not in LABELS]
        if bad:
            raise SystemExit(f"{path.name}: invalid labels, e.g. {bad[0]}")
        by_judge[path.stem] = {row["item"]: row["label"] for row in rows}
    final = {}
    for item in {i for labels in by_judge.values() for i in labels}:
        votes = [labels[item] for labels in by_judge.values() if item in labels]
        counts = collections.Counter(votes)
        top = max(counts.values())
        final[item] = next(v for v in votes if counts[v] == top)
    return final, by_judge


def judge_agreement(by_judge: dict[str, dict[str, str]]) -> dict:
    pairs = {}
    for (a, la), (b, lb) in itertools.combinations(sorted(by_judge.items()), 2):
        shared = sorted(set(la) & set(lb))
        if shared:
            x, y = [la[i] for i in shared], [lb[i] for i in shared]
            pairs[f"{a}~{b}"] = {"items": len(shared), "agree": round(sum(p == r for p, r in zip(x, y)) / len(shared), 3),
                                 "kappa": ev.cohen_kappa(x, y),
                                 "kappa_correct_vs_wrong": ev.cohen_kappa([p != "wrong" for p in x],
                                                                          [r != "wrong" for r in y])}
    kappas = [p["kappa"] for p in pairs.values() if p["kappa"] is not None]
    return {"pairs": pairs, "mean_kappa": round(sum(kappas) / len(kappas), 3) if kappas else None}


def proportion(rows: list[str]) -> dict:
    counts = collections.Counter(rows)
    judged = len(rows) - counts["unsure"]
    out = {"n": len(rows)} | {label: counts[label] for label in LABELS}
    for name, good in (("strict", ("exact",)), ("lenient", ("exact", "related"))):
        hits = sum(counts[g] for g in good)
        out[f"{name}_precision"] = round(hits / judged, 4) if judged else None
        out[f"{name}_ci95"] = ev.wilson_ci(hits, judged)
    return out


def weighted(parts: dict[int, dict], shares: dict[int, float], tiers: tuple[int, ...], name: str) -> dict:
    """Population precision over the given tiers, weighting each tier's sample precision by its share."""
    total = sum(shares[t] for t in tiers)
    p = var = 0.0
    for t in tiers:
        w = shares[t] / total
        pt = parts[t][f"{name}_precision"] or 0.0
        n = parts[t]["n"] - parts[t]["unsure"]
        p += w * pt
        var += w * w * pt * (1 - pt) / n if n else 0.0
    half = 1.96 * math.sqrt(var)
    return {"precision": round(p, 4), "ci95": (round(max(0, p - half), 4), round(min(1, p + half), 4)),
            "share_of_mentions_kept": round(total, 4)}


def score_b1(keys: list[dict], final: dict[str, str], tier_mentions: dict[str, int]) -> dict:
    rows = [k for k in keys if k["b1"] and k["item"] in final]
    by = collections.defaultdict(list)
    for k in rows:
        label = final[k["item"]]
        by[("tier", k["confidence_tier"])].append(label)
        by[("lexical_support", k["lexical_support"])].append(label)
        rank = k["candidate_rank"]
        by[("candidate_rank", "none" if rank is None else "1" if rank == 1 else ">1")].append(label)
        by[("program", k["program"])].append(label)
    groups = collections.defaultdict(dict)
    for (dimension, value), labels in sorted(by.items(), key=lambda kv: (kv[0][0], str(kv[0][1]))):
        groups[dimension][str(value)] = proportion(labels)
    total = sum(tier_mentions.values())
    shares = {int(t): n / total for t, n in tier_mentions.items()}
    tiers = {t: groups["tier"][str(t)] for t in (1, 2, 3)}
    population = {}
    for name in ("strict", "lenient"):
        population[name] = {"v1_all_mentions": weighted(tiers, shares, (1, 2, 3), name),
                            "v2_tier_le_2": weighted(tiers, shares, (1, 2), name),
                            "v2_tier_1": weighted(tiers, shares, (1,), name)}
        correct = {t: shares[t] * (tiers[t][f"{name}_precision"] or 0) for t in (1, 2, 3)}
        all_correct = sum(correct.values())
        population[name]["correct_mentions_dropped_by_tier_le_2"] = round(correct[3] / all_correct, 4)
        population[name]["correct_mentions_dropped_by_tier_1"] = round((correct[2] + correct[3]) / all_correct, 4)
    # Breakdowns weighted back to the population: each item stands for its tier's mentions / items sampled.
    sampled = collections.Counter(k["confidence_tier"] for k in rows)
    weight = {t: tier_mentions[str(t)] / sampled[t] for t in sampled}
    weighted_groups = collections.defaultdict(dict)
    for dimension in ("lexical_support", "candidate_rank"):
        cells = collections.defaultdict(lambda: [0.0, 0.0, 0.0])
        for k in rows:
            value = k[dimension] if dimension == "lexical_support" else (
                "none" if k["candidate_rank"] is None else "1" if k["candidate_rank"] == 1 else ">1")
            w, label = weight[k["confidence_tier"]], final[k["item"]]
            cells[value][0] += w
            cells[value][1] += w * (label in ("exact", "related"))
            cells[value][2] += w * (label == "exact")
        for value, (w, lenient, strict) in sorted(cells.items()):
            weighted_groups[dimension][value] = {"share_of_mentions": round(w / total, 4),
                                                 "lenient_precision": round(lenient / w, 4),
                                                 "strict_precision": round(strict / w, 4)}
    return {"items": len(rows), "groups": groups, "population": population, "weighted_groups": weighted_groups,
            "note": "Sample is stratified by tier: `groups` are sample proportions; `weighted_groups` and "
                    "`population` weight each tier by its share of all mentions."}


def score_b2(b2_lists: dict, final: dict[str, str]) -> dict:
    per_concept, wins = [], collections.Counter()
    for cid, entry in b2_lists.items():
        gains = {name: [GAIN[final.get(i, "unsure")] for i in entry[name]] for name in ("v1", "v2")}
        pool = [GAIN[final.get(i, "unsure")] for i in set(entry["v1"]) | set(entry["v2"])]
        row = {"concept": cid, "name": entry["name"], "category": entry["category"],
               "variable_mentions": entry["variable_mentions"], "shared_items": len(set(entry["v1"]) & set(entry["v2"])),
               "unjudged_or_unsure": sum(final.get(i, "unsure") == "unsure" for i in set(entry["v1"]) | set(entry["v2"]))}
        for name in ("v1", "v2"):
            row[f"{name}_p10_strict"] = ev.precision_at_k(gains[name], 10, threshold=2)
            row[f"{name}_p10_lenient"] = ev.precision_at_k(gains[name], 10, threshold=1)
            row[f"{name}_ndcg10"] = round(ev.ndcg_at_k(gains[name], pool, 10), 4)
        for metric in ("p10_strict", "p10_lenient", "ndcg10"):
            diff = row[f"v2_{metric}"] - row[f"v1_{metric}"]
            wins[(metric, "v2" if diff > 1e-9 else "v1" if diff < -1e-9 else "tie")] += 1
        per_concept.append(row)
    summary = {}
    for metric in ("p10_strict", "p10_lenient", "ndcg10"):
        summary[metric] = {
            "v1_mean": round(sum(r[f"v1_{metric}"] for r in per_concept) / len(per_concept), 4),
            "v2_mean": round(sum(r[f"v2_{metric}"] for r in per_concept) / len(per_concept), 4),
            "v2_wins": wins[(metric, "v2")], "v1_wins": wins[(metric, "v1")], "ties": wins[(metric, "tie")],
            "sign_test_p": ev.sign_test(wins[(metric, "v2")], wins[(metric, "v1")])}
    return {"concepts": len(per_concept), "summary": summary, "per_concept": per_concept}


def score_audit(judging: Path, final: dict[str, str], keys: list[dict], tier_mentions: dict[str, int]) -> dict | None:
    path = judging / "audit-labels.jsonl"
    if not path.exists():
        return None
    votes = collections.defaultdict(list)
    for row in read_jsonl(path):
        if row.get("label") in LABELS:
            votes[row["item"]].append(row["label"])
    team = {item: collections.Counter(v).most_common(1)[0][0] for item, v in votes.items()}
    items = sorted(i for i in team if i in final)
    claude = [final[i] for i in items]
    people = [team[i] for i in items]
    kappa = ev.cohen_kappa(claude, people)
    binary = ev.cohen_kappa([c != "wrong" for c in claude], [p != "wrong" for p in people])
    confusion = collections.Counter(zip(claude, people))
    # The same audit items scored with the team's labels and with Claude's, per tier and weighted to the population.
    tier_of = {k["item"]: k["confidence_tier"] for k in keys if k["b1"]}
    total = sum(tier_mentions.values())
    shares = {int(t): n / total for t, n in tier_mentions.items()}
    by_tier, population = {}, {}
    for who, labels in (("team", team), ("claude", final)):
        tiers = {t: proportion([labels[i] for i in items if tier_of.get(i) == t]) for t in (1, 2, 3)}
        if any(tiers[t]["n"] - tiers[t]["unsure"] == 0 for t in tiers):
            continue
        by_tier[who] = tiers
        population[who] = {name: {"v1_all_mentions": weighted(tiers, shares, (1, 2, 3), name),
                                  "v2_tier_le_2": weighted(tiers, shares, (1, 2), name),
                                  "v2_tier_1": weighted(tiers, shares, (1,), name)} for name in ("strict", "lenient")}
    return {"items": len(items), "reviewers": len({r["reviewer"] for r in read_jsonl(path)}),
            "agree": round(sum(c == p for c, p in zip(claude, people)) / len(items), 3) if items else None,
            "kappa": kappa, "kappa_correct_vs_wrong": binary,
            "reliable": kappa is not None and kappa >= KAPPA_FLOOR,
            "confusion_claude_by_team": {f"{c}->{p}": n for (c, p), n in sorted(confusion.items())},
            "by_tier": by_tier, "population": population,
            "disagreements": [{"item": i, "claude": final[i], "team": team[i]} for i in items if final[i] != team[i]]}


def pick_audit(judging: Path, keys: list[dict], final: dict[str, str], n: int, seed: int) -> None:
    rng = random.Random(seed)
    items = {row["item"]: row for row in read_jsonl(judging / "items.jsonl")}
    chosen = []
    for tier, k in zip((1, 2, 3), (n // 3, n // 3, n - 2 * (n // 3))):
        pool = sorted(key["item"] for key in keys if key["b1"] and key["confidence_tier"] == tier
                      and final.get(key["item"]) != "unsure")
        chosen += rng.sample(pool, min(k, len(pool)))
    chosen += sorted(i for i, label in final.items() if label == "unsure" and i not in chosen)
    rng.shuffle(chosen)
    (judging / "audit.jsonl").write_text("".join(json.dumps(items[i], ensure_ascii=False) + "\n" for i in chosen))
    print(f"wrote {len(chosen)} audit items to {judging / 'audit.jsonl'}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--judging", type=Path, default=HERE / "judging")
    parser.add_argument("--out", type=Path, default=HERE / "results" / "judged.json")
    parser.add_argument("--pick-audit", type=int, metavar="N")
    args = parser.parse_args()
    keys = read_jsonl(args.judging / "key.jsonl")
    sample = json.loads((args.judging / "sample.json").read_text())
    final, by_judge = claude_labels(args.judging)
    if args.pick_audit:
        pick_audit(args.judging, keys, final, args.pick_audit, sample["seed"])
        return
    missing = [k["item"] for k in keys if k["item"] not in final]
    report = {"items": len(keys), "labelled": len(final), "missing_labels": len(missing),
              "labels": dict(collections.Counter(final.values())),
              "judges": judge_agreement(by_judge),
              "b1": score_b1(keys, final, sample["tier_mentions"]),
              "b2": score_b2(json.loads((args.judging / "b2_lists.json").read_text()), final),
              "audit": score_audit(args.judging, final, keys, sample["tier_mentions"])}
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, indent=1))
    print(json.dumps({k: report[k] for k in ("items", "labelled", "missing_labels", "labels")}))


if __name__ == "__main__":
    main()
