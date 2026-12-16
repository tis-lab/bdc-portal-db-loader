# Processing a loaded release (process-*)

The `process-*` commands run the SQL files in `db/sql/synthetic` for a release that is
already loaded (`load-all`). They give the same results as running the files in pgAdmin,
without the manual steps: no session settings to type, and no handoff to copy from one
connection to another. Two intended differences: nothing reads the files' raw-records table
(`dp_data.json_object`), so study titles come from ResearchStudy files and the age audit
reads the release's Participant files. **They are for synthetic data only**: step 01
publishes noised counts and asks you to confirm that.

| Order | Command | SQL file | Database | Writes |
|---|---|---|---|---|
| 1 | `process-01-refresh-index` | `01_refresh_index.sql` | `bdc_dp_hm_index` | `hm.term_closure` (self-edges added), `hm.term_member`, `hm.group_range`, `hm.public_summary` |
| 1 (fast) | `process-01-refresh-index-fast` | the same results as `01_refresh_index.sql`, much faster (see "Run times") | `bdc_dp_hm_index` | the same |
| 2 | `process-02-refresh-catalog` | `02_refresh_catalog.sql` | `bdc_dp_metadata` | `catalog.release` (if missing), `catalog.study`, `catalog.term`, `catalog.term_closure`, `catalog.term_availability` |
| 3 | `process-03-verify-index` | `03_verify_index.sql` | `bdc_dp_hm_index` | nothing: a report |
| 4 | `process-04-audit-index-age` | `04_audit_index_age.sql` | `bdc_dp_hm_index` | nothing: a report |
| 1-2 | `process-refresh` | 01 then 02: the steps that change data | both | as 01 and 02 |
| 3-4 | `process-report` | 03 then 04: the read-only reports | `bdc_dp_hm_index` | nothing |
| | `process-all` | all four, in order | | |

Each command is independent: it reads what it needs from the databases, so you can run
one alone, rerun it, or run it later, as long as the order is kept (02 after 01; 03 and 04
after 01 and 02 to see their results). Developer details: [processing-dev.md](processing-dev.md).

## Before you start

1. The release is loaded: `load-all --release <folder>` (participants, events, the term closure
   and the development-only release checks). The commands don't change any of that: step 01 checks
   that participants, attributes, events and release checks are the same afterwards and
   rolls back otherwise.
2. You have the **noise key**: the middleware's synthetic noise key, at least 32 characters.
   Step 01 uses it to noise the published counts; the same key gives the same counts. Set
   it in the environment before running (PowerShell: `$env:BDC_SYNTHETIC_NOISE_KEY = '...'`)
   or pass `--noise-key`; without it, `process-01-refresh-index` and `process-all` stop at
   once, before asking anything. For a local demo any 32+ characters work, but the counts
   then differ from the middleware's.
3. The release has at most `--max-terms` terms (concepts with events, default 100, at most
   500). V1 has 36; **V2 and V3 have 271**, so they need `--max-terms 271` or more.

## Running them

```sh
export BDC_SYNTHETIC_NOISE_KEY='...'           # PowerShell: $env:BDC_SYNTHETIC_NOISE_KEY = '...'
R=data/release/2026-11-15-SYNTH-V1

uv run db-loader process-all --release $R      # asks once; --yes to skip; --fast for the fast step 01
# or step by step:
uv run db-loader process-01-refresh-index   --release $R
uv run db-loader process-02-refresh-catalog --release $R
uv run db-loader process-03-verify-index    --release $R
uv run db-loader process-04-audit-index-age --release $R
```

### Options

