# bdc-portal-db-loader

Sets up the BDC portal databases (`bdc_dp_metadata`, `bdc_dp_hm_index`) on PostgreSQL 16+
and loads harmonized release data into them. Runs as a CLI, `db-loader` (Windows or
Linux), and as a library, e.g. from an Azure Function.

Implementation notes and design decisions: [README-dev.md](README-dev.md).

## Usage

```sh
uv run db-loader --help

uv run db-loader db-clean --yes     # development only: drops both databases and the roles
uv run db-loader db-bootstrap       # roles and databases (bootstrap.sql), as postgres
uv run db-loader db-setup           # schemas, tables, grants (metadata.sql, hm_index.sql), as deploy_migrations
uv run db-loader load-participant   # as rebuild_job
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
| `--user` (db-setup) | `BDC_SETUP_USER` | `deploy_migrations` |
| `--user` (load-*) | `BDC_LOAD_USER` | `rebuild_job` |
| `--password` | `BDC_ADMIN_PASSWORD` / `BDC_SETUP_PASSWORD` / `BDC_LOAD_PASSWORD`, then `PGPASSWORD` | `postgres` |
| `--role-password` (db-bootstrap) | `BDC_ROLE_PASSWORD` | the administrator's password |
| `--sql-dir` (db-setup) | `BDC_SQL_DIR` | `db/sql/setup` |
| `--data-dir` (load-*) | `BDC_DATA_DIR` | `data/release` |
| `--release` (load-*) | `BDC_RELEASE` | the only release folder |
| `--batch-size` (load-*) | `BDC_BATCH_SIZE` | `1000` |
| `--log-dir` | `BDC_LOG_DIR` | `logs` |

Other libpq variables, such as `PGSSLMODE`, apply as usual.

## Data

`<data dir>/<release>/<study>/harmonized/<prefix><Class>.jsonl`: one JSON object per
line, where the prefix (e.g. `SYNTH-`) is optional. `.tsv` files are ignored. Files are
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
- The other `load-*` commands exist with the same options but are not implemented yet.
  When they are, a rerun replaces that class's rows in the release.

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
    data_dir="/data/release",
    log_dir="/tmp/logs",
    release="2026-12-11-SYNTH-V2",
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
leave the result for inspection: the repository's release plus a small `TEST-BAD` release
that exercises rejected records. They are skipped when no server is reachable.
