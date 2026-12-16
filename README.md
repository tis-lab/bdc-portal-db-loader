# bdc-portal-db-loader

Sets up the BDC portal databases (`bdc_dp_metadata`, `bdc_dp_hm_index`) on PostgreSQL 16+
and loads harmonized release data into them. Runs as a CLI, `db-loader` (Windows or
Linux), and as a library, e.g. from an Azure Function.

Quick start for `load-all` and `process-all`: [docs/running-all.md](docs/running-all.md).
Implementation notes and design decisions: [README-dev.md](README-dev.md).
Loading Conditions: [docs/condition-loading.md](docs/condition-loading.md); DrugExposures:
[docs/drug-exposure-loading.md](docs/drug-exposure-loading.md); MeasurementObservations:
[docs/measurement-observation-loading.md](docs/measurement-observation-loading.md); Procedures:
[docs/procedure-loading.md](docs/procedure-loading.md); the term closure:
[docs/term-closure-loading.md](docs/term-closure-loading.md). Processing a loaded release
(`db/sql/synthetic`): [docs/processing.md](docs/processing.md).

## Usage

```sh
uv run db-loader --help

uv run db-loader db-clean --yes     # development only: drops both databases and the roles
uv run db-loader db-bootstrap       # roles and databases (bootstrap.sql), as postgres
uv run db-loader db-setup           # schemas, tables, grants (metadata.sql, hm_index.sql), as deploy_migrations
uv run db-loader db-truncate        # development only: empties every table of both databases, as deploy_migrations
R=data/release/2026-12-11-SYNTH-V2  # a release's folder: its name is the release
uv run db-loader load-participant --release $R   # as rebuild_job
uv run db-loader load-condition --release $R     # as rebuild_job, after load-participant
uv run db-loader load-drug-exposure --release $R # as rebuild_job, after load-participant
uv run db-loader load-measurement-observation --release $R   # as rebuild_job, after load-participant
uv run db-loader load-procedure --release $R     # as rebuild_job, after load-participant
uv run db-loader load-term-closure --release $R  # as rebuild_job, after the event loads: hm.term_closure from Monarch KG
uv run db-loader load-checks --release $R        # DEVELOPMENT ONLY: marks every release check passed, unverified
uv run db-loader load-all --release $R           # all of the load-* steps above, in that order
uv run db-loader process-all --release $R        # SYNTHETIC ONLY: db/sql/synthetic 01-04 (needs BDC_SYNTHETIC_NOISE_KEY)
uv run db-loader process-all --fast --release $R # the same, with the fast step 01 (seconds instead of tens of minutes)
uv run db-loader process-refresh --fast --release $R  # only steps 01-02 (they change data)
uv run db-loader process-report --release $R     # only steps 03-04 (read-only reports; no key needed)
```

All of them can be re-run. `db-bootstrap` gives the login roles the administrator's
password unless `--role-password` or `--no-role-passwords` says otherwise.

## Options and environment

Each option comes from the command line, then its environment variable, then the default.

| Option | Environment | Default |
|---|---|---|
| `--host` | `PGHOST` | `localhost` |
| `--port` | `PGPORT` | `5431` |
| `--user` (db-bootstrap, db-clean) | `BDC_ADMIN_USER` | `postgres` |
| `--user` (db-setup, db-truncate) | `BDC_SETUP_USER` | `deploy_migrations` |
| `--user` (load-*, process-*) | `BDC_LOAD_USER` | `rebuild_job` |
| `--password` | `BDC_ADMIN_PASSWORD` / `BDC_SETUP_PASSWORD` / `BDC_LOAD_PASSWORD`, then `PGPASSWORD` | `postgres` |
| `--role-password` (db-bootstrap) | `BDC_ROLE_PASSWORD` | the administrator's password |
| `--sql-dir` (db-setup) | `BDC_SQL_DIR` | `db/sql/setup` |
| `--release` (load-*, process-*) | `BDC_RELEASE` | required: the release's folder (see Data) |
| `--batch-size` (load-*, except load-term-closure and load-checks) | `BDC_BATCH_SIZE` | `1000` |
| `--kg` (load-term-closure, load-all) | `BDC_MONARCH_KG` | Monarch KG 2026-12-02 (a dated URL) |
| `--log-dir` | `BDC_LOG_DIR` | `logs` |

The process commands have more options (noise key, `--fast`, `--max-terms`, timeouts):
[docs/processing.md](docs/processing.md). Each command lists its own with `--help`.

