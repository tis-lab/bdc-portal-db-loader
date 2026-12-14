# Loading DrugExposures

`load-drug-exposure` loads the DrugExposure records of a release into the `hm.event` table
of `bdc_dp_hm_index`, one row per record. It writes the same rows as
`db/sql/drug_exposure_event.sql`, but reads the release files directly instead of a
`json_object` table. It works the same way as [load-condition](condition-loading.md).

Developer details: [drug-exposure-loading-dev.md](drug-exposure-loading-dev.md).

## Before you start

1. The databases exist and are set up (`db-bootstrap`, `db-setup`).
2. **The release's participants are loaded** (`load-participant` for the same release).
   Each DrugExposure is attached to its participant's ordinal, so `load-drug-exposure`
   stops, writing nothing, if the release has no participants.
3. `load-condition` and `load-drug-exposure` are independent: run them in either order.
   Each replaces only its own class's rows.
4. Run `load-participant` again only if you mean to: it starts the release over and drops
   everything loaded for it, DrugExposures included. Run `load-drug-exposure` again afterwards.

## Running it

```sh
uv run db-loader load-participant   --release data/release/2026-12-11-SYNTH-V2
uv run db-loader load-drug-exposure --release data/release/2026-12-11-SYNTH-V2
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
from bdc_portal_db_loader import ConnectionSettings, load_drug_exposures

result = load_drug_exposures(
    ConnectionSettings(host="...", port=5432, user="rebuild_job", password="..."),
    "/data/release/2026-12-11-SYNTH-V2",   # the release's folder; its name is the release
    log_dir="/tmp/logs",
)
print(result.written, result.failures)
print(result.to_dict())          # the same content as summary.json
```

## Which files are read

```
<release folder>/<study>/harmonized/<prefix>DrugExposure<suffix>.jsonl   (or .json)
```

- The prefix (e.g. `SYNTH-`, `SYNTH1-`) and a suffix starting with `--` (e.g. `--data`)
  are optional, so both `SYNTH-DrugExposure.jsonl` (V2) and
  `SYNTH1-DrugExposure--data.jsonl` (V1) are read. `.tsv` and `.yaml` copies are ignored.
- One JSON object per line; blank lines are skipped.
- Every study of the release is loaded, studies in folder-name order, then files in name
  order. A study without a `harmonized` folder or a DrugExposure file is skipped with a warning.
  If no study has one, the load warns, removes the release's DrugExposure rows and writes none.

## What is written

One `hm.event` row per DrugExposure record:

| Column | From the record | Notes |
|---|---|---|
| `release` | the release folder name | |
| `source_record_id` | `id` | required: a record without one is skipped |
| `source_class` | | always `DrugExposure` |
| `source_file` | | the file name, without folders, e.g. `SYNTH-DrugExposure.jsonl` |
| `record_provenance` | `exposure_provenance` | |
| `ordinal` | `associated_participant` | the participant's ordinal in the release (from `load-participant`) |
| `visit_id` | `associated_visit` | |
| `age_start_days` | `age_at_exposure_start` | must be a whole number |
| `age_end_days` | `age_at_exposure_end` | must be a whole number; never filled in from the start age |
| `age_start_slot` | | always `age_at_exposure_start` |
| `concept` | `drug_concept` | `N/A` when missing |
| `status` | `exposure_status` | `ABSENT` records are kept |
| `relationship`, `value_numeric`, `value_operator`, `unit` | | NULL |

- Values are copied as they are: not trimmed, not recoded, not checked against the model's
  value sets. A value that is null, missing, or only blanks counts as missing.
- `refills`, `quantity`, `days_supply`, `sig` and `route_concept` have no column and are not
  loaded.
- A participant is looked up by id across the whole release, not only in the record's study.

## Records that are skipped

A record is skipped, and the rest of the load goes on, when:

| Reason (as logged) | Example |
|---|---|
| `with no id` | `id` missing or blank, or the line is JSON but not an object |
| `with a bad id (not a single value)` | `"id": ["x"]` |
| `with a bad exposure_provenance (not a single value)` | a list or object |
| `with a bad associated_visit (not a single value)` | |
| `with a bad age_at_exposure_start (not a number)` | `"age_at_exposure_start": "10"` |
| `with a bad age_at_exposure_start (not a whole number)` | `1.5` (`10.0` is fine) |
| `with a bad age_at_exposure_start (out of range)` | beyond the 32-bit integer range |
| the same three for `age_at_exposure_end` | |
| `with a bad drug_concept (not a single value)` | `"drug_concept": ["RXNORM:1"]` |
| `with a bad exposure_status (not a single value)` | |
| `with a bad associated_participant (not a single value)` | |
| `with no participant_ordinal for associated_participant in this release` | an unknown or missing participant |
| `with different content in different records with the same id` | see below |
| `rejected by the database` | the line isn't valid JSON |

