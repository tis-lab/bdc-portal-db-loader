# Processing (process-*): developer notes

How the `process-*` commands run `db/sql/synthetic`. User-facing behavior is in
[processing.md](processing.md).

## Where things are

| What | Where |
|---|---|
| Settings, notices, result sets | `src/bdc_portal_db_loader/process/common.py` |
| 01 | `process/refresh_index.py`: `REFRESH_INDEX` (the file's DO block), `refresh_index()` |
| 01 fast | `process/refresh_index_fast.py`: the same results, SQL for the set-based parts and Python for planning, decisions and noise; `refresh_index_fast()` |
| 02 | `process/refresh_catalog.py`: `PAYLOAD`, `CHECK_PUBLISHED`, study-label queries, `REFRESH_CATALOG` (the file's DO block), `REFRESH_CATALOG_RESULT`, `refresh_catalog()` |
| 03 | `process/verify_index.py`: `QUERIES` (the file's four), `verify_index()` |
| 04 | `process/audit_index_age.py`: `QUERIES` (the file's three, reading Participant files), `audit_index_age()` |
| process-all | `process/process_all.py`, using `loaders.load_all.run_steps()` (shared with load-all) |
| CLI | `cli.py`: the `process-*` commands, `_echo_result_set()` |
| Tests | `tests/test_unit.py::test_process_sql_matches_the_files`, `test_process_command_names_follow_the_files`; `tests/test_database.py::test_process_commands_match_the_sql_files`, `test_process_steps_are_independent_but_ordered` |

## Requirements and how they are met

| Requirement | How |
|---|---|
| Same results as the SQL files | The files' SQL is embedded: the DO blocks of 01 and 02, 02's closing SELECT, 03's and 04's queries, verbatim except for the two raw-records-table uses (01's optional study-label lookup is left out; 04's raw-records CTE reads the release's Participant lines). A unit test checks each against its file, so a change to a file fails the tests until the module is updated. A database test runs the files themselves (session settings, handoff copied as the comments say) and then the commands, on V1 with the same noise key, and compares every row 01 and 02 write, and the handoff. |
| Commands independent, in file order | No handoff between commands: 02 reads its input from `bdc_dp_hm_index` (below). Each command opens its own connections and transactions. |
| No local files besides the run logs; temporary tables not needed | Nothing is staged. Settings are `set_config(..., true)`; lines of release files are sent as `text[]` parameters. |
| Names | `process-` + the file name with `_` as `-`; a unit test derives them from the folder. |

The SQL files are not read at run time (an Azure deployment doesn't need `db/sql`); the
embedded copies are the ones that run, and the tests keep them identical to the files apart
from those two changes.

## How each file is run

### Settings, notices, timeouts

The files read inputs with `current_setting('synthetic.x')`. The commands set them with
`set_config(name, value, true)` inside their transaction (`common.set_local`), so they
end with it. An input not given is left unset, so the file's own check reports it (e.g.
"Set synthetic.noise_key ..."): the library's `confirm`, `accept_demo_republication` and
`noise_key` map to `synthetic.confirm`, `synthetic.accept_demo_republication` and
`synthetic.noise_key`; the CLI's prompt or `--yes` sets both confirmations. The noise key is
logged as `(hidden)`.

`SET LOCAL lock_timeout = '10s'` (01, 02) becomes `set_config('lock_timeout', ...)` with
`--lock-timeout`; 04's `SET LOCAL statement_timeout='60s'` becomes its `--statement-timeout`;
01 gets an optional `statement_timeout`. `RAISE NOTICE/WARNING` go through a psycopg notice
handler to the run log (`common.capture_notices`) and into the result's `notices`.

The embedded DO blocks contain `%` (RAISE formats, `%L`, `%8`): they are executed without
parameters, so psycopg passes them unchanged. Queries that take parameters have no `%`
other than placeholders.

### 01_refresh_index.sql

`BEGIN; SET LOCAL lock_timeout; DO $refresh$ ... $refresh$; COMMIT;` becomes one transaction:
the release lock the loads use (`lock_release`, so it fails at once during a load), the
settings, `REFRESH_INDEX`. The file's last statement formats the handoff for copying; the
command instead reads `synthetic.handoff` (session-level, set by the DO block) and keeps it
in the result (`handoff`, not written to `summary.json`) for its fingerprint, counts and
warnings.

### 02_refresh_catalog.sql: no handoff

The file reads `synthetic.payload`, which the user copies from 01's session. Everything in
it comes from `bdc_dp_hm_index` after 01 has committed, so 02 builds it itself, in a
`REPEATABLE READ READ ONLY` transaction under the release lock:

| Payload part | `PAYLOAD` reads (01's own queries, with `r` as `%(release)s`) |
|---|---|
| `core_fingerprint` | sha256 of the release's participant_ordinal, participant_attribute, event and release_check as JSON (01's `after_core`) |
| `studies` | distinct `research_study_id` of `participant_ordinal`, labels from `source_meta` (`%(meta)s`) |
| `terms` | ancestors in `term_closure` with an observed descendant in `event`, with the class |
| `closure` | `term_closure` rows between those terms |
| `availability` | listed studies of the single-term `public_summary` rows (written by 01) |
| `warnings` | 01's group_range warnings, recomputed (02 doesn't use them) |

`source_meta`: the study labels, from ResearchStudy files in the release folder
(`STUDY_META_FILES`; lines that aren't JSON objects with an id are ignored;
`find_class_files(..., warn_missing=False)`). Without them, the payload is exactly 01's
(the database test checks equality).

No raw-records table: the original 01 also looks up study labels in `dp_data.json_object`
when that table exists and can be read. The commands never touch that schema: the embedded
DO block leaves that lookup out (so its studies get default titles), the fast 01 passes no
labels, and 02 reads only the files. `test_the_package_reads_no_raw_records_table` fails if
`dp_data` or `json_object` appears anywhere in the package.

Guards (`CHECK_PUBLISHED`), because nothing proves 01 ran: the release must have
`public_summary` rows, and its terms must equal the single-term `public_summary` rows. The
first catches "01 never ran" and a `load-participant` since (which drops the partitions);
the second an event load that changed the terms. An event load that changes events without
changing the set of terms isn't detected; the fingerprint 02 logs then differs from 01's. Nor is a
`load-term-closure` run since 01, and that doesn't change the fingerprint either (see
[term-closure-loading-dev.md](term-closure-loading-dev.md#how-processing-uses-it)).

Then, in `bdc_dp_metadata`, one transaction: `lock_timeout`, `synthetic.payload`,
`REFRESH_CATALOG`, and the file's closing SELECT. 02 is re-runnable (its inserts are
`ON CONFLICT DO NOTHING`; availability is replaced).

The two databases commit separately: 01 can be committed while 02 fails; rerun 02 alone.

### 03_verify_index.sql

The four queries, verbatim, in one `READ ONLY` transaction with `synthetic.release` set (the
file runs the first in `BEGIN READ ONLY` and the others outside a transaction; one snapshot
for all four can only make them more consistent). Returned as `ResultSet`s.

### 04_audit_index_age.sql: Participant files instead of a raw-records table

The file reads raw Participant records from `dp_data.json_object` in its `source_records`
CTE (in both audit queries). The command's queries have that CTE, and only it, replaced:
the same columns (`DISTINCT j.id, j.data` of the release's participants) from
`unnest(%(lines)s::text[])`, parsing lines with `pg_input_is_valid` (PostgreSQL 16) so a line
that isn't JSON is ignored instead of failing. The lines are all the release's Participant
files' lines (`find_class_files`), held in memory and sent with each of the two queries.
The unit test compares the queries with the file's, that CTE aside. The database test
checks a clean V1 (every participant `MATCH_MISSING_AGE`) and one stored age made to differ
(`AGE_MISMATCH`).

Transaction as in the file: `REPEATABLE READ READ ONLY`, `statement_timeout` (default 60s).
The file ends with `ROLLBACK`; the command's read-only transaction ends with commit, which
changes nothing.

## Server memory: the core fingerprint

01_refresh_index.sql fingerprints the release's participant_ordinal, participant_attribute,
event and release_check rows by building one jsonb object of all of them
(`jsonb_object_agg` of `jsonb_agg(to_jsonb(row))`) and hashing its text, twice (before and
after). On V2 (87,281 events) that query takes the server process from 16 MB to 877 MB; a
server with little memory kills the process, and the client sees "server closed the
connection unexpectedly".

The commands compute the same fingerprint with `common.core_fingerprint`: each row's
`to_jsonb(row)::text` is streamed through a server-side cursor, 2,000 rows at a time, and
the same text (`{"event": [...], "release_check": [...], "participant_ordinal": [...],
"participant_attribute": [...]}`, keys in jsonb's order) is hashed as it arrives. Same hash
(tested against the snapshot query, and through the equality tests with the file); on V2
the fingerprint takes 0.6 s and 44 MB, and the whole fast step 01 peaks at 88 MB. Used by
`process-01-refresh-index-fast` (before and after, and for the handoff) and
`process-02-refresh-catalog` (`PAYLOAD` takes the fingerprint as `%(fingerprint)s`).

`process-01-refresh-index` (the plain one) runs the file's DO block, which still builds the
snapshot in memory: on a small server use the fast one.

## process-all and run_steps

`run_steps(command, release, log_dir, steps)` was taken out of `load_all()` so both use it:
each step gets the command's run folder as its `log_dir`, the first exception stops the
loop, and the result lists every step (`StepResult`) and those not run. process-all's
steps call the four functions with its options.

## Performance of 01, and process-01-refresh-index-fast

01 is a PL/pgSQL loop over the planned rows (1 overview + n terms + n(n-1)/2 pairs). A
profile of V2 (271 terms, 36,857 rows; progress notices added to a copy, rolled back) showed:

| Phase | V2 |
|---|---|
| checks, closure, term_member, populations | under 3 s |
| planning: a facet query per row, appended with `planned := planned || ...` | each 1,000 rows 1 s slower than the last: 10,000 rows in 56 s, 25,000 in 296 s, 28,000 in 397 s (about 10 minutes in all) |
| release decisions: each candidate against every atom with `INTERSECT`/`EXCEPT`; `released := released || ...` | not reached |

The cause is jsonb accumulation: a jsonb value is immutable, so each `||` copies it, and
the time grows with the square of the rows. `refresh_index_fast.py` keeps the results and
changes how they are computed:

| File (PL/pgSQL) | Fast (SQL + Python) |
|---|---|
| input checks with RAISE | the same checks and messages, as `LoaderError` |
| advisory lock, `LOCK TABLE ... SHARE`, core snapshot, the four data checks, self-edges, multi-class check, term_member, group_range, term limit | the same statements in SQL, in one transaction (aliases taken from the embedded DO block) |
| populations, then one facet query per population | members fetched once (`SINGLES`, `PARTICIPANTS`, `ATTRIBUTES`); pairs as set intersections; facet buckets by grouping each population's members' values |
| `candidates`/`released` as jsonb, appended | dicts keyed by the file's keys (sha256 of the members' jsonb text) |
| atoms as a jsonb array of arrays; per candidate, `INTERSECT` and `EXCEPT` with each atom | one label per participant (`Atoms`); per candidate, members counted per label, then the touched atoms relabelled. Same decision: no nonempty part under 10 |
| noise: hand-written HMAC-SHA256 in SQL | `hmac` with SHA-256 over the same message; the same signed first four bytes and `count + (h mod 7) - 3`, at least 10 |
| entry ids: md5 of jsonb text | md5 of `jsonb_text()`, which reproduces jsonb's text output (keys by length then bytes, `", "`, `": "`) |
| `INSERT` per row | one `COPY` |
| handoff | `refresh_catalog.PAYLOAD` without study labels, as the embedded DO block; warnings in the file's order |

What stays sequential, as in the file: the decisions run largest population first (then key),
phase 1 over the totals and phase 2 over the facet buckets of reported totals, because each
reported count refines the atoms for the next. The order, the keys and the deduplication
(identical member sets share one decision) are the file's.

Results: V1 in about 2 s (the file: 4 s), V2 in about 6 s (36,857 rows, 11 reported).

Equality: `test_refresh_index_fast_matches_the_sql_file` loads two generated releases (three
studies, a consent group shared by two of them, every demographic code, baseline ages
including 0 and the open top bin, terms from common to rare), runs the file's command and
the fast one with the same key, and compares every row of term_closure, term_member,
group_range and public_summary, the handoff, the counts and the warnings. It also asserts
that the releases reach REPORTED, BELOW_MIN_COUNT and WITHHELD, age-bin facets and a
warning, so the comparison covers every branch. V1 was compared the same way by hand.
V2 hasn't been compared: the file has never finished on it.

`test_refresh_index_fast_refuses_like_the_file` checks the refusals and their messages.

## Tests

- `test_process_sql_matches_the_files`: the embedded SQL against the files (DO blocks
  character for character; statements compared with whitespace normalized), and that source
  files changes only the raw-record CTE.
- `test_process_command_names_follow_the_files`: `process-` + file names.
- `test_process_commands_match_the_sql_files` (V1): files first, then commands; identical
  `hm` rows, catalog rows and handoff; 01's refusals (no confirmation, no noise key); 02
  re-runnable; 03's titles and counts; 04 clean, then with one mismatched age.
- `test_refresh_index_fast_matches_the_sql_file`, `test_refresh_index_fast_refuses_like_the_file`:
  see above.
- `test_process_steps_are_independent_but_ordered` (a small release with a ResearchStudy
  file): 02 refused before 01; process-all runs all four; the study label comes from the
  file; a failing step 01 (`max_terms`) stops process-all; 02 refused after an event change
  until 01 runs again.