All commands take the load commands' connection options (`--host`, `--port`, `--user`
default `rebuild_job`, `--password`), `--release` (the release's folder, as for the loads)
and `--log-dir`. Then:

| Option | Environment | Default | Commands | |
|---|---|---|---|---|
| `--noise-key` | `BDC_SYNTHETIC_NOISE_KEY` | none | 01, 01-fast, all | required by step 01; never logged. Prefer the environment variable, to keep it out of the shell history |
| `--max-terms` | `BDC_SYNTHETIC_MAX_TERMS` | `100` | 01, 01-fast, all | 1-500; a release with more terms stops step 01 before anything is written |
| `--lock-timeout` | | `10s` | 01, 01-fast, 02, all | how long to wait for a table lock (the files' `lock_timeout`) |
| `--statement-timeout` | | none | 01, 01-fast, all | longest step 01 may run, e.g. `30min` |
| `--yes`, `-y` | | asks | 01, 01-fast, all | confirms the data is synthetic and accepts republishing an isolated demo |
| `--fast` | | off | all | run step 01 as `process-01-refresh-index-fast` |
| `--statement-timeout` | | `60s` | 04 | longest each audit query may run (the file's value) |
| `--audit-statement-timeout` | | `60s` | all | step 04's `--statement-timeout` |
| `--full` | | cut at 100 characters | 03, 04, all | print long values (e.g. the facets JSON) in full |

## What each step does

### process-01-refresh-index

Refuses (and writes nothing) unless: you confirmed (prompt or `--yes`), the noise key is
given, the release has participants, every attribute and event belongs to a participant,
demographics and statuses are known values, no term spans two classes, and there are no
more than `--max-terms` terms. Then, in one transaction:

- adds a self-edge to `hm.term_closure` for every concept with events (existing edges, from
  [`load-term-closure`](term-closure-loading.md), stay). Run step 01 again whenever the closure
  has been reloaded;
- rebuilds `hm.term_member` (who has each term, per status rule) and `hm.group_range`;
- rebuilds `hm.public_summary`: an overview row, a row per term and a row per pair of terms,
  each with a noised count (fewer than 10 participants: `BELOW_MIN_COUNT`; a count that would
  expose a group under 10: `WITHHELD`) and, when reported, facets by sex, ethnicity, race and age.

It prints the number of public rows, how many are reported, the terms and studies, and the
**core fingerprint** (a hash of the release's participants, attributes, events and checks),
plus any warning (a consent group without a `group_range`).

### process-02-refresh-catalog

Reads, from `bdc_dp_hm_index`, what step 01 would hand over (studies, terms, closure,
availability, fingerprint) and refreshes the catalog with it. New rows are added; existing
labels, descriptions and release settings are kept; a new `catalog.release` row has status
`loading` (it is not activated). It stops, writing nothing, if:

- step 01 hasn't run for the release (or `load-participant` has started it over since), or
- the terms in `hm.event` no longer match what step 01 published (an event load since):
  run step 01 again.

Study titles come from ResearchStudy files in the release folder
(`<study>/harmonized/*ResearchStudy*.jsonl`). A record is used when its `id` is the
study's id in the database, which is the study's folder name. Otherwise the study's title is
`Synthetic study: <id>`: so far in every release, as V1 and V2 have no such files and V3's
have dbGaP ids (`phs000280`), not folder names (`SYNTHETIC.ARIC`). The fingerprint it prints should
equal step 01's.

### process-03-verify-index

Four tables: row counts of the release's `hm` tables, the overview row, ages per study
(populated index and baseline ages, their range), and the overview's age-bin facets.

### process-04-audit-index-age

Compares each participant's stored index age with `age_at_index` in the raw Participant
records, and prints participants per study and status, then the records needing
investigation (none for a clean load):

| Status | Meaning |
|---|---|
| `NO_RAW_PARTICIPANT` | no raw record with the participant's id |
| `NO_ATTRIBUTE_ROW` | the participant has no `participant_attribute` row |
| `AGE_MISMATCH` | stored age differs from the raw one |
| `SOURCE_AGE_INVALID_OR_CONFLICTING` | the raw age isn't a whole number, or copies disagree |
| `MATCH_MISSING_AGE` | both missing |
| `MATCH_POPULATED_AGE` | both the same |

The raw records are the release's Participant files, the ones `load-participant` read.
The current releases have no `age_at_index`, so every participant is `MATCH_MISSING_AGE`.

Nothing in these commands reads the raw-records table (`dp_data.json_object`) that the
original SQL files use: step 01 leaves out the file's optional study-label lookup, step 02
reads ResearchStudy files, and step 04 reads Participant files.

## process-refresh and process-report

The four steps split in two: the ones that change data, and the reports.

```sh
uv run db-loader process-refresh --release $R --fast     # 01 and 02; asks once, --yes to skip
uv run db-loader process-report  --release $R            # 03 and 04; read-only
```

- `process-refresh` takes step 01's and 02's options (`--noise-key`, `--fast`, `--max-terms`,
  `--lock-timeout`, `--statement-timeout`, `--yes`) and needs the noise key. It prints a line
  per step.
- `process-report` changes nothing, so it needs no noise key and asks nothing. It takes
  `--statement-timeout` (step 04's, default `60s`) and `--full`, and prints both reports. Run
  it as often as you like, e.g. after each refresh.
- Both stop at the first step that fails, like `process-all`, and write one run folder with
  each step's folder inside it. `process-refresh` then `process-report` is the same as
  `process-all`.

## process-all

Runs the four steps in order, each as if run alone, and prints the reports of 03 and 04,
then one line per step. The first step that fails stops the rest; the steps before it stay
committed, and the command exits with 1 naming the step. Logs: one `process-all` run folder
with each step's run folder inside it.

## Output and logs

Each command prints its result and writes a run folder under `--log-dir` like the loads:
`run.log` (including the SQL's notices) and `summary.json` (the counts, and the reports of 03
and 04). The noise key is never written.

## Run times, and the fast step 01

`process-01-refresh-index` runs the SQL file's PL/pgSQL as it is. It publishes every term
and every pair of terms, and builds each row in a loop that appends to growing JSON values,
so its time grows with the square of the rows. `process-01-refresh-index-fast` writes the
same rows (the tests compare them with the file's, row for row, on V1 and on generated
releases that reach every branch) with the planning, release decisions and noise in
Python:

| Release | Terms | Public rows | `process-01-refresh-index` | `process-01-refresh-index-fast` |
|---|---|---|---|---|
| `2026-11-15-SYNTH-V1` | 36 | 667 | about 4 s | about 2 s |
| `2026-12-11-SYNTH-V2` | 271 | 36,857 | not finished after 11 minutes (planning alone about 10 minutes) | about 6 s |

```sh
uv run db-loader process-01-refresh-index-fast --release $R --max-terms 300
uv run db-loader process-all --fast --release $R --max-terms 300     # step 01 as the fast command
```

The fast command takes the same options, checks the same things with the same messages,
and leaves the same handoff for step 02; steps 02-04 don't care which ran. Use the plain
command when you want the SQL file itself to run (e.g. to check the file), the fast one
otherwise. On a server with little memory, use the fast one: the plain one builds a
snapshot of all the release's data in the server's memory (almost 900 MB for V2). Either way, give V2 `--max-terms` of 271 or more.
