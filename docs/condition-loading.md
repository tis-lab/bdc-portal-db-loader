# Loading Conditions

`load-condition` loads the Condition records of a release into the `hm.event` table of
`bdc_dp_hm_index`, one row per record. It writes the same rows as
`db/sql/condition_event.sql`, but reads the release files directly instead of a
`json_object` table.

Developer details: [condition-loading-dev.md](condition-loading-dev.md).

## Before you start

1. The databases exist and are set up (`db-bootstrap`, `db-setup`).
2. **The release's participants are loaded** (`load-participant` for the same release).
   Each Condition is attached to its participant's ordinal, so `load-condition` stops,
   writing nothing, if the release has no participants.
3. Run `load-participant` again only if you mean to: it starts the release over and drops
   everything loaded for it, Conditions included. Run `load-condition` again afterwards.

## Running it

```sh
uv run db-loader load-participant --release data/release/2026-12-11-SYNTH-V2
uv run db-loader load-condition   --release data/release/2026-12-11-SYNTH-V2
```

`--release` is the path of the release's folder, absolute or relative to the current
directory (e.g. `data/release/2026-12-11-SYNTH-V2`, `.` from inside it, or
`D:\releases\2026-12-11-SYNTH-V2`). The folder's name, the path's last segment, is the
release name in the database, so it must be 1-31 letters, digits, `.`, `_` or `-`,
starting with a letter or digit. A symbolic link is not followed: its own name is used.

| Option | Environment | Default | |
|---|---|---|---|
| `--host` | `PGHOST` | `localhost` | |
| `--port` | `PGPORT` | `5431` | |
| `--user` | `BDC_LOAD_USER` | `rebuild_job` | the role that loads data |
| `--password` | `BDC_LOAD_PASSWORD`, then `PGPASSWORD` | `postgres` | development default |
| `--release` | `BDC_RELEASE` | required | the release's folder, absolute or relative to the current directory; its name is the release name |
| `--batch-size` | `BDC_BATCH_SIZE` | `1000` | lines sent to the database per statement |
| `--log-dir` | `BDC_LOG_DIR` | `logs` | each run gets its own folder in it |

From Python (e.g. an Azure Function):

```python
from bdc_portal_db_loader import ConnectionSettings, load_conditions

result = load_conditions(
    ConnectionSettings(host="...", port=5432, user="rebuild_job", password="..."),
    "/data/release/2026-12-11-SYNTH-V2",   # the release's folder; its name is the release
    log_dir="/tmp/logs",
)
print(result.written, result.failures)
print(result.to_dict())          # the same content as summary.json
```

## Which files are read

```
<release folder>/<study>/harmonized/<prefix>Condition<suffix>.jsonl   (or .json)
```

- The prefix (e.g. `SYNTH-`, `SYNTH1-`) and a suffix starting with `--` (e.g. `--data`)
  are optional, so both `SYNTH-Condition.jsonl` (V2) and `SYNTH1-Condition--data.jsonl`
  (V1) are read. `.tsv` and `.yaml` copies are ignored.
- One JSON object per line; blank lines are skipped.
- Every study of the release is loaded, studies in folder-name order, then files in name
  order. A study without a `harmonized` folder or a Condition file is skipped with a warning.
  If no study has one, the load warns, removes the release's Condition rows and writes none.

## What is written

One `hm.event` row per Condition record:

| Column | From the record | Notes |
|---|---|---|
| `release` | the release folder name | |
| `source_record_id` | `id` | required: a record without one is skipped |
| `source_class` | | always `Condition` |
| `source_file` | | the file name, without folders, e.g. `SYNTH-Condition.jsonl` |
| `record_provenance` | `condition_provenance` | |
| `ordinal` | `associated_participant` | the participant's ordinal in the release (from `load-participant`) |
| `visit_id` | `associated_visit` | |
| `age_start_days` | `age_at_condition_start` | must be a whole number |
| `age_end_days` | `age_at_condition_end` | must be a whole number |
| `age_start_slot` | | always `age_at_condition_start` |
| `concept` | `condition_concept` | `N/A` when missing |
| `status` | `condition_status` | `ABSENT` records are kept |
| `relationship` | `relationship_to_participant` | `N/A` when missing |
| `value_numeric`, `value_operator`, `unit` | | not used for Conditions (NULL) |

- Values are copied as they are: not trimmed, not recoded, not checked against the model's
  value sets. A value that is null, missing, or only blanks counts as missing.
- Other fields of the record (`condition_severity`, `associated_evidence`, ...) are not loaded.
- A participant is looked up by id across the whole release, not only in the record's study.

## Records that are skipped

A record is skipped, and the rest of the load goes on, when:

