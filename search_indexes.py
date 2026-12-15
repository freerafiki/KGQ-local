"""Full-text indexes the search API queries BY NAME (see
query_util.EXPECTED_FULLTEXT_INDEXES) — one definition, used by both
scripts/create_search_indexes.py and scripts/insert_embeddings.py.

Why this lives on the KGQ side: the graph snapshot tool (KGB/graph_io.py)
deliberately exports only range/text/point indexes, so after every
`graph_io.py import` these have to be (re)created here. That needs no
embedding model, only the database — run:

    python3 scripts/create_search_indexes.py

`CREATE ... IF NOT EXISTS` alone would keep an index whose DEFINITION is
outdated (e.g. the old `authors_fulltext` on ContributionActor), so an
existing index is compared with the expected labels/properties and rebuilt
when they differ.

No heavy imports here (no sentence-transformers): safe to use anywhere.
"""

_NO_STOP = "standard-no-stop-words"

# name -> (labels, properties, analyzer, eventually_consistent or None)
#
# The analyzer runs on the documents AND on the query string, so a language
# analyzer ('italian' / 'english') drops that language's stopwords and stems on
# both sides. The two search_fulltext_* indexes cover the same nodes: the
# search fragment queries both and keeps the best score per node (one fused
# lexical source, see query_util._fulltext_fragment).
_SEARCH_LABELS = ("Contribution", "Recommendation", "Gap", "Project")
_SEARCH_PROPS = ("officialTitle", "subtitle", "description", "findings",
                 "content", "motivation", "name")
FULLTEXT_INDEXES = {
    # nl + keywords modes (query_util._fulltext_fragment)
    "search_fulltext_it": (_SEARCH_LABELS, _SEARCH_PROPS, "italian", None),
    "search_fulltext_en": (_SEARCH_LABELS, _SEARCH_PROPS, "english", None),
    # title mode (query_util._title_fragment): exact titles, no stopword removal
    "title_fulltext": (
        _SEARCH_LABELS, ("title", "officialTitle", "name", "subtitle"),
        _NO_STOP, None),
    # author mode + the author part of nl (query_util._authors_fragment).
    # People are Author nodes, institutions Institution nodes; the legacy
    # ContributionActor label is kept so older graphs still work. Names must
    # not lose "de", "la", "del": no stopword removal.
    "authors_fulltext": (
        ("Author", "Institution", "ContributionActor"), ("name",),
        _NO_STOP, False),
}

# Index names replaced by the ones above; dropped by ensure_fulltext_indexes.
OBSOLETE_FULLTEXT_INDEXES = ("search_fulltext",)


def _options(analyzer, eventually_consistent):
    cfg = f"`fulltext.analyzer`: '{analyzer}'"
    if eventually_consistent is not None:
        cfg += f", `fulltext.eventually_consistent`: {str(eventually_consistent).lower()}"
    return f"OPTIONS {{ indexConfig: {{ {cfg} }} }}"


def create_statement(name):
    labels, props, analyzer, consistent = FULLTEXT_INDEXES[name]
    return (f"CREATE FULLTEXT INDEX {name} IF NOT EXISTS "
            f"FOR (n:{'|'.join(labels)}) "
            f"ON EACH [{', '.join('n.' + p for p in props)}] "
            f"{_options(analyzer, consistent)}").strip()


def ensure_fulltext_indexes(driver, database, dry_run=False, log=print):
    """Create missing full-text indexes and rebuild outdated ones.

    Returns {name: 'ok' | 'created' | 'rebuilt'} (with dry_run, what WOULD
    happen). Population runs in the background inside Neo4j; the indexes
    answer queries once their state is ONLINE (seconds at this graph size).
    """
    rows, _, _ = driver.execute_query(
        "SHOW FULLTEXT INDEXES YIELD name, labelsOrTypes, properties, options "
        "RETURN name, labelsOrTypes, properties, options", database_=database)
    existing = {}
    for r in rows:
        config = (r["options"] or {}).get("indexConfig") or {}
        existing[r["name"]] = (set(r["labelsOrTypes"]), set(r["properties"]),
                               config.get("fulltext.analyzer"))
    result = {}
    for old in OBSOLETE_FULLTEXT_INDEXES:
        if old in existing:
            log(f"  {old}: {'would be ' if dry_run else ''}dropped (obsolete)")
            if not dry_run:
                driver.execute_query(f"DROP INDEX {old} IF EXISTS", database_=database)
            result[old] = "dropped"
    for name, (labels, props, analyzer, _consistent) in FULLTEXT_INDEXES.items():
        if name not in existing:
            action = "created"
        elif existing[name] != (set(labels), set(props), analyzer):
            action = "rebuilt"
        else:
            result[name] = "ok"
            log(f"  {name}: up to date")
            continue
        log(f"  {name}: {'would be ' if dry_run else ''}{action}"
            + (f" (was on {sorted(existing[name][0])}, analyzer {existing[name][2]})"
               if action == "rebuilt" else ""))
        if not dry_run:
            if action == "rebuilt":
                driver.execute_query(f"DROP INDEX {name} IF EXISTS", database_=database)
            driver.execute_query(create_statement(name), database_=database)
        result[name] = action
    return result
