# Loading MeasurementObservations

`load-measurement-observation` loads the MeasurementObservation records of a release into
the `hm.event` table of `bdc_dp_hm_index`, one row per record, with the observation's
numeric value, operator and unit. It writes the same rows as
`db/sql/measurement_observation_event.sql`, but reads the release files directly instead
of a `json_object` table. It works the same way as [load-condition](condition-loading.md)
and [load-drug-exposure](drug-exposure-loading.md).

Developer details: [measurement-observation-loading-dev.md](measurement-observation-loading-dev.md).

## Before you start

1. The databases exist and are set up (`db-bootstrap`, `db-setup`).
2. **The release's participants are loaded** (`load-participant` for the same release).
   Each observation is attached to its participant's ordinal, so the load stops, writing
   nothing, if the release has no participants.
3. The event loads (`load-condition`, `load-drug-exposure`, `load-measurement-observation`,
   `load-procedure`) are independent: run them in any order. Each replaces only its own class's rows.
4. Run `load-participant` again only if you mean to: it starts the release over and drops
   everything loaded for it, observations included. Run the event loads again afterwards.

## Running it

```sh
uv run db-loader load-participant             --release data/release/2026-12-11-SYNTH-V2
uv run db-loader load-measurement-observation --release data/release/2026-12-11-SYNTH-V2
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
from bdc_portal_db_loader import ConnectionSettings, load_measurement_observations

result = load_measurement_observations(
    ConnectionSettings(host="...", port=5432, user="rebuild_job", password="..."),
    "/data/release/2026-12-11-SYNTH-V2",   # the release's folder; its name is the release
    log_dir="/tmp/logs",
)
print(result.written, result.failures)
print(result.to_dict())          # the same content as summary.json
```

## Which files are read

```
<release folder>/<study>/harmonized/<prefix>MeasurementObservation<suffix>.jsonl   (or .json)
```

- The prefix (e.g. `SYNTH-`, `SYNTH1-`) and a suffix starting with `--` (e.g. `--data`)
  are optional, so both `SYNTH-MeasurementObservation.jsonl` (V2) and
  `SYNTH1-MeasurementObservation--data.jsonl` (V1) are read. `.tsv` and `.yaml` copies are
  ignored.
- `MeasurementObservationSet` files (in V1) are a different class and are **not** read.
- One JSON object per line; blank lines are skipped.
- Every study of the release is loaded, studies in folder-name order, then files in name
  order. A study without a `harmonized` folder or a MeasurementObservation file is skipped
  with a warning. If no study has one, the load warns, removes the release's MeasurementObservation rows and
  writes none.

## What is written

One `hm.event` row per MeasurementObservation record:

| Column | From the record | Notes |
|---|---|---|
| `release` | the release folder name | |
| `source_record_id` | `id` | required: a record without one is skipped |
| `source_class` | | always `MeasurementObservation` |
| `source_file` | | the file name, without folders |
| `ordinal` | `associated_participant` | the participant's ordinal in the release (from `load-participant`) |
| `visit_id` | `associated_visit` | |
| `age_start_days` | `age_at_observation` | must be a whole number |
| `age_start_slot` | | always `age_at_observation` |
| `concept` | `observation_type` | `N/A` when missing |
| `value_numeric` | `value_quantity.value_decimal`, else `value_quantity.value_integer` | kept exactly: `5.40` stays `5.40` |
| `value_operator` | `value_quantity.operator` | as written, e.g. `LESS_THAN` |
| `unit` | `value_quantity.unit` | as written, e.g. `mg/dL` |
| `record_provenance`, `age_end_days`, `status`, `relationship` | | NULL |

- An observation whose value isn't a number is still written, with `value_numeric` NULL:
  a `value_quantity` with only `value_concept` or a unit, a `value_enum` or `value_boolean`
  instead of a quantity, or no value at all. Its unit and operator are still written.
- When both `value_decimal` and `value_integer` are given and differ, the decimal is
  written and the record is counted in the notes.
- Values are copied as they are: not trimmed, not recoded, not checked against the model's
  value sets, units not converted. A value that is null, missing, or only blanks counts as
  missing.
- Other fields (`method_type`, `qualifier`, `body_position`, `body_site`, `measured_by`,
  `value_enum`, `value_boolean`, `value_concept`, `range_low`, `range_high`,
  `associated_assay`, `context`) have no column and are not loaded.
- A participant is looked up by id across the whole release, not only in the record's study.

## Records that are skipped

A record is skipped, and the rest of the load goes on, when:

| Reason (as logged) | Example |
|---|---|
| `with no id` | `id` missing or blank, or the line is JSON but not an object |
| `with a bad id (not a single value)` | `"id": ["x"]` |
| `with a bad associated_visit (not a single value)` | a list or object |
| `with a bad age_at_observation (not a number)` | `"age_at_observation": "100"` |
| `with a bad age_at_observation (not a whole number)` | `1.5` (`100.0` is fine) |
| `with a bad age_at_observation (out of range)` | beyond the 32-bit integer range |
| `with a bad observation_type (not a single value)` | `["OMOP:1"]` |
| `with a bad value_quantity (not an object)` | `"value_quantity": [1]` or `5` |
| `with a bad value_quantity.value_decimal (not a number)` | `{"value_decimal": "5"}` |
| `with a bad value_quantity.value_integer (not a number)` | `{"value_integer": "7"}` |
| `with a bad value_quantity.value_integer (not a whole number)` | `{"value_integer": 2.5}` |
| `with a bad value_quantity.operator (not a single value)` | `{"operator": ["<"]}` |
| `with a bad value_quantity.unit (not a single value)` | `{"unit": {"code": "mg"}}` |
| `with a bad associated_participant (not a single value)` | |
| `with no participant_ordinal for associated_participant in this release` | an unknown or missing participant |
| `with different content in different records with the same id` | see below |
| `rejected by the database` | the line isn't valid JSON |

