# Condition loading: developer notes

How `load-condition` is built, and why. User-facing behavior (options, what is written,
logs) is in [condition-loading.md](condition-loading.md); the project-wide design is in
[README-dev.md](../README-dev.md).

Condition was the first class loaded into `hm.event`. Its loader is split in two:
the Condition-specific SQL in `loaders/condition.py`, and the machinery every event class
shares in `loaders/event.py` (also used by load-drug-exposure and
load-measurement-observation and load-procedure, see
[drug-exposure-loading-dev.md](drug-exposure-loading-dev.md),
[measurement-observation-loading-dev.md](measurement-observation-loading-dev.md) and
[procedure-loading-dev.md](procedure-loading-dev.md)). This
document describes both.

## Where things are

| What | Where |
|---|---|
| Condition SQL (`HEAD_SQL`: fields, checks, mapping), `CONDITION`, `load_conditions()` | `src/bdc_portal_db_loader/loaders/condition.py` |
| Shared event machinery: `EVENT_TAIL_SQL`, `EventClass`, `load_events()`, `_Loader`, result types | `src/bdc_portal_db_loader/loaders/event.py` |
| Shared helpers: release lock, `insert_with_fallback`, `Line`, `log_line_failure` | `src/bdc_portal_db_loader/loaders/common.py` |
| File discovery and streaming | `src/bdc_portal_db_loader/sources.py` (`find_class_files`, `read_lines`) |
| CLI command | `src/bdc_portal_db_loader/cli.py`: `_event_command(CONDITION)`, registered from `EVENT_CLASSES` |
| Library export | `bdc_portal_db_loader.load_conditions`, `EventLoadResult` |
| The SQL it ports | `db/sql/condition_event.sql` (reads a `json_object` table) |
| Target table | `hm.event` in `db/sql/setup/hm_index.sql` |
| Tests | `tests/test_database.py::test_load_condition` |

## Design: SQL first

As with load-participant, Python sends **raw lines** to the database and all of the record
logic is SQL:

- parsing (`text::jsonb`), reading the fields, and turning blanks into NULL;
- every check, in `condition_event.sql`'s order and with its messages;
- the ordinal lookup (`hm.participant_ordinal`, by `participant_id`, release-wide);
- detecting identical and differing copies of an id, and the insert itself.

Python does only what SQL can't do in a streaming load: choose and order the files, cut the
lines into batches, retry a failed batch line by line, remember ids with differing copies
across batches, and log and count what the SQL reports.

## The load, step by step

`load_conditions()` calls `load_events(CONDITION, ...)`, which does, all in **one
transaction** on `bdc_dp_hm_index`:

