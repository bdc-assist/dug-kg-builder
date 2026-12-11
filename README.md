# dug-bot-kg

Builds a Biolink knowledge graph (KGX JSONL) from the Dug `annotate_and_index`
output that Roger stores in lakeFS (`bdc-roger-v2`).

```
biolink:Study  -[biolink:has_part]->  biolink:StudyVariable
biolink:Study  -[biolink:has_part]->  biolink:Dataset  -[biolink:has_part]->  biolink:StudyVariable
(biolink:Study | biolink:StudyVariable)  -[biolink:mentions]->  concept (biolink:NamedThing or subclass)
concept  -[biolink:<predicate>]->  concept      # kg_answers edges from Dug concept expansion
```

See [KG v2 contract](#kg-v2-contract) for every node and edge property.

## Input

One or more crawl directories, each laid out like:

```
annotate_and_index/<dataset>_dataset_pipeline_task_group.crawl_<dataset>/<data_dict>/elements.txt
annotate_and_index/<dataset>_dataset_pipeline_task_group.crawl_<dataset>/<data_dict>/expanded_concepts.txt
```

These files are jsonpickle-encoded Dug objects and may be gzip-compressed.
`io.decode` reads them without jsonpickle or the Dug classes: it walks the parsed
JSON once, resolves `py/id` back-references in jsonpickle's numbering, and returns
every Dug object as a plain dict of its fields. It is ~6x faster than jsonpickle and
was checked against it on samples from every dataset, including each dataset's
largest files.

## Usage

```bash
uv sync
uv run build-kg data/bdc-roger-v2/annotate_and_index/bdc-covid19_dataset_pipeline_task_group.crawl_bdc-covid19 \
    --out data/kg/bdc-covid19
```

Output: `nodes.jsonl`, `edges.jsonl`, and `stats.json` (counts by category and
predicate, counters, `failed_folders`, and `enrich`: mentions by tier, lexical
support and rank, and `lexical`: the terms and edges the lexical pass added).

The kg_answers neighbours Dug stored have no type. To type them, look them up in the
SRI Node Normalizer once and pass the cache to the build:

```bash
uv run fetch-node-types data/kg/bdc-all --out data/kg/node-types.nodenorm.json
uv run build-kg <crawl dirs> --out data/kg/bdc-all-v2 --node-types data/kg/node-types.nodenorm.json
```

The cache records NodeNorm's Babel and Biolink versions. A NodeNorm type is used only
if it is a Biolink 4.2.2 category, so mixin-only answers (e.g. `biolink:GenomicEntity`)
stay `biolink:NamedThing`.

The build runs in parallel with bounded memory (`pipeline.py`):

1. Folders are split into contiguous chunks. Each worker process builds one chunk and
   appends its nodes and edges to shard files, hash-partitioned by id.
2. Each partition is merged on its own, folding the records for an id in chunk order.
   The result is the same graph as a single sequential pass.
3. The sorted partitions are k-way merged into the output files. Keys are written in
   a fixed order, so the output is byte-identical for any `--workers`, `--chunk-mb`
   or `--buckets` setting.
4. `enrich.py` adds what needs the whole graph, in streaming passes: NodeNorm types, then
   lexical mentions (`lexical.py`), then `confidence_tier` and `program_frequency`.

Options:
- `--workers`: number of processes (default: all cores).
- `--chunk-mb`: input per work unit (default 64; chunks are also capped at 200 folders).
- `--buckets`: number of merge partitions (default 64). More partitions mean less memory
  per merge step; use 256 for bdc-parent or bdc-topmed.

A file that can't be read or decoded (for example truncated or zeroed by a crash) doesn't
stop the build. Its folder is logged and listed in `failed_folders`, so a build also checks
the integrity of the download.

On the RENCI host where the data was downloaded, `/var/local/kebedey/data/build_all.sh` builds
every dataset (smallest first) into `data/kg/<dataset>/`, which is a symlink to
`/var/local/kebedey/data/kg`. `build_combined.sh` builds all datasets into one graph;
set `OUT` and `NODE_TYPES` in its environment for a v2 build.

## Mapping notes

- Study and variable IDs get a `dbGaP:` prefix, e.g. `dbGaP:phs002694.v4.p1`.
  Characters that aren't CURIE-safe are percent-encoded, e.g.
  `dbGaP:phs002694_4e-bp1%20comments.v1.p1`. The original Dug ID is kept in `dug_id`.
- Concept `synonyms` come from `identifier.synonyms` only. Dug also writes the
  matched text spans into `concept.search_terms`, so that field isn't used.
- `mentions` edges carry the text spans that link the element to the concept.
  Dug pools spans on one shared concept object per crawl, so we rebuild the
  annotator's input (`ml_ready_desc`: `"<name> (<cleaned name>): <description>"`
  for variables, the raw description for studies) and keep the pooled spans that
  occur in it. The edge fields are:
  - `matched_spans`: the spans found in the input text, matched case-sensitively.
    Absent when none were found (≈1.4%), because the classifier's span text can
    lose characters, e.g. `covid-1 vaccine`.
  - `within_word_spans`: spans that only ever occur inside a longer word, such
    as `interleukin-1` inside "interleukin-18".
  - `span_fields`: whether the matches came from the variable `name` part, the
    `description`, or both.
  - `span_provenance: reconstructed_from_pooled_search_text`. When several spans
    match, the files don't record which one produced the link.