When a record has several problems, the first one in this order is reported. A bad
`route_concept` or `quantity` doesn't skip a record: those fields aren't read.

### Records with the same id

- **Identical copies** are written once, from the first file read; the others are counted
  as duplicates, not as skipped.
- **Copies that differ** are all skipped, including a copy that was already written earlier
  in the load: it is taken out again and logged as `removed`. Copies are compared on the
  columns written, so two copies that differ only in a field that isn't loaded (e.g.
  `route_concept`) count as identical.
- An id already used by another class's row in `hm.event` (e.g. a Condition) makes the
  DrugExposure count as a differing copy: it is skipped and the other row is left alone.

## Rerunning

- A rerun replaces the release's DrugExposure rows; other classes' rows in `hm.event`
  stay. The run log warns how many rows it replaced.
- The load is one transaction: if it stops (an error, a lost connection, Ctrl+C), the
  release is left exactly as it was before the run.
- Only one load of a release runs at a time. A second one fails at once with
  `another load of release ... is running`.

## Output and logs

The command prints one line per study and a total:

```
  ARIC: 1558 DrugExposure events
  ...
release 2026-12-11-SYNTH-V2: 23072 DrugExposure events loaded, 0 skipped record(s); logs in logs\2026-...Z_load-drug-exposure
```

It exits with 0 when the load is committed, even if records were skipped; check the
skipped count. It exits with 1, writing nothing, when the release isn't found, has no
participants, or is being loaded by another run.

Each run gets a folder, kept across runs:

```
logs/<UTC time>_load-drug-exposure/
  run.log                                  everything the run logged
  summary.json                             the counts below
  bdc_dp_hm_index/hm/event.failed.jsonl    one line per skipped or removed record (only when there are any)
```

`run.log` has, per study, the lines sent and the events written, plus one warning per
skip reason with a count and up to 5 example ids, e.g.

```
WARNING skipped 1 DrugExposure records with a bad age_at_exposure_end (not a number) (e.g. d3)
INFO    study_one: 500 DrugExposure events written, 0 skipped; 411 with no drug_concept (written as N/A)
```

`summary.json` has `class` (`DrugExposure`), `written` and `failures` (skipped + removed +
failed) for the release, `replaced` (rows replaced from an earlier run), `problems` (the
count per reason), and per study:

| Count | Meaning |
|---|---|
| `lines` | non-blank lines read |
| `written` | DrugExposure rows in `hm.event` at the end, counted by the participant's study |
| `duplicates` | identical copies, not written again |
| `skipped` | records skipped for one of the reasons above |
| `removed` | copies written earlier and taken out when a differing copy turned up |
| `failed` | lines the database rejected (not JSON) |
| `notes` | counts by message: `with no drug_concept (written as N/A)` (written rows and identical copies) |

An entry of `event.failed.jsonl`:

```json
{"release": "R", "study": "A", "class": "DrugExposure", "file": "data/release/R/A/harmonized/SYNTH-DrugExposure.jsonl",
 "line": 4, "id": "d3", "error": "skipped: DrugExposure record with a bad age_at_exposure_end (not a number)",
 "sqlstate": null, "text": "{\"id\": \"d3\", ...}"}
```

A `removed` entry has the id and the file name it was written from, but no line or text.
A line the database rejected has the database's error message and `sqlstate` instead.
Condition and DrugExposure runs write to the same file name, `event.failed.jsonl`, but each
in its own run folder; the `class` field tells them apart.

## Checking the result

```sql
-- DrugExposures per study
SELECT po.research_study_id, count(*)
FROM hm.event e
JOIN hm.participant_ordinal po USING (release, ordinal)
WHERE e.release = '2026-12-11-SYNTH-V2' AND e.source_class = 'DrugExposure'
GROUP BY 1 ORDER BY 1;

-- Most common drugs and statuses; N/A is a missing drug_concept
SELECT concept, status, count(*)
FROM hm.event
WHERE release = '2026-12-11-SYNTH-V2' AND source_class = 'DrugExposure'
GROUP BY 1, 2 ORDER BY 3 DESC LIMIT 20;

-- Events of every class in the release
SELECT source_class, count(*) FROM hm.event WHERE release = '2026-12-11-SYNTH-V2' GROUP BY 1;
```

The synthetic releases in `data/release` load completely, none skipped:

| Release | DrugExposure events | With no `drug_concept` (`N/A`) |
|---|---|---|
| `2026-11-15-SYNTH-V1` | 1,000 | 801 (411 in study_one, 390 in study_two) |
| `2026-12-11-SYNTH-V2` | 23,072 | 0 |
