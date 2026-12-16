# Term closure loading: developer notes

How `load-term-closure` is built. User-facing behavior is in
[term-closure-loading.md](term-closure-loading.md); the project-wide design is in
[README-dev.md](../README-dev.md).

It isn't an event load: it reads no release files, doesn't use `loaders/event.py`, and writes
`hm.term_closure` rather than `hm.event`. It shares only the release lock, the run log and
`resolve_release()` with the other loads.

Another branch solved the same problem differently; what it has that this doesn't, and open questions, are
in [term-closure-branch-comparison.md](term-closure-branch-comparison.md).

## Where things are

| What | Where |
|---|---|
| Everything specific to it: SQL, KG query, class filter, `load_term_closure()`, `TermClosureResult`, `DEFAULT_KG` | `src/bdc_portal_db_loader/loaders/term_closure.py` |
| CLI command, and the `--kg` option shared with load-all | `src/bdc_portal_db_loader/cli.py`: `load_term_closure_command`, `Kg` |
| load-all step | `src/bdc_portal_db_loader/loaders/load_all.py`: `TERM_CLOSURE_STEP`, after `EVENT_STEPS`, before the checks; left out with `kg=None` |
| Library export | `bdc_portal_db_loader.load_term_closure`, `TermClosureResult` |
| Dependency | `duckdb` (pyproject.toml) |
| Table | `hm.term_closure` in `db/sql/setup/hm_index.sql`, primary key `(release, ancestor, descendant)` |
| Tests | `tests/test_unit.py`: `test_kg_pairs_*`, `test_pairs_across_classes_are_left_out`, `test_load_all_runs_the_term_closure_before_the_checks`; `tests/test_database.py`: `test_load_term_closure`, `test_load_all` |

## Steps, in one transaction

1. `lock_release()`, as the other loads.
2. `EVENT_CONCEPTS`: the release's distinct concepts, except NULL and `N/A`, each with the sorted
   `source_class` values it is recorded under. None: a warning, and the load goes on.
3. `kg_pairs()`: the KG's pairs between those concepts (DuckDB, see below).
4. `same_class_pairs()`: split them into kept and dropped. Each dropped pair is a warning.
5. `DELETE_CLOSURE`, then `COPY_CLOSURE` of the kept pairs plus a self row per concept, sorted.
6. Commit, then `summary.json`.

The KG is read inside the PostgreSQL transaction, so the release lock is held meanwhile.
That keeps the events from changing between steps 2 and 5. Nothing is deleted until the KG has been read.

It doesn't check that the release has participants, as the event loads do: without events there are
no concepts, and an empty closure is correct.

## The KG query

`kg_pairs(kg, concepts)` opens an in-memory DuckDB database, attaches the KG read-only as `kg`
(a URL through `httpfs`, or a path), puts the concepts in a temporary table, and joins it twice to
`kg.closure (subject_id, predicate_id, object_id)`. `subject_id` is the descendant and
`object_id` the ancestor.

- Monarch builds `closure` with relation-graph over `rdfs:subClassOf`, part of (`BFO:0000050`) and
  has phenotype affecting (`UPHENO:0000001`). It is already transitive, so there is no recursion
  here. All its predicates are used; the query doesn't filter on `predicate_id`.
- Prefixes are compared upper-cased (`key()` in Python, `_KEY` in SQL: **keep the two the
  same**), because sources differ in prefix case. The local part is compared as it is. Two
  concepts that differ only in prefix case are a `LoaderError`: they would be one concept to the KG.
- The KG's own self rows are excluded; the load writes its own, for concepts the KG lacks too.
- `ATTACH` takes no bound parameters, so the path is quoted by hand (`'` doubled).

## Decisions

| Topic | Decision | Why |
|---|---|---|
| Which concepts | Only concepts with events in the release, on both sides of a pair | process-01 makes a term of every ancestor in `hm.term_closure` that has an observed descendant. All of Monarch's ancestors would add terms nobody recorded, past `--max-terms`, and process-01 publishes a row for every pair of terms |
| Pairs across classes | Dropped and logged | process-01 refuses a term whose events span classes (`catalog.term` holds one class per term). A concept recorded under two classes is in no pair; process-01 refuses the release because of that concept anyway |
| KG version | A dated URL in `DEFAULT_KG`, changed by a commit | a new KG can change search results; a "latest" URL would make loads unrepeatable |
| Where the KG is read | In Python with DuckDB, in place | the KG is a DuckDB file; PostgreSQL can't read it, and a staging table isn't allowed (README-dev.md, "Locked-down environment"). This is an exception to "SQL first" |
| Self rows | Written here as well as by process-01 | the closure is complete on its own. process-01's are `ON CONFLICT DO NOTHING` |
| Reload | Replace all of the release's rows | same rule as the other loads |

## How processing uses it

- **process-01** (file and fast version) adds missing self rows and keeps the others. It builds
  `hm.term_member` by joining events to the closure on `descendant`, so each event counts for its
  concept and every ancestor. That applies to every status rule: an `ABSENT` record of a specific
  concept also makes the participant `absent` for its ancestors, even when another event makes them
  `present` for the same ancestor. The published counts use only the `present` rule.
- **process-02** copies the closure rows between the release's terms into `catalog.term_closure`.

Two limits to know about:

- **process-02 doesn't notice a closure that changed after process-01.** It compares the set of
  terms, which stays the same because pairs only relate existing terms, and the core fingerprint
  doesn't cover `hm.term_closure`. Run process-01 again after `load-term-closure`.
- **`catalog.term_closure` only grows.** process-02 inserts with `ON CONFLICT DO NOTHING` and
  deletes nothing, as `02_refresh_catalog.sql` does. If a new KG (or release data) drops a pair, the
  old row stays in the catalog, while `hm.term_closure` no longer has it. For a development
  database, `db-truncate` and a fresh load clear it.

## Errors

A KG that can't be attached is a `LoaderError`. Other DuckDB errors are not: `INSTALL httpfs`
without network access, and a file without a `closure` table, raise `duckdb.Error`. The CLI's
`_run()` turns only `LoaderError` and `psycopg.Error` into a message, so run alone the command shows
a traceback for those; in load-all, `run_steps()` catches them and reports the step as failed.
The transaction rolls back in every case.

## Changing the KG release

1. Update the date in `DEFAULT_KG`, and wherever the docs name it (`grep -rn 2026-12-02`).
2. Run `load-term-closure` on the sample releases and compare `pairs`, `related` and
   `dropped_across_classes` in `summary.json` with the previous run's (table in
   [term-closure-loading.md](term-closure-loading.md#checking-the-result)).
3. Run `process-refresh` for the releases that should use it.

## Tests

None of them use the network: they build small DuckDB files with a `closure` table (`_kg()`).

- `test_kg_pairs_keep_concept_pairs_only`: ancestors that aren't concepts and the KG's self rows are
  left out, prefixes match in any case and keep their spelling, no concepts gives no pairs.
- `test_kg_pairs_errors`: prefix-case clash, and a KG that can't be opened.
- `test_pairs_across_classes_are_left_out`: including a concept recorded under two classes.
- `test_load_term_closure` (database): the exact rows and counts for a small release, a dropped
  pair, a concept the KG lacks, and a rerun that replaces instead of adding.
- `test_load_all` expects seven steps. `test_database.py` wraps `load_all()` so every test uses a local KG
  with an empty closure.

Not covered: the real KG, `httpfs`, and process-01 and 02 on a closure with pairs (the tests that
run them use the empty KG, so they see self rows only).