- Study descriptions often start with boilerplate: the "No Study Description
  Available" placeholder, a one-sentence "Data Access NOTE", or the TOPMed program
  paragraph. Spans found only there get `span_fields: ["boilerplate"]`.
- **Lexical mentions** (`lexical.py`) fill gaps in Dug's annotation. Dug matched no
  abbreviation at all: 485 variables say "copd" and 9 linked to COPD; none of the 3,863
  RECOVER variables that say "covid" linked to COVID-19. After the merge, the builder adds a
  `mentions` edge wherever a term below occurs in an element's annotator text as a whole-word
  phrase (case-insensitive) and Dug has no edge for that element and concept:
  - names and synonyms of two or more content words, of disease and phenotype concepts that
    Dug linked at least once and that have at most 5,000 Dug-linked variables;
  - reviewed aliases in `resources/lexical_aliases.yaml`: COVID terms and 114 acronyms.
    `eval/acronym_candidates.py` proposes new acronyms for review.

  Single words are left to Dug. On bdc-all-v2 the pass adds 124,245 edges; judged lenient
  precision is 0.96 for phrases, 0.92 for acronyms and 0.93 for COVID terms
  (`eval/results/lexical.json`; decision record 0002).
- Studies and variables that repeat across data dictionaries are merged by ID.
- A variable gets one `has_part` edge per parent study. The same variable can
  belong to several study versions.
- Concept categories come from the Dug identifier types, resolved with bmt against
  Biolink 4.2.2. Unknown types and mixins fall back to `biolink:NamedThing`. When
  datasets disagree on a concept's category, the deepest Biolink class wins, with
  alphabetical order breaking ties (`stats.json` counts these as
  `concept_category_conflicts`).
- kg_answers edges keep ROBOKOP's qualifiers and evidence fields (see the contract).
  `negated` and the qualifiers are part of the edge id, so "X does not have
  phenotype Y" never merges with "X has phenotype Y".
- IRIs are percent-encoded. Variable IRIs built from Dug-made IDs (not real `phv`
  accessions) put that ID in dbGaP's `phv=` parameter; whether those links resolve
  hasn't been checked.
- The Biolink schema and predicate map are vendored in `src/dug_bot_kg/resources/`,
  because bmt's default `raw.githubusercontent.com` download isn't reachable from
  every host.

## KG v2 contract

What dug-mcp (or any consumer) can rely on in `bdc-all-v2`.

**IDs.** `id` is a CURIE. Studies and variables use `dbGaP:` and keep the bare Dug ID in
`dug_id` (e.g. `dbGaP:phv00000479.v1.p1` / `phv00000479.v1.p1`). 419,590 variable IDs
are Dug-made (`dbGaP:phs…_<name>.vN.pN`), not real `phv` accessions. Datasets use the
local prefix `DUG.DATASET:<study>.<version>.<file stem>`.

**Node types.** Read them from `category`, a one-element list holding the most specific
class. In FalkorDB, `labels(n)` holds every Biolink ancestor in no useful order.

**Nodes**

| Category | Properties |
|---|---|
| `biolink:Study` | `name`, `description` (HTML stripped), `dug_id`, `programs`, `iri` |
| `biolink:StudyVariable` | `name`, `description`, `dug_id`, `programs`, `data_type`, `is_cde`, `iri`, `dataset_names` |
| `biolink:Dataset` | `name` (form or table name), `programs`, `dbgap_table` (`pht…`, when the folder names one) |
| concepts | `name`, `description`, `synonyms`, `equivalent_identifiers`, `iri` |

