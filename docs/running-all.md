# Running load-all and process-all

Two commands do everything for one release:

- `load-all` loads the release's files: participants, conditions, drug exposures,
  measurement observations, procedures, then (development only) marks the release checks
  as passed.
- `process-all` builds the search tables and the catalog from what was loaded, then prints
  two reports. **Synthetic data only.** It's the same as `process-refresh` (the two steps that
  change data) followed by `process-report` (the two reports, read-only), which can also be
  run on their own.

Run them with `uv run db-loader ...` from the repository folder. `uv` creates the
environment and installs the project the first time, so nothing else needs installing.

## Getting help

```sh
uv run db-loader --help                # every command
uv run db-loader load-all --help       # load-all's options, their environment variables and defaults
uv run db-loader process-all --help    # the same for process-all
uv run db-loader --version
```

## Once: databases and schemas

```sh
uv run db-loader db-bootstrap
uv run db-loader db-setup
```

`db-bootstrap` creates the roles and the two databases, connecting as `postgres`.
`db-setup` creates the schemas and tables, connecting as `deploy_migrations`. Both use the
password `postgres` unless told otherwise (`--password`): that's the local development
setup. Both can be run again safely.

## Load and process a release

```sh
uv run db-loader load-all    --release data/release/2026-11-15-SYNTH-V1
uv run db-loader process-all --release data/release/2026-11-15-SYNTH-V1 --fast
```

- `--release` is required by both: the path of the release's folder, absolute or relative
  to the current directory. The folder's name (`2026-11-15-SYNTH-V1`) becomes the release's
  name in the database, so use the same folder for both commands.
- `--fast` makes `process-all` use the fast version of its first step. The results are the
  same; without it, the first step runs the original SQL, which takes seconds for small
  releases but can run for hours on large ones.

`process-all` also needs a **noise key**: a secret of 32 or more characters used to add
noise to the published counts (the same key always gives the same counts). For a local
demo any random string works; to match the middleware's counts, use its key. Set it as an
environment variable, so it doesn't end up in the shell history:

```powershell
# PowerShell
$env:BDC_SYNTHETIC_NOISE_KEY = 'Zq7vR2mX9pLk4TnW8sYb3HcF6jDg1QaE5uVo0iNxKe_'
```

```sh
# bash
export BDC_SYNTHETIC_NOISE_KEY='Zq7vR2mX9pLk4TnW8sYb3HcF6jDg1QaE5uVo0iNxKe_'
```

Without it, `process-all` stops at once and says so. To make your own random key:
`uv run python -c "import secrets; print(secrets.token_urlsafe(32))"`.

