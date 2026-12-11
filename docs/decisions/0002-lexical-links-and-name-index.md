# 0002: Lexical mentions, tier 1 = exact, and a per-name concept index

Dec 11, 2026. Answers the team's review of the v2 dug-mcp server: COPD variables not linked to COPD, COVID-19 in RECOVER returning nothing, tier-1 noise, and concept search choosing narrow concepts ("COVID" → severe COVID-19). Measured on bdc-all-v2 (the Nov 24 build); the new build is that graph with this PR's passes applied.

## Why the graph, not dug-mcp

The gaps come from Dug's annotator, upstream in Roger. The builder keeps every concept Dug sends, so the edges never existed. Patching them at query time in dug-mcp would make the graph and every other consumer disagree with the server, and mix text hits into rankings and cohort counts. Fixing the graph keeps dug-mcp's rule that the KG decides relevance. The gaps should also be reported to Dug.

What Dug misses:
- **No abbreviation at all.** Across 2.48M mentions edges, none has COPD, BMI, CHF, FVC, LDL, HIV or TIA as its matched span.
- **COPD.** 485 variables say "copd" and 9 link to MONDO:0005002. COPDGene's own description opens "Chronic obstructive pulmonary disease (COPD)" with no COPD link.
- **COVID.** 3,863 RECOVER variables say "covid" and none link to COVID-19.

## Choices

| Choice | Why |
|---|---|
| **Add `mentions` edges where a concept's term occurs in the text as a whole-word phrase (case-insensitive) and Dug has no edge for that pair.** The test is the same as `lexical_support: exact`. The pass runs in `enrich.py` after NodeNorm typing, streams `nodes.jsonl` and `edges.jsonl` together (both sorted by id), and takes 2 minutes and 0.9 GB on bdc-all-v2. | Exact lexical support is the most precise signal in the v2 eval (lenient 0.75 for tier 1). |
| **Terms: names and synonyms of two or more content words, of `Disease`, `PhenotypicFeature` and `DiseaseOrPhenotypicFeature` concepts that Dug linked at least once, skipping hubs (more than 5,000 Dug-linked variables).** | Unfiltered, the pass added 4.6M edges, mostly from single words ("index", "date", "symptoms", "you", "post"). Single words are left to Dug, which already links the common disease words: asthma has 1,139 of 1,254 text hits linked. |
| **Acronyms and COVID terms only as reviewed aliases** (`resources/lexical_aliases.yaml`, 119 entries). `eval/acronym_candidates.py` proposes acronyms whose letters are the initials of one of the concept's own multi-word names; rejections are kept in the same file. | Neither case nor corpus counts can tell an acronym from a word: descriptions are mostly lower case ("ecg" is in capitals 27 times out of 11,016). The initials test drops upper-cased words (TIME, PAIN) and stray synonyms (PAC → gonorrhea). It can't drop words (WAS, ALL, COLD → COPD) or other BDC meanings (PID, CRF, FRAM), so a person decides. "COVID" isn't a synonym of COVID-19 in the graph. |
| **Edges carry `link_source: lexical`, `span_provenance: lexical_match` and the usual span fields, with no `candidate_rank`.** They get tiers and program frequencies like Dug's. | Consumers and the eval can tell them apart, and nothing else needs a special case. |
| **Tier 1 = `lexical_support: exact`**; rank 1 alone no longer qualifies. | Judged lenient precision of v2 tier 1: exact 0.75 (n=104), rank 1 with token support 0.39 (n=36), rank 1 with none 0.60 (n=10); tier 2 is 0.49 (n=150). The tier ≤ 2 set doesn't change. |
| **`ConceptName` nodes**, one per distinct name or synonym (case-insensitive), with a full-text index on `text`. Built by the loader, not in the KGX files. | The `NamedThing` index holds a concept's name and synonyms as one text, and length normalisation penalises concepts with many synonyms. For "covid", COVID-19 (73 synonyms) scores 4.4 and "severe COVID-19" 7.0. Per-name scoring measures one name against the query. |

## Results on bdc-all-v2

- **Edges.** 124,245 lexical mentions added (3,466,195 → 3,590,440 edges), touching 89,086 elements, 33,090 of which had no concept link before. Kinds: 79,977 phrase, 18,519 acronym, 25,749 COVID-term.
- **Tiers.** Tier 1 went from 795,610 to 703,632, tier 2 from 1,518,293 to 1,734,516, and tier 3 stays at 167,358. 216,223 of Dug's rank-1 links without an exact match moved to tier 2; every lexical link is tier 1.
- **Review cases.**
  - COPD: +455 links from its phrases and the reviewed COPD acronym, where Dug had 9.
  - COVID-19: +11,065. Long COVID (UMLS:C5706081): +15,019, through "PASC" and "long COVID".
- **Precision.** 190 lexical links judged with the B1 rubric by two judges, who shared 40 items (kappa 0.73). Results are in `eval/results/lexical.json`:

  | Kind | n | Exact | Lenient |
  |---|---|---|---|
  | phrase | 100 | 0.53 | 0.96 |
  | acronym | 60 | 0.38 | 0.92 |
  | COVID term | 30 | 0.20 | 0.93 |

  Most "related" COVID links match RECOVER form names (`form: covid_symptoms`), so the link is on topic rather than about the infection. The wrong ones included "osa" in rice miRNA names and "mcv" meaning sulcus curvature.
- **Concept search.** Measured on the new graph with the curated lay terms (`eval/queries/lay_terms.tsv`) and 200 synonym queries drawn like A1's (`synonym_queries`, seed 20261202). Exact-first means concepts whose name or a synonym equals the query come first, as dug-mcp does.

  | hit@1 | `NamedThing` index | with exact-first | `ConceptName` index | with exact-first |
  |---|---|---|---|---|
  | curated lay terms (48) | 0.08 | 0.73 | 0.46 | 0.92 |
  | synonym queries (200) | 0.79 | 0.94 | 0.85 | 0.945 |

  Leaving out names longer than 60 characters lowered synonym hit@1 to 0.895, so every name is indexed.
- **Load.** 317,974 `ConceptName` nodes, created in 3 s. They use about 120 MB of the 2.9 GiB a fresh load of the new graph takes.

## Follow-ups

- Report Dug's abbreviation misses (COPD, COVID, COPDGene's description) to Dug/Roger.
- Real RECOVER study descriptions from dbGaP (the RC_* studies have code names and placeholders).
- FAERS `has_adverse_event` edges arrive labelled `knowledge_assertion` / `manual_agent`; report to ROBOKOP.
- dug-mcp: search `ConceptName` for concept resolution; read `link_source`.
