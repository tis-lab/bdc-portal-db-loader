# DrugExposure loading: developer notes

How `load-drug-exposure` is built. User-facing behavior is in
[drug-exposure-loading.md](drug-exposure-loading.md); the project-wide design is in
[README-dev.md](../README-dev.md).

load-drug-exposure is the second class loaded into `hm.event`. It shares all of its
machinery with load-condition (`loaders/event.py`); only the class's SQL head differs.
The shared parts (the load's steps, `EVENT_TAIL_SQL`, duplicate and conflict handling,
`_Loader`, result types, performance) are described in
[condition-loading-dev.md](condition-loading-dev.md) and apply unchanged, with
`DrugExposure` for `Condition`. This document covers what is specific to DrugExposure and
how the split into `event.py` came about.

## Where things are

| What | Where |
|---|---|
| DrugExposure SQL (`HEAD_SQL`: fields, checks, mapping), `DRUG_EXPOSURE`, `load_drug_exposures()` | `src/bdc_portal_db_loader/loaders/drug_exposure.py` |
| Shared event machinery: `EVENT_TAIL_SQL`, `EventClass`, `load_events()`, `_Loader`, `EventCounts`, `EventLoadResult` | `src/bdc_portal_db_loader/loaders/event.py` |
| CLI command | `src/bdc_portal_db_loader/cli.py`: `_event_command(DRUG_EXPOSURE)`, registered from `EVENT_CLASSES` |
| Library export | `bdc_portal_db_loader.load_drug_exposures`, `EventLoadResult` |
| The SQL it ports | `db/sql/drug_exposure_event.sql` |
| Tests | `tests/test_database.py::test_load_drug_exposure`; `tests/test_unit.py::test_event_command_names` |

## The class definition

```python
DRUG_EXPOSURE = EventClass(class_name="DrugExposure", age_start_slot="age_at_exposure_start", head_sql=HEAD_SQL)
```

- `class_name` is the file name's class (`find_class_files`), `hm.event.source_class`,
  `%(source_class)s`, and the name in messages.
- `age_start_slot` is written to every row's `age_start_slot` (`%(age_start_slot)s`).
- `EventClass.command` gives `load-drug-exposure` (the CLI name and the run folder's
  suffix); a unit test checks it matches `cli.command_name()`.
- `EventClass.statement` is `"WITH" + HEAD_SQL + "," + EVENT_TAIL_SQL`.

## HEAD_SQL: what differs from Condition

The structure is the same as Condition's (`source`, `fields`, `scalars`, `classified`,
`candidates`); the content follows `drug_exposure_event.sql`:

| | Condition | DrugExposure |
|---|---|---|
| provenance slot | `condition_provenance` | `exposure_provenance` |
| start / end age slots | `age_at_condition_start` / `_end` | `age_at_exposure_start` / `_end` |
| concept slot | `condition_concept` | `drug_concept` |
| status slot | `condition_status` | `exposure_status` |
| relationship | `relationship_to_participant`, `N/A` when missing | not read; `NULL::text` in `candidates`, so `hm.event.relationship` is NULL |
| checks | ... concept, status, relationship, participant | ... concept, status, participant (no relationship check) |
| notes | missing concept; missing relationship | missing concept: `with no drug_concept (written as N/A)` |
| fields not loaded | `condition_severity`, `associated_evidence` | `refills`, `quantity`, `days_supply`, `sig`, `route_concept` |

`classified`'s checks, in order: bad id, no id (both added by the loader), then
`drug_exposure_event.sql`'s: `exposure_provenance`, `associated_visit`,
`age_at_exposure_start` (not a number, not whole, out of range), `age_at_exposure_end`
(the same three), `drug_concept`, `exposure_status`, `associated_participant`, and no
participant ordinal. The messages are the SQL file's, word for word.

`age_at_exposure_end` is copied as given and never filled in from the start age, as the SQL
file says.

## Differences from drug_exposure_event.sql

The same as for Condition (see condition-loading-dev.md, "Duplicates and conflicts"):

- Copies of an id are compared on the columns written, not the whole JSON object. For
  DrugExposure this matters more than for Condition: `route_concept`, `quantity`,
  `days_supply`, `refills` and `sig` are not loaded, so copies that differ only there count
  as identical (written once) here, but as "different content" (all skipped) in the SQL file.
- An earlier copy already written is deleted again when a differing copy arrives, and later
  copies are skipped (`%(conflicted)s`). End state as in the SQL file.
- An id used by another class's row (e.g. a Condition with the same id) makes the
  DrugExposure a conflict; the other row stays. The SQL file would fail on the primary key.
- Added: no id or a non-scalar id, a line that isn't JSON or isn't an object; every skipped
  record is logged with file, line and text.
- Partitions aren't created; the load requires load-participant to have run.

## How the shared machinery came about

load-condition was written first as one module. Porting DrugExposure showed that
everything after `candidates` (comparison of copies, removal, insert, per-line results) and
all of the Python (transaction, batching, logging, counting) was class-independent except
for the class name, the age slot and the notes. It was moved to `event.py`:

- The class name and age slot became parameters (`%(source_class)s`, `%(age_start_slot)s`).
- Condition's two boolean columns `no_concept`/`no_relationship` became `candidates.notes`
  (`text[]` of messages), counted by message in `EventCounts.notes` and `summary.json`.
  That also fixed a miscount: a record skipped for having differing copies was counted in
  `no_concept` when its concept was missing; notes are now counted only for written lines
  and identical copies.
- `ConditionCounts` / `ConditionLoadResult` became `EventCounts` / `EventLoadResult`
  (with `class_name`, and `class` in `summary.json`).
- The CLI builds every event command from one factory (`_event_command`) over
  `EVENT_CLASSES`, so their options and output are identical.
- `relationship` stayed part of the shared contract and of the compared `content`; a class
  without it passes NULL.

## Tests

`tests/test_database.py::test_load_drug_exposure` builds a `TEST-DRUG` release with one
study, a Condition row with id `shared`, and DrugExposure lines in batches of 2:

- `load_drug_exposures` before `load_participants`: `LoaderError`.
- A full record (visit, both ages), a null `drug_concept` (`N/A`, counted in notes) with
  status `ABSENT` (kept), a copy of the first record that differs only in `route_concept` in
  the next batch (an identical copy, so a duplicate), an end age given as a string, a status
  given as a list, a record whose id is the Condition's (skipped; the Condition row stays),
  and a plain record for a second participant.
- The exact `hm.event` rows of both classes, the counts, notes and problems.
- A rerun replaces exactly the 3 DrugExposure rows; a Condition rerun replaces only the
  Condition row; the class counts are unchanged afterwards.

The duplicate, conflict, removal, non-JSON and no-id cases are shared code and are covered
by `test_load_condition`.

The full releases were checked by hand: V1 1,000 events (801 with `N/A` concept), V2
23,072, none skipped, matching the line counts.

## After DrugExposure

MeasurementObservation was ported next; it added `value_numeric`, `value_operator` and
`unit` to the shared contract, so DrugExposure's `candidates` gives them as typed NULLs.
See [measurement-observation-loading-dev.md](measurement-observation-loading-dev.md).