**`biolink:mentions` edges** (Study/StudyVariable → concept). All are kept, none are filtered:

| Property | Meaning |
|---|---|
| `link_source` | `lexical` on edges the builder added (see Mapping notes); absent on Dug's edges |
| `matched_spans`, `within_word_spans`, `span_fields`, `span_provenance` | the text that links them (see Mapping notes); `span_fields` can be `name`, `description` or `boilerplate`; `span_provenance` is `reconstructed_from_pooled_search_text` on Dug's edges and `lexical_match` on lexical ones |
| `candidate_rank`, `candidate_count` | position of this concept among the element's concepts that matched the same spans, in Dug's order, and the size of that group. Groups hold up to 10 concepts; when one is named exactly like the span it is first in 98% of sampled groups. Absent when no span was found, and on lexical edges. |
| `lexical_support` | `exact`: the concept's name or a synonym occurs in the text as a whole-word phrase (case-insensitive); `token`: they share a word (3+ characters, not a stopword); `none` |
| `program_frequency` | on variable mentions: the highest share, across the variable's programs, of that program's variables that mention this concept. High values mean hub concepts. |
| `confidence_tier` | `3`: no whole-word span, spans only in boilerplate, or an OrganismTaxon with `lexical_support: none`; `1`: otherwise `exact`; `2`: the rest. Judged lenient precision of Dug's edges on bdc-all-v2: `exact` 0.75, tier 2 about 0.5, tier 3 0.07 (`eval/README.md`). |

**kg_answers edges** (concept → concept, from ROBOKOP via Dug): `category`,
`primary_knowledge_source`, `aggregator_knowledge_source`, `knowledge_level`,
`agent_type`, `publications`, `original_edge_id`, plus when ROBOKOP sent them:
`negated`, `qualified_predicate`, `object_aspect_qualifier`, `object_direction_qualifier`,
`frequency_qualifier`, `onset_qualifier`, `sex_qualifier`, `has_evidence`,
`has_percentage`/`has_quotient` (float), `has_count`/`has_total` (int),
`original_subject`, `original_object`, `provided_by`, and `FAERS_llr` (not a Biolink slot).
**Check `negated` before treating an edge as a positive statement.**

**`biolink:has_part`** connects Study → StudyVariable, Study → Dataset and
Dataset → StudyVariable (`primary_knowledge_source: infores:dbgap`). A few ROBOKOP
edges also use `has_part` between concepts, so filter on the endpoint categories or the
source.

Example: the variables that most directly mention a concept, best evidence first.

```cypher
MATCH (c:`biolink:NamedThing` {id: $concept})<-[m:`biolink:mentions`]-(v:`biolink:StudyVariable`)
WHERE m.confidence_tier <= 2
RETURN v.id, v.name, m.matched_spans, m.lexical_support, m.confidence_tier
ORDER BY m.confidence_tier, m.program_frequency
LIMIT 50
```

## Loading into FalkorDB (Redis graph)

FalkorDB is the maintained fork of RedisGraph: a Redis module with the same
`GRAPH.*` commands and Cypher. `load-redis-graph` streams a built KG into a
running server:

```bash
FALKORDB_URL=redis://localhost:6379 uv run load-redis-graph data/kg/bdc-all --save
```

- **Labels:** a node gets one label per Biolink ancestor of its category,
  mixins included. For example, a `biolink:Disease` node is also
  `biolink:DiseaseOrPhenotypicFeature`, `biolink:ThingWithTaxon`, …,
  `biolink:NamedThing`. The `category` property keeps the KGX value.
  Labels contain `:`, so quote them in Cypher:
  ``MATCH (v:`biolink:StudyVariable`)``.
- **Edges:** the predicate is the relationship type, e.g. ``[:`biolink:mentions`]``.
  `subject`, `predicate` and `object` are not stored as edge properties.
- **Properties:** every other KGX field is stored as a property with the same
  name and value. Lists of strings stay lists.