When a record has several problems, the first one in this order is reported. A bad value
in a field that isn't loaded (e.g. `range_low`) doesn't skip a record.

### Records with the same id

- **Identical copies** are written once, from the first file read; the others are counted
  as duplicates, not as skipped.
- **Copies that differ** are all skipped, including a copy that was already written earlier
  in the load: it is taken out again and logged as `removed`.
- Copies are compared on the columns written. Two copies that differ only in a field that
  isn't loaded (e.g. `method_type`) count as identical, and numbers are compared by value,
  so `5.4` and `5.40` are the same; the first copy's form is kept. A different unit or
  operator makes the copies differ.
- An id already used by another class's row in `hm.event` makes the observation count as a
  differing copy: it is skipped and the other row is left alone.

## Rerunning

- A rerun replaces the release's MeasurementObservation rows; other classes' rows in
  `hm.event` stay. The run log warns how many rows it replaced.
- The load is one transaction: if it stops (an error, a lost connection, Ctrl+C), the
  release is left exactly as it was before the run.
- Only one load of a release runs at a time. A second one fails at once with
  `another load of release ... is running`.

## Output and logs

The command prints one line per study and a total:

```
  ARIC: 7542 MeasurementObservation events
  ...
release 2026-12-11-SYNTH-V2: 39352 MeasurementObservation events loaded, 0 skipped record(s); logs in logs\2026-...Z_load-measurement-observation
```

It exits with 0 when the load is committed, even if records were skipped; check the
skipped count. It exits with 1, writing nothing, when the release isn't found, has no
participants, or is being loaded by another run.

Each run gets a folder, kept across runs:

```
logs/<UTC time>_load-measurement-observation/
  run.log                                  everything the run logged
  summary.json                             the counts below
  bdc_dp_hm_index/hm/event.failed.jsonl    one line per skipped or removed record (only when there are any)
```

`run.log` has, per study, the lines sent and the events written, plus one warning per
skip reason with a count and up to 5 example ids, e.g.

```
WARNING skipped 1 MeasurementObservation records with a bad value_quantity (not an object) (e.g. m6)
INFO    A: 5 MeasurementObservation events written, 7 skipped; 1 identical copies written once; 1 with no observation_type (written as N/A); 1 with value_quantity.value_decimal and value_integer different (value_decimal written)
```

`summary.json` has `class` (`MeasurementObservation`), `written` and `failures` (skipped +
removed + failed) for the release, `replaced` (rows replaced from an earlier run),
`problems` (the count per reason), and per study:

| Count | Meaning |
|---|---|
| `lines` | non-blank lines read |
| `written` | MeasurementObservation rows in `hm.event` at the end, counted by the participant's study |
| `duplicates` | identical copies, not written again |
| `skipped` | records skipped for one of the reasons above |
| `removed` | copies written earlier and taken out when a differing copy turned up |
| `failed` | lines the database rejected (not JSON) |
| `notes` | counts by message: `with no observation_type (written as N/A)`, `with value_quantity.value_decimal and value_integer different (value_decimal written)` (written rows and identical copies) |

An entry of `event.failed.jsonl`:

```json
{"release": "R", "study": "A", "class": "MeasurementObservation", "file": "data/release/R/A/harmonized/SYNTH-MeasurementObservation.jsonl",
 "line": 7, "id": "m6", "error": "skipped: MeasurementObservation record with a bad value_quantity (not an object)",
 "sqlstate": null, "text": "{\"id\": \"m6\", ...}"}
```

A `removed` entry has the id and the file name it was written from, but no line or text.
A line the database rejected has the database's error message and `sqlstate` instead.

## Checking the result

```sql
-- Observations per study, and how many have a number
SELECT po.research_study_id, count(*), count(e.value_numeric) AS numeric_values
FROM hm.event e
JOIN hm.participant_ordinal po USING (release, ordinal)
WHERE e.release = '2026-12-11-SYNTH-V2' AND e.source_class = 'MeasurementObservation'
GROUP BY 1 ORDER BY 1;

-- Value ranges per observation type and unit
SELECT concept, unit, count(*), min(value_numeric), max(value_numeric)
FROM hm.event
WHERE release = '2026-12-11-SYNTH-V2' AND source_class = 'MeasurementObservation'
  AND value_numeric IS NOT NULL
GROUP BY 1, 2 ORDER BY 3 DESC LIMIT 20;

-- Values given with an operator (e.g. below a detection limit)
SELECT concept, value_operator, value_numeric, unit
FROM hm.event
WHERE release = '2026-11-15-SYNTH-V1' AND value_operator IS NOT NULL;
```

The synthetic releases in `data/release` load completely, none skipped:

| Release | Events | With `value_numeric` | With `unit` | With `value_operator` |
|---|---|---|---|---|
| `2026-11-15-SYNTH-V1` | 30,648 | 28,140 | 28,275 | 5 |
| `2026-12-11-SYNTH-V2` | 39,352 | 568 | 38,414 | 0 |

Most of V2's observations have a `value_quantity` with a unit but no number (36,886 of
39,352), with the value itself in `value_enum` or `value_boolean`; those rows get a unit
and no `value_numeric`. Neither release has a `value_integer`.
