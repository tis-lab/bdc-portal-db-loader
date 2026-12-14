# Procedure loading: developer notes

How `load-procedure` is built. User-facing behavior is in
[procedure-loading.md](procedure-loading.md); the project-wide design is in
[README-dev.md](../README-dev.md).

load-procedure is the fourth class loaded into `hm.event`. It shares all of its machinery
with the other event loads (`loaders/event.py`); only the class's SQL head differs. The
shared parts (the load's steps, `EVENT_TAIL_SQL`, duplicate and conflict handling,
`_Loader`, result types, performance) are described in
[condition-loading-dev.md](condition-loading-dev.md) and apply unchanged, with
`Procedure` for `Condition`.

## Where things are

| What | Where |
|---|---|
| Procedure SQL (`HEAD_SQL`: fields, checks, mapping), `PROCEDURE`, `load_procedures()` | `src/bdc_portal_db_loader/loaders/procedure.py` |
| Shared event machinery | `src/bdc_portal_db_loader/loaders/event.py` |
| CLI command | `src/bdc_portal_db_loader/cli.py`: `_event_command(PROCEDURE)`, registered from `EVENT_CLASSES` |
| load-all step | `src/bdc_portal_db_loader/loaders/load_all.py`: `EVENT_STEPS`, after MeasurementObservation |
| Library export | `bdc_portal_db_loader.load_procedures`, `EventLoadResult` |
| Tests | `tests/test_database.py::test_load_procedure`, `test_load_all`; `tests/test_unit.py::test_event_command_names` |

```python
PROCEDURE = EventClass(class_name="Procedure", age_start_slot="age_at_procedure", head_sql=HEAD_SQL)
```

## No SQL file to port

Unlike the other event loads, there is no `db/sql/procedure_event.sql` (the
`<class>_event.sql` files came from another project, which had none for Procedure). The
mapping was derived from:

- the BDC-HM `Procedure` class in `schema/bdchm.yaml`: `procedure_concept` (required),
  `age_at_procedure` (integer, days), `procedure_provenance` (required),
  `procedure_status` (required), `quantity` (Quantity), `affected_body_site` (BodySite),
  plus `identity`, `associated_visit` and `associated_participant`;
- `hm.event`'s column comments in `hm_index.sql`, which list `procedure_status` as a
  source of `status` and Procedure as a `source_class`;
- the other event loads' rules, unchanged: blank = missing, untrimmed, not recoded,
  `N/A` for a missing concept, `ABSENT` kept, whole-number ages in integer range, release-wide
  participant lookup, the same messages with the slot names.

Decisions taken along the way:

| Column | Decision | Why |
|---|---|---|
| `age_start_days` | `age_at_procedure` | the class's only age |
| `age_end_days` | NULL | no end age in the class; not copied from the start age, as DrugExposure's end age never is |
| `value_numeric`, `value_operator`, `unit` | NULL; `quantity` not read | they are measurement values (`value_quantity` of MeasurementObservation); DrugExposure's `quantity` isn't loaded either. If Procedure quantities should be searchable, this is the place to add them |
| `relationship` | NULL | Condition only |
| `affected_body_site` | not read | no column in `hm.event` |

Because `quantity` and `affected_body_site` aren't read, a malformed value there doesn't
skip a record, and copies differing only there are identical copies.

If a `procedure_event.sql` turns up later, compare its checks and mapping with `HEAD_SQL`
and align them, as was done for the other classes.

## HEAD_SQL

Same structure as DrugExposure's (`source`, `fields`, `scalars`, `classified`,
`candidates`), with one age instead of two:

- `fields` reads `id`, `procedure_provenance`, `associated_visit`, `age_at_procedure`
  (`n_start` when a number), `procedure_concept`, `procedure_status`,
  `associated_participant`.
- `classified`, in order: bad id, no id, `procedure_provenance` not a single value,
  `associated_visit` not a single value, `age_at_procedure` (not a number, not whole, out of
  range), `procedure_concept` and `procedure_status` not single values,
  `associated_participant` not a single value, no participant ordinal. This is the order the
  other files use: the columns in `hm.event`'s order, the participant last.
- `candidates`: `age_end` is `NULL::integer`; relationship and the value columns are typed
  NULLs; `notes` has `with no procedure_concept (written as N/A)`.

## Data

Only V2 has Procedure files: 2,193 records in six studies, every record with `id`,
`associated_participant`, `associated_visit`, `procedure_concept`, `procedure_provenance` and
`procedure_status` as strings; no ages, quantities or body sites; no repeated ids. All are
written. V1 has none: each study gets a "has no Procedure file" warning, the load warns that
it removes the release's Procedure rows and writes none, and it succeeds (as does
`load-all`).

## Tests

`tests/test_database.py::test_load_procedure` builds a `TEST-PROC` release with studies A
(a Procedure file, V1-style name) and B (participants only), batches of 3:

- `load_procedures` before `load_participants`: `LoaderError`.
- A full record with `quantity` and `affected_body_site` (not loaded), an empty concept
  (`N/A`, in notes) with status `ABSENT`, an age given as a string, an age of 2^31 (out of
  range), a provenance given as a list, a record in A's file for B's participant (written;
  counted under B, the participant's study, though B has no file), and an identical copy of
  the first record differing only in `quantity`.
- The exact rows (all columns, value columns NULL), counts, notes, problems, and a rerun
  replacing exactly the class's rows.

`test_load_all` now includes a Procedure file and expects six steps.
