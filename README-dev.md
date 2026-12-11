# Developer notes

How bdc-portal-db-loader is built and why. It records the decisions made so far (the
requirements are in [NOTES.md](NOTES.md)) and how each one is implemented. User-facing
usage is in [README.md](README.md). Update this file as decisions change.

## What it does

The loader sets up the BDC portal's two PostgreSQL 16 databases and loads harmonized release data
(BDC-HM JSON Lines files) into them:

- `bdc_dp_metadata`: schemas `catalog` and `access`. No participant-level data. The
  loader creates it, but no load writes to it yet.
- `bdc_dp_hm_index`: schema `hm`, the participant-level projection of BDC-HM,
  partitioned by release. This is where the loads write.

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
data/release/<release>/<study>/harmonized/<prefix><Class>.jsonl
src/bdc_portal_db_loader/
  __init__.py          library API: bootstrap, clean, setup, load_participants, ConnectionSettings, LoaderError
  cli.py               Typer commands; resolves options, environment variables and defaults
  settings.py          defaults, fixed database and role names, ConnectionSettings
  server.py            db-bootstrap and db-clean (Python versions of the bootstrap SQL)
  schema_setup.py      db-setup
  sources.py           finding release, study and class files; streaming records
  runlog.py            per-run log folders
  errors.py            LoaderError
  loaders/
    common.py          release lock, release reset, batch insert with row-by-row fallback
    participant.py     load-participant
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
| db-setup | Must not fail if objects already exist | `schema_setup.make_rerunnable()` adds `IF NOT EXISTS` / `OR REPLACE` when it reads the scripts; the .sql files stay unchanged |
| Role passwords (dev) | Login roles get the same password as the postgres admin | `db-bootstrap` sets it on every login role; `--role-password` changes it, `--no-role-passwords` skips it (Entra on Azure) |
| Connection roles | postgres for admin work, otherwise the role the schema intends | bootstrap/clean: `postgres`; setup: `deploy_migrations` (acts as `bdc_dp_owner`); loads: `rebuild_job` |
| Defaults | Command line, then environment, then built-in default; localhost:5431 | Typer `envvar=`; standard `PG*` variables where they fit, `BDC_*` for the rest (see README) |
| Release selection | `--release` is needed only when there is more than one release | `sources.resolve_release()` |
| Study selection | Load every study of the release | No `--study` option; studies load in folder-name order |
| File matching | `<prefix><Class>.jsonl`; .tsv ignored | `sources.is_class_file()`: the stem equals the class name, or ends with it after a non-alphanumeric character (`SYNTH-Observation` matches Observation, `SYNTH-MeasurementObservation` doesn't) |
| Large files | Millions of records; memory must not grow with file size | Files are streamed line by line, one batch held at a time; consent-group ordering is a renumbering in SQL after the inserts. 1M records: about 50 MB peak memory, 35 s |
| Participant target | `hm.participant_ordinal` plus minimal `hm.participant_attribute` rows | See "load-participant" |
| Attribute ordinals | Must match participant_ordinal: look them up by participant ID | `INSERT ... SELECT ... JOIN hm.participant_ordinal ON participant_id` |
| Missing required values | Write "N/A" | A missing `id` becomes `N/A`; a missing consent group becomes `<study>.N/A` |
| Consent group placeholder | One placeholder per study, so group_range has one row per study | `<study>.N/A` (e.g. `ARIC.N/A`) |
| Ordinals | Start at 1 and run across all studies; they don't have to persist across loads | Assigned in Python: studies by name, then consent group, then file order; dense (a rejected record takes no ordinal) |
| Reload | load-participant starts the release over (all tables) | `hm.retire_release_partitions()` and then `hm.create_release_partitions()`, in the load's transaction |
| Later loads | Add to the release; rerunning a class replaces that class's rows | Not implemented yet; the stubs exist (see "Adding a load command") |
| Atomicity | A load is all-or-nothing for the release, but rejected records don't roll it back | One transaction; each batch in a savepoint; a failed batch is retried row by row; rejected rows are logged and skipped |
| Concurrency | (Added) Two loads of one release must not mix | Transaction-scoped advisory lock per release; the second load fails at once |
| Data validation | None; log failing records | Raw lines are sent as text; SQL casts them to jsonb and to column types; whatever the database rejects (including lines that aren't JSON) is logged |
| Logs | Kept across runs; one folder per run; organized by schema | `logs/<UTC time>_<command>/<database>/<schema>/<table>.failed.jsonl`, plus `run.log` and `summary.json` |
| Other classes | Stub commands now, implemented later | `load-person`, `load-visit`, `load-condition`, `load-drug-exposure`, `load-procedure`, `load-observation`, `load-measurement-observation`, `load-sdoh-observation`; same options as load-participant; exit code 2 |
| catalog schema | Deferred | No load writes to `bdc_dp_metadata` and nothing is registered in `catalog.release` |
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

- `<data dir>/<release>/<study>/harmonized/`. A study without that folder, or without a
  file for the class, is skipped with a warning. `provenance.json` and `.tsv` files are ignored.
- Several files for one class in a study are all loaded, in file-name order.
- Files are JSON Lines, and `.json` files are read the same way. A single JSON document or
  array would need a streaming parser (e.g. ijson); none of the data uses one.
- `read_lines()` yields one `SourceLine` (line number and text) per non-blank line. It doesn't
  parse anything: the SQL casts the text to jsonb, and a line that isn't JSON is rejected
  and logged like any other bad record.

## load-participant (`loaders/participant.py`)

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
| `participant_attribute.sex/ethnicity/race/baseline_*` | NULL: there are no Demography files yet |
| `group_range` | one row per consent group: min/max ordinal, `min(research_study_id)` |

All of this mapping is in the SQL constants at the top of the module. The current data has only `id` and `associated_person`, so every participant gets
`<study>.N/A`, and `consents` and `age_at_index` are always NULL. The code for them is in
place for when the data has them.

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
6. `STUDY_SUMMARY`: counts and ordinal ranges per study. Commit, then write `summary.json`.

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

- `test_unit.py`: file matching, release resolution, line streaming,
  re-runnable SQL (checked against the real scripts), command names.
- `test_database.py`: runs only if it can connect as `postgres` to `PGHOST:PGPORT`
  (default localhost:5431). It starts with `clean()` and runs bootstrap and setup twice each,
  to check they can be re-run. Then it loads the repository release twice, loads a generated
  `TEST-BAD` release with rejected records of every kind (duplicate ID, missing ID, not JSON,
  not an object, bad age) and several consent groups, and checks the release lock.
  **It leaves the databases as they are afterwards** so you can inspect them; the next run drops everything.
- The 1M-record memory check was done once by hand and isn't part of the test suite.

## Adding a load command

1. Add `loaders/<class>.py` with a function shaped like `load_participants()`: settings,
   data dir, log dir, release, batch size; returns a result with `to_dict()`.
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
   `study_baseline`, `release_check`) aren't per-class loads. They need a separate build step, still to be designed.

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

- Demography source for sex, ethnicity and race in `participant_attribute`. There are no Demography files yet.
- Real consent groups. Today every study gets a `<study>.N/A` placeholder, and `consents` is never present in the data.
- Writing to `catalog.release` / `catalog.study` in `bdc_dp_metadata` (deferred).
  `hm.retire_release_partitions`'s comment expects the release to be marked retired there first.
- Loaders for the other classes, and the build step for the derived `hm` tables.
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
