"""Judge the lexical mentions a build added (``link_source: lexical``), by kind of term.

Kinds: ``phrase`` (a multi-word name or synonym), ``acronym`` and ``covid`` (reviewed aliases). Items
use the B1 format and rubric (judging/RUBRIC.md); judges label them the same way.

usage:
    uv run python eval/sample_lexical.py <kg dir>            # -> judging/lexical/items, key, batch-*.jsonl
    # judges write judging/lexical/labels-<n>.jsonl
    uv run python eval/sample_lexical.py <kg dir> --score    # -> results/lexical.json
"""

import argparse
import collections
import json
import random
from pathlib import Path

from sample import blind_item, load_nodes, mentions
from score import claude_labels, judge_agreement, proportion

from dug_bot_kg import lexical

HERE = Path(__file__).resolve().parent
OUT = HERE / "judging" / "lexical"
QUOTA = {"phrase": 100, "acronym": 60, "covid": 30}
COVID_TERMS = {"covid", "long covid", "pasc", "post-acute sequelae of sars-cov-2", "post-acute sequelae of covid-19"}


def kind(edge: dict, aliases: set[str]) -> str:
    matched = {span.lower() for span in edge["matched_spans"]}
    if matched & COVID_TERMS:
        return "covid"
    return "acronym" if matched & aliases else "phrase"


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("kg", type=Path)
    parser.add_argument("--seed", type=int, default=20261211)
    parser.add_argument("--overlap", type=int, default=40)
    parser.add_argument("--score", action="store_true")
    args = parser.parse_args()

    if args.score:
        final, by_judge = claude_labels(OUT)
        keys = [json.loads(line) for line in (OUT / "key.jsonl").read_text().splitlines()]
        by_kind = collections.defaultdict(list)
        for key in keys:
            by_kind[key["kind"]].append(final[key["item"]])
        result = {"items": len(keys), "judges": judge_agreement(by_judge),
                  "by_kind": {k: {"n": len(v), **proportion(v)} for k, v in sorted(by_kind.items())}}
        (HERE / "results" / "lexical.json").write_text(json.dumps(result, indent=1) + "\n")
        print(json.dumps(result, indent=1))
        return

    aliases = {alias["term"].lower() for alias in lexical.load_aliases()}
    elements, concepts = load_nodes(args.kg)
    edges = collections.defaultdict(list)
    for edge in mentions(args.kg):
        if edge.get("link_source") == lexical.LINK_SOURCE:
            edges[kind(edge, aliases)].append(edge)
    rng = random.Random(args.seed)
    items, keys = [], []
    for name, quota in QUOTA.items():
        for edge in rng.sample(edges[name], min(quota, len(edges[name]))):
            item_id = f"{len(items):04d}{rng.getrandbits(24):06x}"
            items.append({"item": item_id, **blind_item(edge, elements[edge["subject"]], concepts[edge["object"]])})
            keys.append({"item": item_id, "kind": name, "edge_id": edge["id"], "subject": edge["subject"],
                         "object": edge["object"], "population": len(edges[name])})
    order = list(range(len(items)))
    rng.shuffle(order)
    overlap, rest = order[:args.overlap], order[args.overlap:]
    OUT.mkdir(parents=True, exist_ok=True)

    def write(name: str, rows) -> None:
        (OUT / name).write_text("".join(json.dumps(row) + "\n" for row in rows))

    write("items.jsonl", items)
    write("key.jsonl", keys)
    for n in (1, 2):
        batch = overlap + rest[n - 1::2]
        rng.shuffle(batch)
        write(f"batch-{n}.jsonl", (items[i] for i in batch))
    print(json.dumps({"items": len(items), "population": {k: len(v) for k, v in edges.items()}}))


if __name__ == "__main__":
    main()
