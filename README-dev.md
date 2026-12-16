# Developer notes

How bdc-portal-db-loader is built and why. It records the decisions made so far (the
requirements are in [NOTES.md](NOTES.md)) and how each one is implemented. User-facing
usage is in [README.md](README.md). Update this file as decisions change.

## What it does

The loader sets up the BDC portal's two PostgreSQL 16 databases and loads harmonized release data
(BDC-HM JSON Lines files) into them:

- `bdc_dp_metadata`: schemas `catalog` and `access`. No participant-level data. The loads
  don't write to it; `process-02-refresh-catalog` (synthetic data only) fills the catalog.
- `bdc_dp_hm_index`: schema `hm`, the participant-level projection of BDC-HM,
  partitioned by release. This is where the loads write, and where `process-01` builds the
  search tables.

It runs in two ways, so the logic lives in a library and the CLI is a thin layer over it:

1. A CLI (Typer), most likely run on Windows.
2. Library calls from an Azure Function in a pipeline.

## Repository layout

```
db/sql/setup/          setup SQL, kept as delivered (see "db-setup")
  bootstrap.sql          roles and databases: reference for server.bootstrap()
  bootstrap-clean.sql    teardown: reference for server.clean()
  metadata.sql           bdc_dp_metadata schemas, run by db-setup
  hm_index.sql           bdc_dp_hm_index schema, run by db-setup
schema/bdchm.yaml      the LinkML model: class names match the data file names
data/release/<release>/<study>/harmonized/<prefix><Class><suffix>.jsonl   (sample releases; not in git, see data/release/.gitignore)
db/sql/*_event.sql, release_check_pass_all.sql   the SQL the event loads and load-checks port (reference)
db/sql/synthetic/      01-04: the SQL the process-* commands run (reference; tests compare)
docs/                  per-command guides (users) and developer notes
src/bdc_portal_db_loader/
  __init__.py          library API (see __all__): one function per command, the result types, ConnectionSettings, LoaderError
  cli.py               Typer commands; resolves options, environment variables and defaults
  settings.py          defaults, fixed database and role names, ConnectionSettings
  server.py            db-bootstrap and db-clean (Python versions of the bootstrap SQL)
  schema_setup.py      db-setup
  sources.py           finding release, study and class files; streaming records
  runlog.py            per-run log folders
  errors.py            LoaderError
  truncate.py          db-truncate
  loaders/
    common.py          release lock, release reset, batch insert with row-by-row fallback, failure logging
    participant.py     load-participant (Participant and Demography)
    event.py           what every hm.event load shares: EVENT_TAIL_SQL, load_events(), batching, results
    condition.py       load-condition: Condition SQL (HEAD_SQL)
    drug_exposure.py   load-drug-exposure: DrugExposure SQL (HEAD_SQL)
    measurement_observation.py  load-measurement-observation: MeasurementObservation SQL (HEAD_SQL)
    procedure.py       load-procedure: Procedure SQL (HEAD_SQL), from the model (no procedure_event.sql)
    term_closure.py    load-term-closure: hm.term_closure from a Monarch KG release (DuckDB)
    release_check.py   load-checks (development only): every release check recorded as passed
    load_all.py        load-all: the loads above, in order, stopping at the first failure; run_steps()
  process/             process-*: db/sql/synthetic 01-04 (see docs/processing-dev.md)
    common.py          settings, notices, result sets
    refresh_index.py   process-01-refresh-index
    refresh_index_fast.py  process-01-refresh-index-fast: the same results, SQL + Python
    refresh_catalog.py process-02-refresh-catalog
    verify_index.py    process-03-verify-index
    audit_index_age.py process-04-audit-index-age
    process_all.py     process-all, process-refresh (01-02), process-report (03-04)
tests/
  test_unit.py         no database needed
  test_database.py     against a real server; skipped when it can't be reached
```

## Decisions and how they are implemented