| Reason (as logged) | Example |
|---|---|
| `with no id` | `id` missing or blank, or the line is JSON but not an object |
| `with a bad id (not a single value)` | `"id": ["x"]` |
| `with a bad condition_provenance (not a single value)` | a list or object |
| `with a bad associated_visit (not a single value)` | |
| `with a bad age_at_condition_start (not a number)` | `"age_at_condition_start": "100"` |
| `with a bad age_at_condition_start (not a whole number)` | `1.5` (`200.0` is fine) |
| `with a bad age_at_condition_start (out of range)` | beyond the 32-bit integer range |
| the same three for `age_at_condition_end` | |
| `with a bad condition_concept (not a single value)` | `"condition_concept": ["HP:1"]` |
| `with a bad condition_status (not a single value)` | |
| `with a bad relationship_to_participant (not a single value)` | |
| `with a bad associated_participant (not a single value)` | |
| `with no participant_ordinal for associated_participant in this release` | an unknown or missing participant |
| `with different content in different records with the same id` | see below |
| `rejected by the database` | the line isn't valid JSON |

When a record has several problems, the first one in this order is reported.

### Records with the same id

- **Identical copies** are written once, from the first file read; the others are counted
  as duplicates, not as skipped.
- **Copies that differ** are all skipped, including a copy that was already written earlier
  in the load: it is taken out again and logged as `removed`. Copies are compared on the
  columns written, so two copies that differ only in a field that isn't loaded (e.g.
  `condition_severity`) count as identical.
- An id already used by another class's row in `hm.event` (e.g. a Procedure) makes the
  Condition count as a differing copy: it is skipped and the other row is left alone.

## Rerunning

- A rerun replaces the release's Condition rows; other classes' rows in `hm.event` stay.
  The run log warns how many rows it replaced.
- The load is one transaction: if it stops (an error, a lost connection, Ctrl+C), the
  release is left exactly as it was before the run.
- Only one load of a release runs at a time. A second one fails at once with
  `another load of release ... is running`.

## Output and logs

The command prints one line per study and a total:

```
  ARIC: 3027 Condition events
  ...
release 2026-12-11-SYNTH-V2: 22664 Condition events loaded, 0 skipped record(s); logs in logs\2026-...Z_load-condition
```

It exits with 0 when the load is committed, even if records were skipped; check the
skipped count. It exits with 1, writing nothing, when the release isn't found, has no
participants, or is being loaded by another run.

Each run gets a folder, kept across runs:

```
logs/<UTC time>_load-condition/
  run.log                                  everything the run logged
  summary.json                             the counts below
  bdc_dp_hm_index/hm/event.failed.jsonl    one line per skipped or removed record (only when there are any)
```

`run.log` has, per study, the lines sent and the events written, plus one warning per
skip reason with a count and up to 5 example ids, e.g.

```
WARNING skipped 2 Condition records with no participant_ordinal for associated_participant in this release (e.g. c6, c9)
INFO    A: 2 Condition events written, 10 skipped; 1 identical copies written once; 1 with no condition_concept (written as N/A)
```

`summary.json`, per study:

| Count | Meaning |
|---|---|
| `lines` | non-blank lines read |
| `written` | Condition rows in `hm.event` at the end, counted by the participant's study |
| `duplicates` | identical copies, not written again |
| `skipped` | records skipped for one of the reasons above |
| `removed` | copies written earlier and taken out when a differing copy turned up |
| `failed` | lines the database rejected (not JSON) |
| `notes` | counts by message: `with no condition_concept (written as N/A)`, `with no relationship_to_participant (written as N/A)` (written rows and identical copies) |

plus `class` (`Condition`), `written` and `failures` (skipped + removed + failed) for the release, `replaced`
(rows replaced from an earlier run), and `problems` (the count per reason).

An entry of `event.failed.jsonl`:

```json
{"release": "R", "study": "A", "class": "Condition", "file": "data/release/R/A/harmonized/SYNTH-Condition.jsonl",
 "line": 8, "id": "c6", "error": "skipped: Condition record with no participant_ordinal for associated_participant in this release",
 "sqlstate": null, "text": "{\"id\": \"c6\", ...}"}
```

A `removed` entry has the id and the file name it was written from, but no line or text.
A line the database rejected has the database's error message and `sqlstate` instead.

## Checking the result

```sql
-- Conditions per study
SELECT po.research_study_id, count(*)
FROM hm.event e
JOIN hm.participant_ordinal po USING (release, ordinal)
WHERE e.release = '2026-12-11-SYNTH-V2' AND e.source_class = 'Condition'
GROUP BY 1 ORDER BY 1;

-- Most common concepts and statuses
SELECT concept, status, count(*)
FROM hm.event
WHERE release = '2026-12-11-SYNTH-V2' AND source_class = 'Condition'
GROUP BY 1, 2 ORDER BY 3 DESC LIMIT 20;
```

The synthetic releases in `data/release` load completely: 5,000 Condition events for
`2026-11-15-SYNTH-V1` and 22,664 for `2026-12-11-SYNTH-V2`, none skipped.
