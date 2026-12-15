# Data transfer: moving embeddings between machines

Two complementary procedures, depending on what you move:

> All commands assume the **repository root** as working directory (so `.env`
> is found); the tools themselves live in `scripts/`.

| | `db_tool.sh` (whole DB) | `export/import_embeddings.py` (vectors only) |
|---|---|---|
| Moves | graph + vectors + indexes + status flags (`.dump`) | vectors only (JSON, keyed by text hash) |
| Graph itself | moved wholesale | must be re-ingested/restored separately |
| Recompute needed | none (if dumped in a healthy state) | remaining `todo` nodes only |
| Neo4j downtime | yes (service is stopped) | no |
| Use for | shipping a ready-to-serve DB | resuming interrupted embedding work across machines |

## Whole database via `db_tool.sh`

`neo4j-admin` dump/restore wrapper: every database becomes its own
`<DB>.dump` (system DB included), containing nodes, relationships,
properties, **vector embeddings and indexes/constraints** — nothing is
recomputed on the target.

Requirements: a native (systemd) Neo4j install with `neo4j-admin` on PATH;
root or passwordless `sudo` (the script elevates to the Neo4j data-directory
owner itself); a dump directory writable by that owner
(`/var/lib/neo4j/backup` is the safe default — the script prints a permission
diagnosis via `namei` if traversal is blocked).

On the **source** machine:

```bash
./scripts/db_tool.sh dump /var/lib/neo4j/backup          # stops Neo4j, dumps, restarts it
# optional: --keep-running to leave the service stopped
scp /var/lib/neo4j/backup/*.dump server:/path/to/dumps/
```

On the **target** machine (as root/sudo, Neo4j stopped by the script):

```bash
./scripts/db_tool.sh restore /path/to/dumps              # loads every *.dump, restarts Neo4j
```

Pass explicit DB names as the second argument to dump/restore only a subset;
`--no-start` leaves the service stopped after a restore.

**Dump only from a healthy state.** A dump captures whatever the graph looks
like at that moment — including missing indexes or `todo` flags left by an
interrupted `insert_embeddings.py`. So either run
`python3 scripts/embedding_status.py` first (expect ~100% `done`, and
`SHOW INDEXES` complete), or after restoring run
`python3 scripts/insert_embeddings.py` once — it is fast when only gaps/indexes are
missing (it skips `done` nodes and uses `IF NOT EXISTS` for indexes).

## Graph rebuilt via `KGB/graph_io.py import`

`graph_io.py` snapshots carry only range/text/point indexes: the
**full-text** indexes the API queries by name (`search_fulltext_it`, `search_fulltext_en`,
`title_fulltext`, `authors_fulltext`) are owned by this repo and are NOT in
the snapshot. After every import, recreate them (no embedding model needed,
safe to re-run):

```bash
python3 scripts/create_search_indexes.py --dry-run   # what is missing/outdated
python3 scripts/create_search_indexes.py
sudo systemctl restart kgq                           # clean startup index check
```

Definitions live in `search_indexes.py`. An index with an outdated definition
(e.g. `authors_fulltext` still on the legacy `ContributionActor` label) is
dropped and rebuilt, which `IF NOT EXISTS` alone would not do.
`insert_embeddings.py` calls the same code at its end and no longer drops the
full-text indexes at its start.

## Embeddings only via export / import

Use this when the graph is rebuilt or re-ingested on the target by other
means, and only the computed vectors need to travel. Export the computed
embeddings here, restore them on another machine, and finish the remaining
work there. This doubles as the sanity check that an interrupted embedding job
can be resumed from a different machine before we move to a stable
environment.

### Why the order matters

- `import_embeddings.py` re-attaches vectors and flags those fields `done`,
  so a later `insert_embeddings.py` **skips them** and only computes what is
  still missing.
- `import_embeddings.py` creates **no indexes**. The `insert_embeddings.py`
  run afterwards is what creates the vector and full-text indexes — on a
  graph where everything is already `done` it is fast (only the remaining
  texts are embedded).
- Running `insert_embeddings.py` **before** the import on a fresh graph makes
  every node `todo` and re-embeds everything (~2h wasted; the import would then
  just overwrite those vectors).

### Steps

On the **source** machine (statuses must not be reset first):

```bash
python3 scripts/export_embeddings.py data/export_$(date +%Y%m%d).json
```

Write exports into `data/`: that directory is gitignored, so the vectors
(they encode the graph corpus) never end up in the public repository.

Read-only apart from writing the JSON. The file starts with a meta record:

```json
[
  {"meta": {"model": "BAAI/bge-m3", "dims": 1024, "prompts": false, "created": "2026-09-22T14:03:12"}},
  {"key": "<sha256 of the embedded text>", "label": "Contribution", "field": "descrEmbedding", "vector": [...]},
  ...
]
```