Other libpq variables, such as `PGSSLMODE`, apply as usual.

## db-truncate

Development and test only. Deletes every row of every table in both databases (`catalog`,
`access` and `hm`; 22 tables), including `hm.release_check` (the record of verified
releases) and the `access` records, and keeps everything else: schemas, tables, the empty
release partitions, functions, roles and grants. Asks for confirmation unless `--yes`.

It runs as `deploy_migrations`, whose sessions act as `bdc_dp_owner`, the tables' owner.
`rebuild_job` can't: it has no TRUNCATE privilege on any table, and no DELETE on
`hm.release_check` or the `access` tables. The command checks every table in both databases
first and changes nothing when the role can't empty one of them, naming the tables.

## Data

A release is given as the path of its folder (`--release`), absolute or relative to the
current directory, e.g. `data/release/2026-12-11-SYNTH-V2`, `.` from inside it, or
`D:\releases\2026-12-11-SYNTH-V2`. The folder's name (the path's last segment) is the
release name in the database: 1-31 letters, digits, `.`, `_` or `-`, starting with a
letter or digit. A symbolic link is not followed; its own name is used. Two folders with
the same name are the same release.

`load-participant` refuses a folder with no Participant files (e.g. the folder above the
release), before changing anything: it would otherwise drop the release and load nothing.

`<release folder>/<study>/harmonized/<prefix><Class><suffix>.jsonl`: one JSON object per
line, where the prefix (e.g. `SYNTH-` or `SYNTHETIC.`) and the `--` suffix (e.g. `--data`, as in V1's
`SYNTH1-Participant--data.jsonl`) are optional. `.tsv` and `.yaml` files are ignored. Files are
streamed, so memory use does not depend on their size.

## Loading

- `load-participant` starts a release over: it drops every `hm` partition of the release
  (`hm.retire_release_partitions`), creates them again, and fills `hm.participant_ordinal`,
  `hm.participant_attribute` and `hm.group_range`. Load the other classes after it.
- Ordinals start at 1 and run across the release: studies by folder name, then consent
  group, then file order. Participants without a consent group get `<study>.N/A`.
  Required values that are missing are written as `N/A`.
- A load is one transaction: if it stops, the release is left as it was. Records the
  database rejects are skipped and logged; the rest are committed. A load of a release
  fails at once if another load of the same release is running.
- If a command ends abruptly (Ctrl+C, a crash, a lost network), the server ends its session
  and rolls back: within seconds of the connection closing, or, if the connection still looks
  open, after 10 minutes without a statement. A server on Windows doesn't notice a closed
  connection until the statement it is running ends.
- `load-condition` fills the release's Condition rows of `hm.event`, as
  `db/sql/condition_event.sql` does from a `json_object` table. A rerun replaces those rows
  only. Records with a problem (no id, a list where one value belongs, an age that isn't a
  whole number, an unknown participant, or copies of one id that differ) are skipped and
  logged; identical copies are written once.
