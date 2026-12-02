# dug-bot-kg

Builds a Biolink knowledge graph (KGX JSONL) from the Dug `annotate_and_index`
output that Roger stores in lakeFS (`bdc-roger-v2`).

```
biolink:Study  -[biolink:has_part]->  biolink:StudyVariable
(biolink:Study | biolink:StudyVariable)  -[biolink:mentions]->  concept (biolink:NamedThing or subclass)
concept  -[biolink:<predicate>]->  concept      # kg_answers edges from Dug concept expansion
```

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
predicate, counters, and `failed_folders`).

The build runs in parallel with bounded memory (`pipeline.py`):

1. Folders are split into contiguous chunks. Each worker process builds one chunk and
   appends its nodes and edges to shard files, hash-partitioned by id.
2. Each partition is merged on its own, folding the records for an id in chunk order.
   The result is the same graph as a single sequential pass.
3. The sorted partitions are k-way merged into the output files. Keys are written in
   a fixed order, so the output is byte-identical for any `--workers`, `--chunk-mb`
   or `--buckets` setting.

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
`/var/local/kebedey/data/kg`.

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
- Studies and variables that repeat across data dictionaries are merged by ID.
- A variable gets one `has_part` edge per parent study. The same variable can
  belong to several study versions.
- Concept categories come from the Dug identifier types, resolved with bmt against
  Biolink 4.2.2. Unknown types and mixins fall back to `biolink:NamedThing`.
- The Biolink schema and predicate map are vendored in `src/dug_bot_kg/resources/`,
  because bmt's default `raw.githubusercontent.com` download isn't reachable from
  every host.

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
- **Indexes:** a range index on `id` for every label, and a full-text index on
  `name` and `description` for `biolink:NamedThing`. Query the full-text index with
  ``CALL db.idx.fulltext.queryNodes('biolink:NamedThing', 'asthma')``.
  FalkorDB 4.22 accepts list properties such as `synonyms` in a full-text index
  but doesn't index their values, so synonyms aren't searchable this way.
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
and then holds about 2.3 GB of graph in memory.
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