Transfer the file (plus however you move the graph itself) to the target.

On the **target** machine, in this exact order:

```bash
# 1. restore/re-ingest the graph (whole-DB dump: ./scripts/db_tool.sh restore <dir>,
#    otherwise your usual ingestion procedure)
# 2. re-attach the exported embeddings BEFORE doing any embedding work
python3 scripts/import_embeddings.py data/export_YYYYMMDD.json
# 3. compute only what is still missing + create all indexes
python3 scripts/insert_embeddings.py
# 4. verify
python3 scripts/embedding_status.py
```

`import_embeddings.py` verifies the meta record (`model` + `dims`) against the
target machine's configuration **before opening a database connection**. A file
produced by a different model or dimension count is refused, because its
vectors would be silently incompatible. Old files without a meta record are
accepted with a warning, and each vector's length is still checked.

`insert_embeddings.py` needs the embedding model (and `HF_TOKEN`); the import
alone does not — it never loads sentence-transformers.

### What is and is not in the export

- Included: every node that currently has a vector property, per
  `TEXT_BUILDERS` in `embedding_text.py`
  (Contribution description/title/subtitle, Recommendation, Gap, Project).
- Not included: status flags (they travel with the graph itself), indexes
  (recreated by `insert_embeddings.py`), and nodes with no vector yet —
  those are the ones the target machine will compute.
- Empty-text nodes (no description/content to embed) are never exportable;
  they stay flagged `todo` everywhere by design and show up in
  `embedding_status.py`.

### Verifying

```bash
python3 scripts/embedding_status.py
```

Read-only, runs in seconds. Expect ~100% `done` per field except the small
number of empty-text nodes. If anything shows `todo`, re-run
`insert_embeddings.py` (it only processes `todo`/unflagged nodes).

## ColBERT reranker index

Used only when `RERANKER_KIND = "colbert"` (`query_config.py`, or
`"reranker": "colbert"` per request). It lives **outside Neo4j**, in a
folder of files, so moving it is a plain copy: there is no import step.

Needs `FlagEmbedding` (pinned in `requirements.txt`) on the build machine
**and** on every serving machine: the query is encoded with the same model.

On the **build** machine (GPU / many cores; needs the graph):

```bash
python3 scripts/build_colbert_index.py            # full build -> data/colbert/
python3 scripts/build_colbert_index.py --update   # later: only new / edited texts
```

It prints the number of docs, tokens per doc, and the folder size. A full
build is safe to interrupt: the previous index stays valid until the new one is
swapped in, and an interrupted `--update` keeps everything it had encoded.

Copy the whole folder to every serving machine:

```bash
rsync -a data/colbert/ server:/path/to/KGQ-local/data/colbert/
```

Then restart the API (the index is opened once at startup). Use
`COLBERT_INDEX_DIR` in `.env` to keep it somewhere else.

- **Keys** are the sha256 of the exact text the reranker reads
  (`embedding_text.rerank_text`), so they survive graph rebuilds, like the
  dense export. A node whose text changed after the build is a *miss*: per
  `COLBERT_ON_MISS` it is either encoded on the fly (`encode`, slow on a laptop
  CPU) or left unscored and shown as "far". `colbert_misses` in each search
  response (and `scripts/query_benchmark.py`) tells you when it is time for a
  `--update` build.
- **Meta check**: `index.json` records model, dims and `doc_max_length`. A
  folder built with different settings is refused when it is loaded.
  The FlagEmbedding version is only warned about.
- The folder is under `data/`, which is gitignored (it encodes the corpus).

## Troubleshooting

- **Restore fails with a permissions error** — `neo4j-admin` runs as the Neo4j
  data-directory owner, which must be able to *traverse* every directory up to
  the dump/restore dir. Follow the `namei` diagnosis the script prints, or use
  `/var/lib/neo4j/backup`.
- **Import aborts with a model/dims/prompts mismatch** — the file was produced
  with a different model, or with task prompts on/off differently
  (`USE_EMBEDDING_PROMPTS` follows the model, see `MODEL_PROMPTS` in
  `embedding_text.py`; exports from before bge-m3 went prompt-free say
  `prompts: true`). Either export again from a machine using
  `EMBEDDING_MODEL_NAME`/`EMBEDDING_DIMS` (see `embedding_text.py`), or skip
  the import and let `insert_embeddings.py` compute everything locally.
- **A node's text changed between export and import** — the sha256 join key
  won't match, so its vector is skipped. If that node's status flag still says
  `done` (it came across in the graph dump), `scripts/insert_embeddings.py` will not
  pick it up either. After changing ingestion data, run once with
  `RESET_EMBEDDING_STATUS = True` in `scripts/insert_embeddings.py`.
- **Everything shows `todo` after import** — the import was skipped or failed;
  check its output before re-running `insert_embeddings.py`, otherwise the
  full set gets recomputed.