- **Indexes:**
  - a range index on `id` for every label, and on `dug_id` for `biolink:Study` and
    `biolink:StudyVariable`;
  - full-text indexes on `biolink:NamedThing(name, synonyms_text)`,
    `biolink:StudyVariable(name, description)` and `biolink:Study(name, description)`.
  FalkorDB 4.22 accepts list properties in a full-text index but doesn't index their
  values, so the loader adds `synonyms_text`, the synonyms joined with `"; "`. It
  isn't in the KGX files. Variables are `biolink:NamedThing` too, so concept searches
  should exclude them:
  ``CALL db.idx.fulltext.queryNodes('biolink:NamedThing', 'heart attack') YIELD node, score
  WHERE NOT node:`biolink:StudyVariable` RETURN node.id, node.name, score``.
- **Concept names:** every distinct name and synonym of a concept (case-insensitive) also
  becomes a `ConceptName` node with `text` and `concept_id`, under its own full-text index.
  In the `biolink:NamedThing` index a concept's name and synonyms are one text, so length
  normalisation ranks well-named concepts low: for "covid", COVID-19 (73 synonyms) scores
  4.4 and "severe COVID-19" 7.0. Here each name is scored on its own, so search the names
  and keep each concept's best score:
  ``CALL db.idx.fulltext.queryNodes('ConceptName', 'covid') YIELD node, score
  WITH node.concept_id AS id, max(score) AS score
  MATCH (c:`biolink:NamedThing` {id: id}) RETURN c.id, c.name, score ORDER BY score DESC``.
  `ConceptName` nodes aren't in the KGX files and have no edges.
- **Checks:** a batch must create exactly as many nodes or edges as it has rows,
  so a missing endpoint or a duplicate id stops the load. `--verify full` (the
  default) then reads every node and edge back and compares it with the KGX
  record. `--verify-only` runs the same check on an existing graph, such as one
  restored from `dump.rdb`.
- The graph name defaults to the KG directory's name. An existing graph is only
  dropped with `--replace`.

On the RENCI host, `/var/local/kebedey/data/load_redis_graph.sh` runs the
`falkordb/falkordb-server:v4.22.3` image with rootless podman. Its data directory
(`/var/lib/falkordb/data`) is the host folder `/var/local/kebedey/data/redis/bdc-all`.
The script then:
1. loads `kg/bdc-all` and saves `dump.rdb` into that folder;
2. starts a fresh container from the dump and reads every node and edge back;
3. writes `manifest.json` with the image digest, versions and sha256 checksums.

This user has no subuid range, so every podman command needs
`--storage-opt ignore_chown_errors=true`.

To serve the dump, copy `dump.rdb` into an empty folder and start Redis with the
**same FalkorDB version** (4.22.x). FalkorDB's images read `dump.rdb` from
`/var/lib/falkordb/data`:

```bash
podman run -d -p 6379:6379 -v <folder>:/var/lib/falkordb/data:Z \
  -e REDIS_ARGS="--requirepass <password>" docker.io/falkordb/falkordb-server:v4.22.3
```

Mind the image's defaults: `FALKORDB_ARGS` sets `TIMEOUT 1000` (ms) and
`RESULTSET_SIZE 10000`, and Redis runs with `--protected-mode no` and no password
unless `REDIS_ARGS` sets one. Starting from the `bdc-all` dump takes about 20 s,
most of it rebuilding the indexes. The server answers `LOADING` until it is done,
and then holds about 2.3 GB of graph in memory. A fresh load of bdc-all-v2 with lexical
mentions takes 3.5 minutes (`--verify counts`) and uses 2.9 GiB, of which the `ConceptName`
nodes and index are about 120 MB.
`labels(n)` comes back in no useful order, so read a node's type from its
`category` property.

## Container image

CI builds `ghcr.io/bdc-assist/dug-kg-builder:sha-<commit>` on every push to `main` (`.github/workflows/ci.yml`).
Each CLI is a run-to-completion job: the default command prints `build-kg --help`, and the deployment sets
the real one. It runs as UID `10001` with a read-only root (`HOME=/tmp`); inputs and outputs are paths, so
mount them:

```bash
docker run --rm --read-only --tmpfs /tmp -v "$PWD/data:/data" <image> \
  build-kg /data/bdc-roger-v2/annotate_and_index/<crawl dir> --out /data/kg/bdc-all
docker run --rm --read-only --tmpfs /tmp -v "$PWD/data:/data:ro" -e FALKORDB_URL=redis://falkordb:6379 <image> \
  load-redis-graph /data/kg/bdc-all --save
```

## Development

```bash
uv run pytest
uv run ruff check
```
