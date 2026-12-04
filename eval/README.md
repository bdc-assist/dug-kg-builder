# Evaluating a KG build against the previous one

These tests check whether one build answers dug-mcp's questions better than the last. The current pair is
`bdc-all` (v1) against `bdc-all-v2` (v2). The scripts compare two FalkorDB dumps served read-only, plus the
KGX files the dumps were loaded from.

| Script | Tests | Needs judging |
|---|---|---|
| `auto.py` | A1 concept search (curated lay terms, automatic synonyms, variable text), A2 variables with no concepts, A3 the roadmap's dug-mcp collisions and negation, A4 query speed | no |
| `../tests/test_dump_contract.py` | A5: the "KG v2 contract" holds on a served dump | no |
| `sample.py` → judging → `score.py` | B1 mention precision by tier, B2 top-10 variables per concept, judge agreement, team audit | yes |

## Run

```bash
/var/local/kebedey/data/serve_dumps.sh start        # v1 on 6391, v2 on 6392, read-only; prints sha256

uv run python eval/auto.py                          # -> eval/results/auto.json (about 3 minutes)
FALKORDB_DUMP_URL=redis://127.0.0.1:6392 KG_DUMP_GRAPH=bdc-all-v2 uv run pytest tests/test_dump_contract.py

uv run python eval/sample.py                        # -> eval/judging/items.jsonl, key.jsonl, batch-*.jsonl
# judges write eval/judging/labels-<n>.jsonl, one line per item, following judging/RUBRIC.md
uv run python eval/score.py --pick-audit 100        # -> judging/audit.jsonl for the team review page
# team labels exported to judging/audit-labels.jsonl: {"item", "reviewer", "label"}
uv run python eval/score.py                         # -> eval/results/judged.json

/var/local/kebedey/data/serve_dumps.sh stop         # prints sha256 again: must match
```

Everything is seeded (`--seed`, default 20261202), so the same build gives the same samples.

## Reading the results

- **A1, synonym set.** It favours v2 by construction, because v2 indexes synonyms and v1 doesn't. Read it as
  "what indexing synonyms buys". The curated lay terms are the fairer test.
- **A1, `*_exact_first`.** These rows re-rank the full-text hits so concepts whose name or a synonym equals the
  query come first. This is the fix suggested for dug-mcp. The index alone often scores the canonical concept
  far down: "asthma" → MONDO:0004979 comes about 120th of 124 hits.
- **A3, C5.** "mcp_today" imitates dug-mcp's `find_cohort_variables`: 20 arbitrary variables per concept,
  studies intersected in Python. It is not the dug-mcp code itself.
- **B1.** The sample has the same number of mentions per tier. Population figures weight each tier by its share
  of all mentions. The v1 baseline is all mentions unfiltered, since v1 has the same edges.
- **B2.** The v1 list is what `MATCH … RETURN v LIMIT 10` returns on the v1 dump, with no ORDER BY. That is how
  dug-mcp lists variables today.
- **Judging.** Claude judges every item, and judges share an overlap set so their agreement can be measured.
  The team audits a subset. If Cohen's kappa between Claude and the team is below 0.6, treat B1 and B2 as
  unreliable. `judged.json` → `audit.by_tier` and `audit.population` score the audited items with the team's
  labels and with Claude's side by side, so the tier comparison can be read from the team's labels directly.
  First audit (2026-12-02, one reviewer, 100 B1 items): kappa 0.39. Claude was stricter on nearly every
  disagreement. It called correct-sense generic words "related" and near misses "wrong", where the reviewer
  said "exact" and "related". The tier ordering held under both sets of labels.