Both commands ask a question before they start: `load-all` before marking the release
checks as passed (they aren't really checked), and `process-all` to confirm the data is
synthetic. Answer `y`, or add `--yes` to skip the question (for scripts).

## Examples

**A bigger release.** V2 has 271 terms (concepts with events). `process-all` refuses
releases with more terms than `--max-terms` (default 100), as a guard against publishing
too much, so V2 needs a higher limit (at most 500). `--yes` skips both questions.

```sh
uv run db-loader load-all    --release data/release/2026-12-11-SYNTH-V2 --yes
uv run db-loader process-all --release data/release/2026-12-11-SYNTH-V2 --fast --max-terms 300 --yes
```

**Refresh and report separately.** `process-refresh` does the part of `process-all` that
changes data, and needs the noise key and `--fast`/`--max-terms` like `process-all`.
`process-report` only reads, so it needs neither and asks nothing: run it whenever you want
to look at the results again.

```sh
uv run db-loader process-refresh --release data/release/2026-12-11-SYNTH-V2 --fast --max-terms 300 --yes
uv run db-loader process-report  --release data/release/2026-12-11-SYNTH-V2
```

**Load the data only.** `--skip-checks` leaves out the last step of `load-all`, which marks
all release checks as passed without checking anything. Use it when you only want the data
loaded. (`process-all` doesn't need the checks.)

```sh
uv run db-loader load-all --release data/release/2026-11-15-SYNTH-V1 --skip-checks
```

**A release folder elsewhere.** `--release` takes any path; only the folder's name matters
for the release's name.

```powershell
uv run db-loader load-all --release D:\releases\2026-11-15-SYNTH-V1
```

**Another database server.** `--host` and `--port` say where PostgreSQL runs (default
`localhost:5431`), and `--password` is the password of the role the commands connect as
(`rebuild_job`; default `postgres`, for local development only). The same options work for
`process-all`. They can also come from environment variables (see the summary below), which
keeps the password out of the shell history.

```sh
uv run db-loader load-all --release data/release/2026-11-15-SYNTH-V1 \
    --host db.example.org --port 5432 --password '...'
```

**Without `uv run`.** After the first `uv run` (or `uv sync`), the command is installed in
the project's environment and can be called directly:

```powershell
.\.venv\Scripts\db-loader.exe load-all --release .\data\release\2026-11-15-SYNTH-V1
```

**More detail on screen.** `-v`, placed before the command name, prints debug messages too:

```sh
uv run db-loader -v load-all --release data/release/2026-11-15-SYNTH-V1
```

## Public terms and the term closure

`hm.term_closure` can hold far more ancestors than a release should publish (the full Monarch KG
closure of V2 has 798 ancestors with an observed descendant). The public terms are only:

- the release's **observed concepts**: every concept in `hm.event`, and
- any **`--extra-terms`** (comma-separated CURIEs), if they have an observed descendant.

The closure is still used to find descendants, so a public term such as `ATC:A10` includes events
coded with `ATC:A10A`; other ancestors get no `term_member`, public rows or catalog terms. `--max-terms`
limits these public terms, not every ancestor in the closure. Give steps 01 and 02 the same
`--extra-terms` (`process-all` and `process-refresh` do this for you); step 02 stops with a mismatch
message if they differ.

```sh
uv run db-loader process-all --release data/release/2026-12-11-SYNTH-V2 --fast --max-terms 300 \
    --extra-terms MONDO:0005015 --yes
```

## If a step fails

Both commands stop at the first step that fails, print which one, and exit with 1. The
steps before it are kept. Fix the cause and run the same command again: `load-all` starts
the release over, and `process-all` rebuilds what it writes.

Each run writes a log folder under `logs/` (`run.log` with everything that happened,
`summary.json` with the counts); its path is printed at the end.

## Starting over: emptying the databases

To remove everything that was loaded and processed, for every release, and start from
empty tables:

```sh
uv run db-loader db-truncate
```

- It deletes every row of every table in both databases, including the release checks
  and the access records. The schemas and tables stay, so you can run `load-all` again
  right away; `db-bootstrap` and `db-setup` don't need to be repeated.
- **Development and test only.** It asks for confirmation; `--yes` skips the question.
- It connects as `deploy_migrations` (the role that owns the tables), not `rebuild_job`:
  the load role isn't allowed to empty tables. If the role can't empty every table, it
  says which ones and changes nothing.
- `--host`, `--port` and `--password` work as for the other commands (the password is
  `deploy_migrations`' password, environment variable `BDC_SETUP_PASSWORD`).

You don't need it to reload a release: `load-all` already starts that release over.

## Options at a glance

Each option can also be set with the environment variable shown; the command line wins
over the environment, and the environment over the default.

Both commands:

| Option | Environment variable | Default | What it's for |
|---|---|---|---|
| `--release` | `BDC_RELEASE` | (required) | the release's folder; its name is the release's name |
| `--host` | `PGHOST` | `localhost` | database server |
| `--port` | `PGPORT` | `5431` | database port |
| `--user` | `BDC_LOAD_USER` | `rebuild_job` | role to connect as |
| `--password` | `BDC_LOAD_PASSWORD`, then `PGPASSWORD` | `postgres` | that role's password (development default) |
| `--yes`, `-y` | | asks | skip the confirmation question |
| `--log-dir` | `BDC_LOG_DIR` | `logs` | where run logs go |

`load-all` only:

| Option | Environment variable | Default | What it's for |
|---|---|---|---|
| `--batch-size` | `BDC_BATCH_SIZE` | `1000` | records sent to the database per statement |
| `--skip-checks` | | off | don't mark the release checks as passed |

`process-all` only:

| Option | Environment variable | Default | What it's for |
|---|---|---|---|
| `--noise-key` | `BDC_SYNTHETIC_NOISE_KEY` | (required) | the secret for noising counts, 32+ characters; prefer the variable |
| `--fast` | | off | the fast first step (same results) |
| `--max-terms` | `BDC_SYNTHETIC_MAX_TERMS` | `100` | most terms a release may have (1-500); V2 needs 271+ |
| `--extra-terms` | `BDC_SYNTHETIC_EXTRA_TERMS` | none | CURIEs to publish besides the observed concepts, e.g. `MONDO:0005015,HP:0000822`; give the same value to steps 01 and 02 |
| `--lock-timeout` | | `10s` | how long to wait if another session is using the tables |
| `--statement-timeout` | | none | longest the first step may run, e.g. `30min` |
| `--audit-statement-timeout` | | `60s` | longest each audit query may run |
| `--full` | | off | print long values in the reports in full |

`process-refresh` takes `process-all`'s options except `--audit-statement-timeout` and
`--full` (it prints no reports). `process-report` takes only the connection options,
`--release`, `--log-dir`, `--statement-timeout` (the audit's, default `60s`) and `--full`; it
needs no noise key and has no `--yes`, since it asks nothing.

`db-truncate`:

| Option | Environment variable | Default | What it's for |
|---|---|---|---|
| `--host`, `--port` | `PGHOST`, `PGPORT` | `localhost`, `5431` | database server |
| `--user` | `BDC_SETUP_USER` | `deploy_migrations` | role to connect as (must own the tables) |
| `--password` | `BDC_SETUP_PASSWORD`, then `PGPASSWORD` | `postgres` | that role's password (development default) |
| `--lock-timeout` | | `10s` | how long to wait if another session is using the tables |
| `--yes`, `-y` | | asks | skip the confirmation question |
| `--log-dir` | `BDC_LOG_DIR` | `logs` | where run logs go |

Before the command name (any command):

| Option | What it's for |
|---|---|
| `-v`, `--verbose` | print debug messages too |
| `--version` | print the version |
| `--help` | list the commands |

## More

- [processing.md](processing.md): what `process-all` does, step by step.
- [README.md](../README.md): every command and setting.