| Topic | Decision | Implementation |
|---|---|---|
| Setup SQL execution | No psql dependency (Windows, Azure Functions) | `server.py` ports bootstrap.sql and bootstrap-clean.sql to Python; db-setup runs the schema scripts through psycopg |
| db-bootstrap | Same as bootstrap.sql; safe to re-run | `server.bootstrap()`: same statements, same order; the `\gexec` conditions become Python checks |
| db-clean | Drop everything that can be dropped; a failed drop (e.g. a permission error) doesn't stop the rest | `server.clean()`: each step runs on its own and failures become warnings; also runs `DROP OWNED BY` in the maintenance database before each `DROP ROLE` |
| db-truncate | Empty every table, development only; as the owner role | `truncate.truncate_all()`: lists every top-level table outside the system schemas, checks `has_table_privilege(..., 'TRUNCATE')` in both databases before changing either, then one `TRUNCATE ... RESTART IDENTITY` per database (foreign keys between the listed tables are no obstacle). Default role `deploy_migrations` (acts as `bdc_dp_owner`); `rebuild_job` has no TRUNCATE privilege, so it is refused up front |
| db-setup | Must not fail if objects already exist | `schema_setup.make_rerunnable()` adds `IF NOT EXISTS` / `OR REPLACE` when it reads the scripts; the .sql files stay unchanged |
| Role passwords (dev) | Login roles get the same password as the postgres admin | `db-bootstrap` sets it on every login role; `--role-password` changes it, `--no-role-passwords` skips it (Entra on Azure) |
| Connection roles | postgres for admin work, otherwise the role the schema intends | bootstrap/clean: `postgres`; setup and truncate: `deploy_migrations` (acts as `bdc_dp_owner`, the tables' owner); loads and process-*: `rebuild_job` |
| Defaults | Command line, then environment, then built-in default; localhost:5431 | Typer `envvar=`; standard `PG*` variables where they fit, `BDC_*` for the rest (see README) |
| Release selection | A release is given as the path of its folder, absolute or relative to the current directory; the path's last segment is the release name | `--release PATH` (`BDC_RELEASE`), required; `sources.resolve_release()` returns a `Release(name, path)`: `os.path.abspath` (not `resolve()`, so a symbolic link keeps its own name), `~` expanded, surrounding spaces stripped; the name is checked against `hm.release_suffix`'s rule (1-31 of `[0-9A-Za-z._-]`, starting with a letter or digit) before anything runs. Every loader takes `release_dir` as its second argument. |
| Study selection | Load every study of the release | No `--study` option; studies load in folder-name order |
| File matching | `<prefix><Class><suffix>.jsonl`; .tsv/.yaml ignored | `sources.is_class_file()`: the stem is the class name, optionally preceded by a prefix ending in a non-alphanumeric character and optionally followed by a `--<tag>` suffix (`SYNTH-Observation` and V1's `SYNTH1-Observation--data` match Observation, `SYNTH-MeasurementObservation` doesn't) |
| Large files | Millions of records; memory must not grow with file size | Files are streamed line by line, one batch held at a time; consent-group ordering is a renumbering in SQL after the inserts. 1M records: about 50 MB peak memory, 35 s |
| Participant target | `hm.participant_ordinal` plus minimal `hm.participant_attribute` rows | See "load-participant" |
| Attribute ordinals | Must match participant_ordinal: look them up by participant ID | `INSERT ... SELECT ... JOIN hm.participant_ordinal ON participant_id` |
| Missing required values | Write "N/A" | A missing `id` becomes `N/A`; a missing consent group becomes `<study>.N/A` |
| Consent group placeholder | One placeholder per study, so group_range has one row per study | `<study>.N/A` (e.g. `ARIC.N/A`) |
| Ordinals | Start at 1 and run across all studies; they don't have to persist across loads | Assigned in Python: studies by name, then consent group, then file order; dense (a rejected record takes no ordinal) |
| Reload | load-participant starts the release over (all tables) | `hm.retire_release_partitions()` and then `hm.create_release_partitions()`, in the load's transaction |
| Later loads | Add to the release; rerunning a class replaces that class's rows | The event loads (Condition, DrugExposure, MeasurementObservation, Procedure) delete the release's rows of their class, then load; see "Event loads" |
| Atomicity | A load is all-or-nothing for the release, but rejected records don't roll it back | One transaction; each batch in a savepoint; a failed batch is retried row by row; rejected rows are logged and skipped |
| Concurrency | (Added) Two loads of one release must not mix | Transaction-scoped advisory lock per release; the second load fails at once |
| Abandoned sessions | (Added) A loader that ends abruptly must not leave its transaction and locks open on the server | `ConnectionSettings.connect()` sets `client_connection_check_interval` (5s; skipped where the server's platform doesn't support it, e.g. Windows) and `idle_in_transaction_session_timeout` (10min) on every connection, for that session only. Both are constants in `settings.py` |
| Data validation | None; log failing records | Raw lines are sent as text; SQL casts them to jsonb and to column types; whatever the database rejects (including lines that aren't JSON) is logged |
| Logs | Kept across runs; one folder per run; organized by schema | `logs/<UTC time>_<command>/<database>/<schema>/<table>.failed.jsonl`, plus `run.log` and `summary.json` |
| Term closure | Relations between the release's event concepts, from a pinned Monarch KG release | `load-term-closure`: the KG's DuckDB file is read in place from Python (PostgreSQL can't read it); see "load-term-closure" |
| Other classes | Stub commands now, implemented later | `load-person`, `load-visit`, `load-observation`, `load-sdoh-observation`; same options as load-participant; exit code 2 |
| catalog schema | Deferred for real releases | No load writes to `bdc_dp_metadata`. For synthetic data, `process-02-refresh-catalog` fills `catalog.release` (status `loading`), `study`, `term`, `term_closure` and `term_availability` |
| Locked-down environment | No tables may be created except the ones the schema scripts define; temporary tables are allowed | The loaders create no tables. Release partitions are created only through `hm.create_release_partitions()`, which is part of the schema; creating partitions this way is confirmed to be allowed. Nothing uses temporary tables yet: the `TEMPORARY` grant for `rebuild_job` is being added upstream (see "Open items") |
| Logic placement | As much as possible in SQL, formatted for review; Python-only logic listed in each module's docstring | See "SQL first" below |
| Driver | psycopg 3, binary build | Works on Windows and in Azure Functions; no system libpq needed |

## SQL first

Decided after the first version: **logic goes in SQL wherever possible, so it can be
reviewed as SQL.** Python does what SQL can't: reading files, batching, transactions,
retries, logging. Conventions for every module that talks to the database:

- Each statement is a module-level constant (`INSERT_PARTICIPANTS`, `RELEASE_CONTENTS`, ...),
  in an `# SQL` section at the top of the module, formatted as you would format a .sql file,
  with comments on anything that isn't obvious.
- Parameters are named (`%(release)s`), and the parameters a module uses are listed above
  its statements. Parameters used in expressions are cast (`%(study)s::text`), because
  psycopg sends strings with an unknown type.
- Python code below the `# Python` marker only runs the statements and handles their results.
- The module docstring has a **"Logic done in Python, not in SQL"** section listing every
  decision Python makes that affects the data (file order, batching, which rows are sent to
  which statement, row-count checks). These are the places to review in the Python code.
- Records go to the database as raw JSON text (`text[]` parameters). The SQL does the
  `::jsonb` cast and the field mapping, so a reviewer finds the whole mapping in one place
  and Python never parses or reinterprets the data.

Example (`loaders/participant.py`): the column mapping, "N/A" values, consent groups,
ordinals and consent-group ordering are all SQL.

## Databases, roles and connections

The names are fixed by the SQL and kept in `settings.py`:

- Databases: `bdc_dp_metadata`, `bdc_dp_hm_index`. hm_index.sql names the latter in a grant.
- `bdc_dp_owner` owns every object. Nobody logs in as it. `deploy_migrations` has a per-database
  setting `role = bdc_dp_owner`, and the scripts start with `SET ROLE bdc_dp_owner`.
- `rebuild_job` writes `hm`, and may execute `hm.create_release_partitions` and
  `hm.retire_release_partitions` (`SECURITY DEFINER`, owned by `bdc_dp_owner`). It cannot
  `ANALYZE`, create temporary tables, or execute other `hm` functions such as `hm.release_suffix`.
  These limits shaped parts of the loader (see "Reporting what a reload drops").

`ConnectionSettings` carries host, port, user and password. Other libpq variables
(`PGSSLMODE` etc.) still apply, which matters on Azure. The library never reads the
environment itself; the CLI and the Azure Function supply the values.

## db-bootstrap and db-clean (`server.py`)

- Both connect to `postgres` with autocommit, because `CREATE/DROP DATABASE` can't run inside a transaction.
- Both refuse to run on servers older than PG 16: the membership options `INHERIT`/`SET` are new in 16.
- Statement order and conditions follow bootstrap.sql. **When bootstrap.sql or
  bootstrap-clean.sql changes, update `server.py` to match**: nothing checks this automatically.
- Passwords are added with `psycopg.sql.Literal`, because utility statements can't take bind
  parameters. They are never logged.
- `clean(drop_login_roles=False)` (`--keep-login-roles`) matches bootstrap-clean.sql's
  `drop_login_roles=false`: it drops only the databases and `bdc_dp_owner`.
- The module is called `server`, not `bootstrap`, because the package exports a
  `bootstrap` function; a module with the same name would be hidden by it.

## db-setup (`schema_setup.py`)

- Runs metadata.sql in `bdc_dp_metadata`, then hm_index.sql in `bdc_dp_hm_index`. Each runs in one transaction.
- The script is sent with no parameters, which makes psycopg use the simple query protocol.
  That allows many statements in one call and leaves the `%` in `format('%I')` alone.
- `make_rerunnable()` rewrites only statements that start at column 0:
  `CREATE SCHEMA/TABLE/[UNIQUE] INDEX` get `IF NOT EXISTS`, and `CREATE FUNCTION/VIEW`
  become `CREATE OR REPLACE`. The `CREATE TABLE` inside `hm.create_release_partitions`'s
  body is indented, so it is left alone. Any other top-level `CREATE` (e.g. a future
  `CREATE TYPE`) raises `LoaderError`, so the problem shows up immediately rather than on the second run.
- Grants, `COMMENT ON` and `ALTER DEFAULT PRIVILEGES` can be re-run as they are.
- **Limitation:** existing tables are not altered. A column added to a script reaches an
  existing database only after `db-clean` and a fresh setup. Migrations are out of scope for now.
- The SQL folder defaults to `db/sql/setup` relative to the working directory
  (`--sql-dir`, `BDC_SQL_DIR`). An Azure deployment has to ship those files and point to them.

## Release files (`sources.py`)

- `<release folder>/<study>/harmonized/`, the release folder given as a path
  (`resolve_release()`; its name is the release). A study without that folder, or without a
  file for the class, is skipped with a warning. `provenance.json` and `.tsv` files are ignored.
- Guards against the wrong folder: load-participant raises `LoaderError` before its run
  starts when the folder has no Participant files at all, because it drops the release
  first (pointing at the folder above a release, or at a same-named empty folder, would
  otherwise wipe the release). An event load with no files for its class only warns: a
  release may lack a class, and replacing its rows with none is then correct.
- Several files for one class in a study are all loaded, in file-name order.
- Files are JSON Lines, and `.json` files are read the same way. A single JSON document or
  array would need a streaming parser (e.g. ijson); none of the data uses one.
- `read_lines()` yields one `SourceLine` (line number and text) per non-blank line. It doesn't
  parse anything: the SQL casts the text to jsonb, and a line that isn't JSON is rejected
  and logged like any other bad record.

## load-participant (`loaders/participant.py`)

Reads each study's Participant files, then its Demography files (BDC-HM class `Demography`),
in the same transaction. Demography lines that name no participant of their study, or aren't
JSON, are rejected and logged to `participant_attribute.failed.jsonl` with `"class": "Demography"`.
A study without a Demography file is skipped with a warning (V2 has none).

### Mapping

| Column | Source |
|---|---|
| `participant_ordinal.release` | release folder name |
| `participant_ordinal.ordinal` | highest ordinal so far + position in the batch; then renumbered into consent-group order |
| `participant_ordinal.participant_id` | `id`; `N/A` when missing; NULL (rejected) when the line is JSON but not an object |
| `participant_ordinal.research_study_id` | study folder name |
| `participant_ordinal.consent_group` | first entry of `consents` (a string or an object's `id`); else `<study>.N/A` |
| `participant_attribute.ordinal` | looked up by participant ID in `participant_ordinal` |
| `participant_attribute.age_at_index_days` | `age_at_index`, cast by the database |
| `participant_attribute.sex/ethnicity` | Demography `sex`/`ethnicity` of the participant named by `associated_participant` (same study), stored as given; NULL with no Demography record, or when the participant's records disagree |
| `participant_attribute.race` | union of the participant's Demography `race` values (a list or one value), sorted, no duplicates |
| `participant_attribute.baseline_*` | NULL |
| `group_range` | one row per consent group: min/max ordinal, `min(research_study_id)` |

All of this mapping is in the SQL constants at the top of the module. The sample releases
have no `consents` or `age_at_index`, so every participant gets `<study>.N/A` and no index
age. The code for them is in place for when the data has them.

A missing `id` becomes `N/A` as the requirements say. A second participant without an
`id` then breaks the `(release, participant_id)` unique key and is logged as rejected.

### Steps, in one transaction

1. `lock_release()`: `pg_try_advisory_xact_lock(hashtextextended('bdc_portal_db_loader:release:<release>', 0))`.
   If another load of the release holds the lock, this load fails at once.
2. `reset_release()`: report what the release holds, then `hm.retire_release_partitions()`
   and `hm.create_release_partitions()`. This drops the release from **all** eight
   partitioned `hm` tables, because ordinals are renumbered and anything that refers to
   them is invalid. `hm.release_check` isn't partitioned and is never touched.
3. For each study (by name), stream its files' lines in batches (`--batch-size`, default 1000;
   a batch never spans two studies):
   1. `INSERT_PARTICIPANTS`: the batch's lines -> `participant_ordinal`, with ordinals continuing
      from the release's highest (`max(ordinal) + position`).
   2. `INSERT_ATTRIBUTES`: the lines whose participant was inserted -> `participant_attribute`,
      with the ordinal looked up by participant ID.
4. `ORDER_BY_CONSENT_GROUP` + `RESTORE_ORDINAL_SIGN`: renumber each study, within its own
   (contiguous) range, into consent-group order (`COLLATE "C"`), keeping file order within a
   group. Both tables move together. New ordinals are written negated first and then flipped,
   because a unique key is checked row by row and renumbering in place could collide. Only rows
   whose ordinal changes are touched, so with one group per study (today's data) nothing is.
5. `INSERT_GROUP_RANGES`: one `group_range` row per consent group.
6. `MERGE_DEMOGRAPHY`, per study in batches: the Demography lines' sex, ethnicity and race
   into the participants' attribute rows (several records per participant: race is the
   union; sex and ethnicity are NULL when the records disagree, held as a marker until
   `RESOLVE_DEMOGRAPHY_CONFLICTS`, so the marker is never committed).
7. `STUDY_SUMMARY`: counts and ordinal ranges per study. Commit, then write `summary.json`.

If anything other than a rejected record goes wrong (lost connection, cancelled statement,
bug), the whole transaction rolls back and the release is left as it was before the load.

### Batches and rejected records (`loaders/common.py: insert_with_fallback`)

- Each batch is one `INSERT ... SELECT FROM unnest(array params)` statement, inside a savepoint.
- If the batch fails, it rolls back to the savepoint and every row is retried alone in its own
  savepoint. The rows the database rejects go to `<table>.failed.jsonl` with the error, the
  SQLSTATE, the file, the line and the original record.
- `OperationalError` and `InterfaceError` are re-raised, never treated as rejected records.
- Ordinals stay dense without any Python state: every insert, batch or single row, continues
  from `max(ordinal)` in the table, so a rejected line takes no ordinal.
- The attribute insert expects one row per participant. If the join finds fewer, it raises,
  and the batch is retried row by row, so the missing participant gets logged.
- Lines go to the database as raw text and are cast in SQL (`::jsonb`, `::integer`). This is
  how "no validation" is implemented: the database decides, and the loader logs what it rejects,
  with the line's text, file, line number, error and SQLSTATE (e.g. 23505 duplicate ID,
  22P02 not JSON, 23502 not a JSON object).

### Reporting what a reload drops

Before dropping, the loader logs (as a WARNING) and returns which tables held rows for the
release. `count(*)` would be slow on large partitions, so it reports the planner's
`reltuples` estimate if there is one, otherwise just "has rows" (`EXISTS`). `rebuild_job`
can't `ANALYZE`, so fresh partitions usually have no estimate until autovacuum runs.

### Memory and performance

- Memory: one batch of lines. A 1M-record, 130 MB file peaked at about 50 MB and took 35 s.
- Each file is read once. JSON is parsed by the server, twice per line (participants, then
  attributes). Reordering by consent group costs nothing unless a study has several groups;
  then it rewrites that study's rows that move, twice (negate, then flip).
- Each batch is a subtransaction. A release with millions of rows uses thousands of them in
  one transaction. PostgreSQL handles this, but more than 64 subtransactions in a single
  transaction overflow its per-session cache, which can slow down queries running on the server
  at the same time. Committing each batch would avoid that, at the cost of all-or-nothing loading.
- Possible speedup: `COPY` into the partition instead of `INSERT ... unnest`, with the same
  fallback on failure. It isn't needed at current volumes.

## Event loads: load-condition, load-drug-exposure, load-measurement-observation, load-procedure (`loaders/event.py`)

Full details: [docs/condition-loading-dev.md](docs/condition-loading-dev.md) (the shared
machinery, with Condition as the example),
[docs/drug-exposure-loading-dev.md](docs/drug-exposure-loading-dev.md) and
[docs/measurement-observation-loading-dev.md](docs/measurement-observation-loading-dev.md) and
[docs/procedure-loading-dev.md](docs/procedure-loading-dev.md).
For users: [docs/condition-loading.md](docs/condition-loading.md),
[docs/drug-exposure-loading.md](docs/drug-exposure-loading.md),
[docs/measurement-observation-loading.md](docs/measurement-observation-loading.md),
[docs/procedure-loading.md](docs/procedure-loading.md). load-procedure has no SQL file to port:
its mapping comes from the model (see its developer notes).

Each ports a `db/sql/<class>_event.sql` file (which reads a `json_object` table) to the
streaming loader: same columns, same checks in the same order, same messages. Each class
module has an `EventClass` whose `HEAD_SQL` reads, checks and maps the class's fields;
`event.py`'s `EVENT_TAIL_SQL` completes it into one statement per batch that handles copies
of an id, inserts into `hm.event`, and returns one row per line saying what happened to
it. Python (`load_events()`) logs and counts those rows. Each module's docstring has its
column mapping.

Differences from the SQL files, all from reading files in batches instead of a whole table:

| `<class>_event.sql` | the event loads |
|---|---|
| Copies of an id are compared as whole JSON objects | Compared on the columns written: copies that differ only in fields not loaded (e.g. `condition_severity`, `route_concept`, `method_type`) count as identical |
| Differing copies: all skipped | The same, but an earlier copy already written in an earlier batch is deleted again when a differing copy arrives (logged as `removed`). The id is remembered (`%(conflicted)s`), so later copies are skipped too. |
| Records counted only | Each skipped record is also logged to `hm/event.failed.jsonl` with its file, line and reason |
| A line that isn't JSON can't occur | Rejected by the database and logged (the batch is retried line by line) |
| A record that is not an object can't occur; ids come from the table | Skipped as `with no id` (also when `id` is missing or blank) |
| Creates the release's partitions | Not needed: it stops unless load-participant has run, which creates them |

Identical copies keep the first file's name: studies and files are read in name order.

## load-term-closure (`loaders/term_closure.py`)

Full details: [docs/term-closure-loading-dev.md](docs/term-closure-loading-dev.md); for users:
[docs/term-closure-loading.md](docs/term-closure-loading.md).

Reads the release's concepts from `hm.event`, finds the pairs of them that the Monarch KG's closure
relates (DuckDB, over HTTPS or from a local file), and replaces the release's `hm.term_closure` rows
with those pairs plus a self row per concept. Only event concepts are used, so process-01's terms
stay the release's own; pairs across classes are dropped, because process-01 refuses a term that
spans classes. The default KG is a dated release (`DEFAULT_KG`), changed by a commit.

## load-checks (`loaders/release_check.py`) — development only

Ports `db/sql/release_check_pass_all.sql`: one `INSERT ... ON CONFLICT DO UPDATE` writes a
`hm.release_check` row per check (`CHECK_NAMES`, the table's `check_name` constraint in its
order), with `expected = actual = 0`, `passed = true`, `checked_at = now()`. Nothing is
verified; the point is to let the search API serve a development release.

| | release_check_pass_all.sql | load-checks |
|---|---|---|
| Release | `SET parse.release` | `--release PATH`, the release's folder, like the loads (its name is the release; the folder must exist) |
| Check names | literal in the SQL | `CHECK_NAMES`, passed as `%(checks)s`; `test_load_checks` compares it with the constraint in the database |
| Concurrency | none | takes the release lock, like the loads |
| Empty release | not checked | warns if `hm.participant_ordinal` has no rows for it, and records the checks anyway |
| Output | `NOTICE` with the count | which checks were written and which replaced a row (`RETURNING xmax <> 0`), in `summary.json` with `"verified": false` |
| Confirmation | none | the CLI asks unless `--yes`, as `db-clean` does; the library function doesn't ask |

Why the guard: `hm.release_check` isn't partitioned, so retiring or reloading a release
keeps its rows, and `rebuild_job` has no DELETE on it (hm_index.sql). Rows recorded by
mistake can only be removed by `bdc_dp_owner` or an admin. Re-running the command is
harmless: it rewrites the same rows.

The real checks (counting participants, NULL statuses, unmapped relationships, demography
conflicts, baseline coverage, unit and value checks, public facets, the overview row) are
not implemented; they depend on the derived tables' build step (see Open items).

## load-all (`loaders/load_all.py`)

Runs `load_participants()`, then `load_events()` for each of `EVENT_STEPS` (Condition,
DrugExposure, MeasurementObservation, Procedure), then `load_term_closure()` unless `kg=None`, then
`record_checks_passed()` unless `include_checks=False`. `STEPS` lists the command names in order.

- Order: participants first, because it starts the release over and the others look up
  ordinals; the term closure after the event loads, because it reads their concepts; checks last,
  after the data they would describe. The event loads don't depend on each other.
- Transactions: none of its own. Each step commits as when run alone, so a failure leaves
  the earlier steps committed. One transaction around everything would need each loader to
  take a connection from outside; not done, since rerunning load-all already repairs a
  partial load (load-participant drops the release first).
- Failure: any exception from a step (`LoaderError`, a database error) is caught, recorded in
  the step's `StepResult` (`ok=False`, `error`), and stops the loop; the remaining steps go
  in `not_run`. `load_all()` itself raises only for a bad argument or a missing release
  (`resolve_release()` runs before anything). The CLI turns a failed result into exit code 1.
  `KeyboardInterrupt` isn't caught.
- Confirmation: the CLI asks once, up front, before any step runs (unless `--yes` or
  `--skip-checks`), so an answer of no changes nothing. The library doesn't ask.
- Logs: load-all opens its own `RunLog` and passes its folder as each step's `log_dir`, so
  the steps' run folders nest inside it. Its `run.log` gets every step's records too (its
  handler stays attached while the steps add and remove their own).
- Tests: `test_load_all` runs all steps on a small release (one DrugExposure skipped,
  which doesn't stop it), checks the step summaries, the nested folders and `summary.json`,
  runs it with `include_checks=False`, and makes the first step fail on the release lock to
  check that the rest don't run and nothing changes.

## Processing: process-* (`process/`)

Runs `db/sql/synthetic`'s four files with the same results, embedding their SQL (tests
compare the embedded SQL with the files, and run the files and the commands and compare
what they write). Two intended differences: no command reads the files' raw-records table
(`dp_data`): 01 leaves out its optional study-label lookup, and 04 reads the release's
Participant files. The commands are independent: process-02 reads its input from
`bdc_dp_hm_index` instead of 01's session handoff, and checks that 01 has run and still
matches. `process-01-refresh-index-fast` computes 01's results in Python and SQL in seconds
(the file's PL/pgSQL takes tens of minutes on V2); the core fingerprint is streamed, because
building it as the file does takes almost 900 MB of server memory on V2.
`process-refresh` (01-02), `process-report` (03-04) and `process-all` run them in order.
Full details: [docs/processing-dev.md](docs/processing-dev.md).

## Logs (`runlog.py`)

```
<log dir>/<UTC time>_<command>/
  run.log                                   every record logged under "bdc_portal_db_loader" during the run
  summary.json                              the command's result (to_dict())
  <database>/<schema>/<table>.failed.jsonl  records the database rejected
```

- Folder names contain no colons, so they work on Windows. Every run gets a new folder and nothing is deleted.
- `RunLog` attaches a file handler to the package logger for the duration of the run.
  The CLI adds a stderr handler (`-v` adds debug output). An Azure Function can add its own
  handlers or rely on propagation to its host.
- All commands write a run folder, not only the loads.

## Configuration

See the table in README.md. Conventions:

- Standard libpq variables where their meaning fits: `PGHOST`, `PGPORT`, and `PGPASSWORD`
  as a fallback password.
- `PGUSER` is **not** used. Each command group defaults to a different role, and a single
  `PGUSER` would quietly make every command connect as the same user.
- Everything else starts with `BDC_`.
- The default password `postgres` is for development only.

## Tests

```sh
uv run pytest
```

- `test_unit.py`: file matching, release paths and names, line streaming, re-runnable SQL
  (checked against the real scripts), command names, the process commands' SQL against
  `db/sql/synthetic` (with the two intended differences), and that the package never names
  the raw-records table.
- `test_database.py`: runs only if it can connect as `postgres` to `PGHOST:PGPORT`
  (default localhost:5431). It starts with `clean()` and runs bootstrap and setup twice each,
  to check they can be re-run. **It leaves the databases as they are afterwards** so you can
  inspect them; the next run drops everything. Most tests build small releases in a
  temporary folder; the ones that need the sample releases in `data/release` (not in git)
  are skipped when they aren't there (`needs_v1`, `RELEASES`).
  - Loads: the sample releases twice each; `TEST-BAD` (rejected records of every kind,
    consent groups, Demography); the release lock; a release folder without Participant
    files changing nothing.
  - Event loads: `test_load_condition` (every skip reason, identical and differing copies
    within and across batches), `test_load_drug_exposure` (an id shared with a Condition,
    reruns replacing only their class), `test_load_measurement_observation` (value columns),
    `test_load_procedure`.
  - `test_load_term_closure`, `test_load_checks`, `test_load_all`, `test_truncate` (both roles).
  - `test_connections_limit_abandoned_sessions`: the session settings `connect()` makes.
  - Processing: the commands against the SQL files on V1 (every row and the handoff);
    `test_refresh_index_fast_matches_the_sql_file` on generated releases reaching every
    branch; refusals; independence and order of the steps; `process-refresh` and
    `process-report`; the streamed core fingerprint against the file's query.
- The 1M-record memory check was done once by hand and isn't part of the test suite.

## Adding a load command

For another `hm.event` class, follow "Extending to other event classes" in
docs/condition-loading-dev.md instead: it only needs a `HEAD_SQL` and an `EventClass`.

1. Add `loaders/<class>.py` with a function shaped like `load_participants()`: settings,
   release folder, log dir, batch size; returns a result with `to_dict()`.
2. Inside one transaction:
   - Take `lock_release()`.
   - **Don't** call `reset_release()`; only load-participant starts a release over.
   - Fail with `LoaderError` if the release has no participants (ordinals are looked up by participant ID).
   - Delete this class's existing rows for the release (e.g. `DELETE FROM hm.event WHERE
     release = %s AND source_class = 'Condition'`). That is the agreed rerun behavior: replace the class's rows.
   - Stream lines with `find_class_files()` and `read_lines()`, and insert with `insert_with_fallback()`.
3. Follow "SQL first": send raw lines, do the mapping in SQL constants, and look up ordinals by
   joining `hm.participant_ordinal` on `participant_id`, as `INSERT_ATTRIBUTES` does. List the
   module's Python-only logic in its docstring.
4. In `cli.py`, remove the class from `NOT_IMPLEMENTED_CLASSES` and add a command with the
   same options as `load-participant`. Export the function from `__init__.py`.
5. Tables built from several classes (`term_member`, `public_summary`, `term_closure`,
   `study_baseline`, `release_check`) aren't per-class loads. `term_closure` has its own step,
   `load-term-closure`; the others still need one.

## Later: pure-SQL versions for pgAdmin

Not planned yet; this records what's feasible.

- **db-bootstrap / db-clean.** bootstrap.sql and bootstrap-clean.sql already exist but use psql
  meta-commands (`\gexec`, `\if`, `\connect`). They run in pgAdmin's **PSQL Tool**, not its
  Query Tool. A Query Tool version would use `DO` blocks for the conditional parts, but
  `CREATE/DROP DATABASE` can't run inside `DO` or a transaction, so those statements would be
  separate lines that the user runs one by one (or runs with errors ignored).
- **db-setup.** metadata.sql and hm_index.sql run as they are in the Query Tool, connected to
  the right database. The `make_rerunnable()` rewrite could also be saved as a file for re-runs.
- **Loads.** These are feasible because the mapping is SQL: the statements take raw lines as
  `text[]`. A pgAdmin version needs the lines in a table first:
  1. A **temporary** staging table, e.g. `participant_line (study, file, line_number, text)`.
     The environment allows no other tables, so no staging schema. The role running the script
     needs `TEMPORARY` on `bdc_dp_hm_index`, which `rebuild_job` doesn't have today.
  2. Fill it with psql `\copy` in the **same session**, e.g. in pgAdmin's PSQL Tool. It reads
     a file on the client, so it works with Azure. A temporary table is visible only to its own
     session, so pgAdmin's Import dialog, which runs in a separate process, can't fill it.
     A JSON line contains quotes and backslashes, so it has to be imported in a format that
     takes the whole line as one value, e.g. CSV with quote and delimiter characters that never
     appear in the data.
  3. One script: the same statements as the loader, reading `FROM participant_line`
     instead of `unnest(%(lines)s)`, ordered by study, file and line.
  The difference is error handling: plain SQL can't skip rejected rows the way the savepoint
  fallback does. The script would either stop at the first bad row, or rely on a PL/pgSQL loop
  with per-row exception handling. That loop could be a `DO` block, or a function in the setup
  that both paths use.
- The way to get there: keep each load's SQL independent of where its lines come from (a
  `source` CTE at the top of each statement, as now), so the loader and a pgAdmin script can
  share everything below that CTE. If this becomes a priority, the statements could move into
  .sql files that both paths load.

## Open items

- Real consent groups. Today every study gets a `<study>.N/A` placeholder, and `consents` is never present in the data.
- Writing to `catalog.release` / `catalog.study` in `bdc_dp_metadata` for real releases
  (process-02 does it only for synthetic data). `hm.retire_release_partitions`'s comment
  expects the release to be marked retired there first.
- Loaders for the other classes (Person, Visit, Observation, SdohObservation: no
  `<class>_event.sql` for them in db/sql yet), and the build step for the derived `hm` tables.
- The real release checks behind `hm.release_check` (load-checks only records them as passed, for development).
- Schema migrations: db-setup creates objects but doesn't alter existing ones.
- Packaging the SQL files for Azure, or reading them from a configured location.
- `server.py` must be kept in step with bootstrap.sql and bootstrap-clean.sql by hand.
- Temporary tables for loading: `rebuild_job` has no `TEMPORARY` privilege on `bdc_dp_hm_index`
  yet. bootstrap.sql revokes it from PUBLIC, and hm_index.sql grants it only to `api_counting`.
  The grant is being added to the upstream schemas, and the copies in `db/sql/setup` will be
  updated from there. Once it lands, consider staging raw lines in a temporary table (filled
  with `COPY`) and running the loads as SQL over it:
  - Ordinals in consent-group order in one `row_number()`, with no renumbering step.
  - Lines that aren't JSON found up front with `pg_input_is_valid(text, 'jsonb')` (PG 16).
  - The same SQL reused by a pgAdmin PSQL Tool script.
  Other rejections (e.g. duplicate IDs) would still go through the row-by-row fallback.
