# MeasurementObservation loading: developer notes

How `load-measurement-observation` is built. User-facing behavior is in
[measurement-observation-loading.md](measurement-observation-loading.md); the project-wide
design is in [README-dev.md](../README-dev.md).

load-measurement-observation is the third class loaded into `hm.event`. It shares all of
its machinery with load-condition and load-drug-exposure (`loaders/event.py`); only the
class's SQL head differs. The shared parts (the load's steps, `EVENT_TAIL_SQL`, duplicate
and conflict handling, `_Loader`, result types, performance) are described in
[condition-loading-dev.md](condition-loading-dev.md) and apply unchanged, with
`MeasurementObservation` for `Condition`. This document covers what is specific to
MeasurementObservation, and the value columns it added to the shared contract.

## Where things are

| What | Where |
|---|---|
| MeasurementObservation SQL (`HEAD_SQL`: fields, checks, mapping), `MEASUREMENT_OBSERVATION`, `load_measurement_observations()` | `src/bdc_portal_db_loader/loaders/measurement_observation.py` |
| Shared event machinery: `EVENT_TAIL_SQL`, `EventClass`, `load_events()`, `_Loader`, `EventCounts`, `EventLoadResult` | `src/bdc_portal_db_loader/loaders/event.py` |
| CLI command | `src/bdc_portal_db_loader/cli.py`: `_event_command(MEASUREMENT_OBSERVATION)`, registered from `EVENT_CLASSES` |
| Library export | `bdc_portal_db_loader.load_measurement_observations`, `EventLoadResult` |
| The SQL it ports | `db/sql/measurement_observation_event.sql` |
| Tests | `tests/test_database.py::test_load_measurement_observation`; `tests/test_unit.py::test_event_command_names`, `test_is_class_file` (the `MeasurementObservationSet` exclusion) |

## The class definition

```python
MEASUREMENT_OBSERVATION = EventClass(
    class_name="MeasurementObservation", age_start_slot="age_at_observation", head_sql=HEAD_SQL
)
```

`EventClass.command` gives `load-measurement-observation`, the CLI name and the run
folder's suffix.

File matching: `find_class_files(..., "MeasurementObservation")` takes
`[<prefix>]MeasurementObservation[--<tag>].json(l)`. V1's
`SYNTH1-MeasurementObservationSet--data.jsonl` doesn't match, because the class name must
be followed by the end of the stem or `--`. `MeasurementObservationSet` is a separate class
with no loader yet.

## The value columns in the shared contract