- `load-drug-exposure` does the same for DrugExposure records, as
  `db/sql/drug_exposure_event.sql` does, and `load-measurement-observation` for
  MeasurementObservation records (with their numeric value, operator and unit), as
  `db/sql/measurement_observation_event.sql` does, and `load-procedure` for Procedure
  records (no SQL file exists for it; its mapping follows the model's Procedure class). The
  event loads are independent of each other.
- `load-term-closure` fills `hm.term_closure`, which lets a search on a concept also find the
  events recorded under more specific codes. It pairs the release's event concepts with each
  other as a dated Monarch KG release relates them (`--kg`), and replaces the release's closure
  rows. It needs network access to the KG, or a local copy. Run it after the event loads and
  before `process-01-refresh-index`: [docs/term-closure-loading.md](docs/term-closure-loading.md).
- `load-checks` is **for development only**. Like `db/sql/release_check_pass_all.sql`, it
  records all 11 checks of `hm.release_check` as passed for the release (expected and actual
  0) **without checking anything**, so the search API will serve the release. That table is
  the permanent record of what was verified before a release was served: it survives
  reloads and retiring the release, and `rebuild_job` can't delete from it. So don't run it
  for a release real users will see. It asks for confirmation unless given `--yes`, warns
  if the release has no participants loaded, and is safe to re-run (it replaces the
  release's check rows).
- The other `load-*` commands exist with the same options but are not implemented yet.
  When they are, a rerun replaces that class's rows in the release.

## load-all

`load-all` runs, for the release in `--release`:

1. `load-participant`: starts the release over
2. `load-condition`
3. `load-drug-exposure`
4. `load-measurement-observation`
5. `load-procedure`
6. `load-term-closure`: needs network access to the Monarch KG (or `--kg` with a local file);
   `--skip-term-closure` leaves it out.
7. `load-checks`: development only, see above. It asks once, before anything runs,
   unless `--yes`; `--skip-checks` leaves it out.

It takes the load commands' options (`--host`, `--port`, `--user`, `--password`,
`--release`, `--batch-size`, `--log-dir`) plus `--kg`, `--skip-term-closure`, `--skip-checks` and
`--yes`.

- Each step is its own transaction, as when run alone. The first step that fails stops
  load-all: the steps before it stay committed, the failed one changed nothing, and the
  rest don't run. It then exits with 1 and names the step. Rerunning is safe:
  `load-participant` starts the release over.
- Records a load skips are not a failure; each step's line shows its counts:

  ```
    load-participant: 1000 participants loaded, 0 failed record(s)
    load-condition: 5000 Condition events loaded, 0 skipped record(s)
    load-drug-exposure: 1000 DrugExposure events loaded, 0 skipped record(s)
    load-measurement-observation: 30648 MeasurementObservation events loaded, 0 skipped record(s)
    load-procedure: 0 Procedure events loaded, 0 skipped record(s)
    load-term-closure: 55 closure rows, 0 pairs across classes left out
    load-checks: 11 release checks recorded as passed, NOT verified
  release 2026-11-15-SYNTH-V1: 7 steps done; logs in logs\2026-...Z_load-all
  ```

  V1 has no Procedure files: that step warns and writes nothing, which isn't a failure.

- Logs: one `<UTC time>_load-all` folder, with each step's usual run folder inside it.
  Its `run.log` has every step's log, and its `summary.json` has each step's result.
- From Python: `load_all(settings, release_dir, log_dir, batch_size=...,
  include_checks=True, kg=...)` (`kg=None` leaves out the term closure) returns a `LoadAllResult` (`ok`, `steps`, `failed_step`,
  `not_run`) and doesn't ask for confirmation or raise when a step fails.

## Processing (process-*)

`db/sql/synthetic`'s files, as commands named after them, run in this order after the loads:
`process-01-refresh-index` (search tables and noised public counts in `bdc_dp_hm_index`),
`process-02-refresh-catalog` (catalog in `bdc_dp_metadata`), `process-03-verify-index` and
`process-04-audit-index-age` (read-only reports). `process-01-refresh-index-fast` gives the
same results as step 01 in seconds instead of tens of minutes, and uses little server
memory. `process-refresh` runs 01 and 02, `process-report` 03 and 04, and `process-all` all
four (`--fast` for the fast step 01).

They give the same results as the files, with two differences: nothing reads the files'
raw-records table (`dp_data`): study titles come from ResearchStudy files, and the age
audit reads the release's Participant files. They need no handoff between them, and are
for synthetic data only: step 01 needs a noise key (`BDC_SYNTHETIC_NOISE_KEY`). Options,
guards and outputs: [docs/processing.md](docs/processing.md); a quick start:
[docs/running-all.md](docs/running-all.md).

## Logs

Each run gets a folder under the log directory, kept across runs:

```
logs/<UTC time>_<command>/
  run.log                                   what the run logged
  summary.json                              counts
  <database>/<schema>/<table>.failed.jsonl  rejected records, with the error and the record
```

## Library use

```python
from bdc_portal_db_loader import ConnectionSettings, load_participants

result = load_participants(
    ConnectionSettings(host="...", port=5432, user="rebuild_job", password="..."),
    "/data/release/2026-12-11-SYNTH-V2",   # the release's folder; its name is the release
    log_dir="/tmp/logs",
)
print(result.to_dict())
```

The library never reads the environment or prompts; the CLI does that.

## Tests

```sh
uv run pytest
```

The database tests use the server at `localhost:5431` (or `PGHOST`/`PGPORT`) as
`postgres`/`postgres` (or `PGPASSWORD`). They drop and rebuild both databases first and
leave the result for inspection. Most build small releases of their own; the ones that use
the sample releases in `data/release` (not in the repository) are skipped when those aren't
there. All of them are skipped when no server is reachable.