1. `resolve_release(release_dir)`: the absolute folder and its name; open a `RunLog` folder.
2. `find_class_files(release, "Condition")`, where `release = resolve_release(release_dir)`
   (the folder's name is the release name): every study, studies by folder name,
   files by name. File matching accepts `[<prefix><non-alnum>]Condition[--<tag>].json(l)`.
3. `lock_release()`: `pg_try_advisory_xact_lock` on the release; fails at once if taken.
4. `HAS_PARTICIPANTS`: raise `LoaderError` (nothing written) if the release has no
   participant ordinals. This also guarantees the release's partitions exist, since
   load-participant creates them, so `hm.create_release_partitions` isn't called here.
5. `DELETE_CLASS`: delete the release's `source_class = 'Condition'` rows. The count
   becomes `replaced`. Other classes' rows stay. **Not** `reset_release()`: only
   load-participant starts a release over.
6. For each study, stream its lines (`read_lines`, blank lines skipped) into `_Loader`,
   which sends batches of `--batch-size` lines to `CONDITION.statement` through
   `insert_with_fallback`. `_Loader.start()` flushes, so a batch never spans two studies
   (only needed for per-study counting; the SQL doesn't take the study).
7. `STUDY_SUMMARY`: rows written per study, counted by the participant's study through
   `participant_ordinal`.
8. Commit, then log one warning per skip reason (count, up to 5 example ids) and a line per
   study; write `summary.json`.

## The statement

`CONDITION.statement` is `"WITH" + HEAD_SQL + "," + EVENT_TAIL_SQL`: `HEAD_SQL`
(condition.py) reads, checks and maps the Condition fields and ends with the CTEs
`classified` and `candidates`; `EVENT_TAIL_SQL` (event.py) does the rest, the same for
every event class. The contract between the two is in event.py's docstring.

Parameters:

| Parameter | Type | Content |
|---|---|---|
| `%(release)s` | text | release folder name |
| `%(lines)s` | text[] | the batch's lines, in file order |
| `%(files)s` | text[] | each line's file name, without folders (parallel to `lines`) |
| `%(conflicted)s` | text[] | ids already known to have differing copies |
| `%(source_class)s` | text | `Condition` |
| `%(age_start_slot)s` | text | `age_at_condition_start` |

CTEs, in order (the first five are `HEAD_SQL`, the rest `EVENT_TAIL_SQL`):

| CTE | Does |
|---|---|
| `source` | `unnest(lines, files) WITH ORDINALITY`; `text::jsonb`. A line that isn't JSON makes the statement fail (the batch is then retried line by line). |
| `fields` | the raw `jsonb` of each slot, plus `n_start`/`n_end` as `numeric` when they are JSON numbers. On a JSON value that isn't an object, `->` gives NULL, so such a line ends up `with no id`. |
| `scalars` | each slot's text when it is a string, number or boolean and not blank (`!~ '^\s*$'`), else NULL. Not trimmed. |
| `classified` | the first problem, as a `CASE` in `condition_event.sql`'s order (with the two id checks first), and the participant's `ordinal` (LEFT JOIN). |
| `candidates` | rows without a problem, mapped to the final column values (`N/A` defaults, ages cast to integer, `NULL::numeric`/`NULL::text` for the value columns Condition doesn't have), and `notes`: a `text[]` of things to count (`with no condition_concept (written as N/A)`, `with no relationship_to_participant (written as N/A)`). |
| `keyed` | `candidates` plus `content`: a `jsonb_build_array` of the columns compared between copies: `source_class`, provenance, ordinal, visit, both ages, concept, status, relationship, `value_numeric`, `value_operator`, `unit`. |
| `existing` | rows already in `hm.event` for the release with the same ids, from earlier batches or another class, with the same `content` shape built from the table's columns (including `source_class`). |
| `conflicts` | ids with more than one distinct `content` in the batch, or whose `content` differs from an existing row, or that are in `%(conflicted)s`. |
| `removed` | `DELETE` of the release's **Condition** rows whose id is in `conflicts` (an earlier copy already written). `RETURNING` id and `source_file`. |
| `firsts` | per new id (not conflicting, not existing), its first line in the batch (`DISTINCT ON (id) ... ORDER BY id, number`). |
| `written` | `INSERT INTO hm.event` from `firsts`. Nothing reads it: a data-modifying CTE runs anyway. |
| `outcomes` | each line's problem (its own, or the conflict message) and outcome. |

The final `SELECT` returns one row per line, plus one per removed row:

| Column | Meaning |
|---|---|
| `number` | the line's position in the batch (1-based); NULL for a `removed` row |
| `id` | the record id, when there is one |
| `problem` | the reason it was skipped, without the "skipped: Condition record" prefix |
| `outcome` | `written`, `duplicate` (identical to a row already there or an earlier line in the batch), `skipped`, or `removed` |
| `notes` | `text[]`, the line's `candidates.notes` when it was written or a duplicate; empty otherwise |
| `removed_file` | for a `removed` row: the `source_file` it was written from |

All CTEs see the same snapshot, so `existing` doesn't see this statement's own DELETE or
INSERT; they touch disjoint ids, so that is consistent.

`%` doesn't appear in the SQL other than in placeholders; a literal one would have to be
written `%%` (psycopg parameters).

## Duplicates and conflicts: how they differ from condition_event.sql

`condition_event.sql` sees all records at once (`GROUP BY id, data` over the table), so
it can skip every version of an id with differing content before writing anything. The
loader streams, so:

- **Comparison is on the written columns**, not the whole record: `existing` can only be
  compared on what `hm.event` stores. Within a batch it would be possible to compare the
  whole `jsonb`, but then the result would depend on batch boundaries, so both use `content`.
  Consequence: copies differing only in unloaded fields (`condition_severity`,
  `associated_evidence`, key order, whitespace) are identical here, but would be
  "different content" in the SQL file.
- **A copy already written is deleted again** (`removed`) when a differing one arrives, and
  its id goes into `_Loader.conflicted`, which is passed to every later batch, so a third
  copy, identical to the first, is skipped too. End state: no row for that id, the same as
  the SQL file.
- **Identical copies keep the first file read.** Files are read study by study, then by
  name (`sorted()` of paths, which is case-insensitive on Windows); the SQL file takes the
  first in byte order of the full path. They agree unless file names differ only in case.
- `source_file` is the file name only (`Path.name`), like the SQL file's
  `regexp_replace(file_path, '^.*[/\\]', '')`.
- An id clash with **another class's row** counts as a conflict (`source_class` is part of
  `content`); `removed` deletes only Condition rows, so the other row is kept and the
  Condition is skipped. The SQL file would have failed on the primary key.
- Additions: a missing or non-scalar `id`, and a line that isn't JSON or isn't an object.
  These can't occur in the table-based script.
- The SQL file reports through `RAISE WARNING`/`NOTICE`; here every skipped line is also
  logged with its file, line and text.

Memory: one batch of lines, plus the `conflicted` set (one string per id with differing
copies). The set is sent with every batch, so a release with very many conflicting ids
would make each statement larger; with current data it is empty.

## Python side (`_Loader`)

- `_insert(lines)` runs the statement and only then processes its rows. If the statement
  fails, `insert_with_fallback` rolls back the batch's savepoint and calls `_insert` with one
  line at a time, so nothing is counted or logged twice: counting happens only for the
  attempt that succeeded.
- `skipped` lines are logged with `log_line_failure(..., table="event")`:
  `{"release", "study", "class", "file", "line", "id", "error", "sqlstate": null, "text"}`.
- `removed` rows are logged directly with `run_log.record_failure` (no line or text; `file`
  is the stored file name). They are counted in the study being loaded when the conflicting
  copy arrives, which may differ from the study of the removed row.
- A line the database rejects (`_failed`) is logged with `error_details(e)` (message and
  SQLSTATE, e.g. `22P02` for invalid JSON) and counted as `failed`. A lost connection
  (`OperationalError`, `InterfaceError`) isn't a record failure: it is re-raised and the
  transaction rolls back.
- `problems` counts each reason across the release, including `removed` rows and
  `rejected by the database`; `examples` keeps up to `EXAMPLES` (5) ids per reason.
- `notes` are counted per study by message.

Result types:

- `EventCounts` per study: `lines`, `written`, `duplicates`, `skipped`, `removed`,
  `failed`, `notes` (message -> count); `failures = skipped + removed + failed`.
- `EventLoadResult`: `release`, `class_name`, `run_dir`, `replaced`, `studies`, `problems`,
  `failed_logs`; `written`, `failures`, `to_dict()` (what `summary.json` holds, plus
  `finished_at`).

`written` comes from the table at the end, not from the statement's rows, so it is right
after removals. As a check, per release:
`lines = written + removed + duplicates + skipped + failed` (in the test, study A:
13 = 2 + 2 + 1 + 7 + 1). Per study it holds too, unless the participant's study differs
from the file's or a removal crossed studies.

## Tests

`tests/test_database.py::test_load_condition` (needs PostgreSQL at `PGHOST:PGPORT`, default
localhost:5431, as postgres) builds a `TEST-COND` release:

- `load_conditions` before `load_participants`: `LoaderError`.
- Study A, batch size 2, covering: a full record (ages, `200.0` accepted as 200), blank
  concept and null relationship (`N/A`), an identical copy in a later batch (`duplicate`),
  differing copies in consecutive batches (first written, then `removed`; both for `c3` and
  `c4`), a third copy of a conflicting id, a non-whole age, an unknown participant, a line
  that isn't JSON (`22P02`), no id, and a list where one value belongs.
- Study B: differing copies in the same batch (both skipped, none written).
- The exact `hm.event` rows, the counts, the number of `event.failed.jsonl` entries, and a
  rerun that replaces exactly the Condition rows and leaves participants alone.

`test_load_repository_release` doesn't load Conditions; the full releases were checked by
hand (V1: 5,000 events, V2: 22,664, none skipped, matching the line counts).

## Performance

- Each line is parsed once, by the server. A batch is one statement and one savepoint;
  the per-transaction subtransaction note in README-dev.md applies.
- `existing` and `removed` use the primary key `(release, source_record_id)`; the
  participant lookup uses `UNIQUE (release, participant_id)` on `participant_ordinal`.
- The initial DELETE of a large release's Condition rows is a plain DELETE on the
  release's partition of `hm.event`; other classes share the partition, so it can't be
  truncated.

## Extending to other event classes

DrugExposure (`loaders/drug_exposure.py`), MeasurementObservation
(`loaders/measurement_observation.py`) and Procedure (`loaders/procedure.py`, from the model,
with no SQL file) have been ported this way. Also add the class to `EVENT_STEPS` in
`loaders/load_all.py`. To port a class:

1. Copy `drug_exposure.py`; change the slot names in `fields`/`scalars`, the checks in
   `classified` (in the SQL file's order, after the two id checks), the column mapping and
   `notes` in `candidates`, and the `EventClass(class_name, age_start_slot)`.
2. Leave `EVENT_TAIL_SQL` and `load_events()` alone. `candidates` must give every
   column of the contract (event.py's docstring), with a typed NULL (`NULL::text`,
   `NULL::numeric`, `NULL::integer`) for the ones the class doesn't have. The contract
   covers every column of `hm.event`; a new column would be added to `candidates` in every
   class, to `content` in `keyed` and `existing`, and to the INSERT.
3. Add the `EventClass` to `EVENT_CLASSES` in `cli.py` and remove it from
   `NOT_IMPLEMENTED_CLASSES`; export the load function from `__init__.py`; add a database
   test; document the differences from the SQL file.