Before this class, `candidates` gave the columns up to `relationship`, and `hm.event`'s
`value_numeric`, `value_operator` and `unit` were never written. They were added to the
contract (event.py's docstring), so `candidates` now gives every column of `hm.event`:

- `candidates` in every class gives `value_numeric` (numeric), `value_operator` (text)
  and `unit` (text); Condition and DrugExposure give `NULL::numeric` / `NULL::text`.
- `content` in `keyed` and `existing` includes the three, so copies of an id with a
  different value, operator or unit are a conflict.
- The INSERT in `EVENT_TAIL_SQL` writes them.

The NULLs are typed because an untyped `NULL` in a CTE's select list becomes `text`,
which the tail's INSERT can't put into the `numeric` column `value_numeric`.

## HEAD_SQL

The structure is the same as the other classes (`source`, `fields`, `scalars`,
`classified`, `candidates`); the content follows `measurement_observation_event.sql`.

`fields` reads `id`, `associated_visit`, `age_at_observation`, `observation_type`,
`value_quantity` and `associated_participant`. The quantity's own fields
(`value_decimal`, `value_integer`, `operator`, `unit`) are read only when `value_quantity`
is a JSON object; otherwise they are NULL, so a quantity that isn't an object is reported
once, as `with a bad value_quantity (not an object)`, and not again for its fields.

`scalars` gives the text of the single-value slots (untrimmed, NULL when blank), and the
exact `numeric` of `age_at_observation`, `value_decimal` and `value_integer` when they
are JSON numbers. `(j #>> '{}')::numeric` keeps the number's text, so `5.40` is `5.40` in
`numeric` and in `hm.event` (`numeric` without a scale keeps it).

`classified`'s checks, in order: bad id, no id (both added by the loader), then the SQL
file's:

1. `associated_visit` not a single value
2. `age_at_observation`: not a number, not a whole number, out of integer range
3. `observation_type` not a single value
4. `value_quantity` not an object (or null)
5. `value_quantity.value_decimal` not a number
6. `value_quantity.value_integer` not a number, not a whole number
7. `value_quantity.operator`, `value_quantity.unit` not single values
8. `associated_participant` not a single value; no participant ordinal

There is no range check on the values: `value_numeric` is unbounded `numeric`, and the
SQL file has none. `value_decimal` may be a whole number; `value_integer` may be a large
whole number (beyond 32 bits); both are fine.

`candidates`:

| Column | Value |
|---|---|
| `provenance`, `status`, `relationship` | `NULL::text` |
| `age_start` | `n_age::integer` |
| `age_end` | `NULL::integer` |
| `concept` | `observation_type`, else `N/A` |
| `value_numeric` | `coalesce(n_decimal, n_integer)` |
| `value_operator` | the operator's text |
| `unit` | the unit's text |
| `notes` | `with no observation_type (written as N/A)`; `with value_quantity.value_decimal and value_integer different (value_decimal written)` when both are numbers and `n_decimal <> n_integer` (numeric comparison: `7.0` and `7` agree) |

## Differences from measurement_observation_event.sql

The same as for the other classes (see condition-loading-dev.md, "Duplicates and
conflicts"), with what matters for this class:

- Copies of an id are compared on the columns written, not the whole JSON object.
  MeasurementObservation has many fields that aren't loaded (`method_type`, `qualifier`,
  `body_position`, `body_site`, `measured_by`, `value_enum`, `value_boolean`,
  `value_concept`, `range_low`, `range_high`, `associated_assay`, `context`, the quantity's
  `id`), so copies differing only there are identical (written once) here, but differing
  (all skipped) in the SQL file.
- Numbers in `content` are compared by value (`jsonb` numeric equality): `5.4` and `5.40`
  are identical copies, and the first copy's text is kept. The SQL file compares whole
  `jsonb` objects, which also compares numbers by value, so this agrees.
- An earlier copy already written is deleted again when a differing copy arrives; later
  copies are skipped (`%(conflicted)s`). End state as in the SQL file.
- An id used by another class's row makes the observation a conflict; the other row stays.
- Added: no id or a non-scalar id, a line that isn't JSON or isn't an object; every skipped
  record is logged with file, line and text.
- Partitions aren't created; the load requires load-participant to have run.

## Volume and performance

MeasurementObservation is the largest class so far: 30,648 records in V1 and 39,352 in V2
(about 2,000 to 12,000 per study), against 1,000 to 23,000 for the others. Each loads in a
few seconds locally with the default batch size of 1,000. Lines are streamed and one batch
is held at a time, so larger releases cost time, not memory. The general notes in
condition-loading-dev.md ("Performance") apply.

## Tests

`tests/test_database.py::test_load_measurement_observation` builds a `TEST-MEAS` release
with one study and 13 lines in batches of 4:

- `load_measurement_observations` before `load_participants`: `LoaderError`.
- `m1`: `value_decimal` 5.40 (written raw, so the file has the trailing zero), a unit and
  an age; later a copy with `5.4` and a different `method_type` in another batch: an
  identical copy (duplicate), and `5.40` is kept.
- `m2`: `value_integer` with operator and unit (the integer fallback); a later copy with a
  different unit: `m2` is removed and the copy skipped.
- `m3`: decimal 2.5 and integer 3 (decimal written, counted in notes).
- `m4`: null `observation_type` (`N/A`) and a `value_concept`-only quantity
  (`value_numeric` NULL); `m5`: no `value_quantity` at all.
- Skipped: a quantity that's a list, a decimal that's a string, a non-whole integer, an
  operator that's a list, a non-whole age.
- `m11`: a negative decimal for a second participant.
- The exact `hm.event` rows (all columns, `value_numeric` compared as text), the counts,
  notes and problems, and a rerun that replaces exactly the class's rows.

The duplicate, conflict, removal, non-JSON and no-id cases are shared code, also covered
by `test_load_condition`.

The full releases were checked by hand against the files: 70,000 events in total, 28,708
with a number (28,140 in V1, 568 in V2), 66,689 with a unit, 5 with an operator, none skipped.
