# Loading the term closure

`load-term-closure` fills `hm.term_closure` of `bdc_dp_hm_index` for a release. Each row pairs
a concept (`ancestor`) with a more specific one (`descendant`), so a search on a concept also
finds the events recorded under the more specific codes: a search on heart valve disorder
(`MONDO:0002869`) also finds the events of the valve disorders below it.

Unlike the other load commands it reads no release files. The concepts come from the events
already loaded (`hm.event`), and the relations between them from a dated release of the
[Monarch knowledge graph](https://monarchinitiative.org) (the KG). It is also a step of
`load-all`.

Developer details: [term-closure-loading-dev.md](term-closure-loading-dev.md).

## Before you start

1. The databases exist and are set up (`db-bootstrap`, `db-setup`).
2. **The release's events are loaded** (`load-participant`, then `load-condition`,
   `load-drug-exposure`, `load-measurement-observation` and `load-procedure`). Only concepts that
   have events are used, so run this after all of them.
3. **The machine can reach the KG**, or you have a copy of it (see "The knowledge graph").
4. `process-01-refresh-index` runs **after** this command: it builds the search tables from the
   closure.

The order matters when you repeat a step:

| You ran again | Then run |
|---|---|
| `load-participant` (it drops everything loaded for the release, the closure included) | the event loads, `load-term-closure`, then `process-refresh` |
| an event load | `load-term-closure` (the concepts may have changed), then `process-refresh` |
| `load-term-closure` | `process-refresh`: the search tables keep using the old closure until it runs, and nothing warns about it |

`load-all` followed by `process-all` does all of it in the right order.

## Running it

```sh
uv run db-loader load-term-closure --release data/release/2026-12-11-SYNTH-V3
```

`--release` is the path of the release's folder, absolute or relative to the current
directory, as for the other loads. Only its name is used (it is the release name in the
database), but the folder must exist.

| Option | Environment | Default | |
|---|---|---|---|
| `--host` | `PGHOST` | `localhost` | |
| `--port` | `PGPORT` | `5431` | |
| `--user` | `BDC_LOAD_USER` | `rebuild_job` | the role that loads data |
| `--password` | `BDC_LOAD_PASSWORD`, then `PGPASSWORD` | `postgres` | development default |
| `--release` | `BDC_RELEASE` | required | the release's folder; its name is the release name |
| `--kg` | `BDC_MONARCH_KG` | Monarch KG 2026-12-02 (URL below) | the KG's DuckDB file: a dated release's URL, or a local path |
| `--log-dir` | `BDC_LOG_DIR` | `logs` | each run gets its own folder in it |

There is no `--batch-size`.

In `load-all` the step runs after `load-procedure`. `load-all` takes `--kg` too, and
`--skip-term-closure` leaves the step out:

```sh
uv run db-loader load-all --release data/release/2026-12-11-SYNTH-V3 --skip-term-closure
```

Without a closure everything still works, but each concept finds only its own events.
`process-01-refresh-index` adds the row that pairs each concept with itself.

From Python (e.g. an Azure Function):

```python
from bdc_portal_db_loader import ConnectionSettings, load_term_closure

result = load_term_closure(
    ConnectionSettings(host="...", port=5432, user="rebuild_job", password="..."),
    "/data/release/2026-12-11-SYNTH-V3",   # the release's folder; its name is the release
    log_dir="/tmp/logs",
    # kg="/data/monarch-kg.duckdb",        # default: the dated release below
)
print(result.rows, result.pairs, result.dropped)
print(result.to_dict())                    # the same content as summary.json
```

`load_all()` takes the same `kg` argument; `kg=None` leaves the step out.

## The knowledge graph

The default is a dated release:

```
https://storage.googleapis.com/data-public-monarchinitiative/monarch-kg/2026-12-02/monarch-kg.duckdb
```

- It is read in place: only the parts the query needs are fetched, not the whole file. The
  step takes roughly 5 to 25 seconds, depending on the connection.
- Reading a URL uses DuckDB's `httpfs` extension, which DuckDB downloads from its own server
  (`extensions.duckdb.org`) the first time and then keeps in the user's home folder. A
  firewall has to allow that as well as the KG's address.
- Without network access, download the file on another machine and pass its path:
  `--kg D:\kg\monarch-kg.duckdb`.
- **Change the KG deliberately.** A new KG can relate concepts differently, which changes
  the events a search finds. Use a dated release, not a "latest" address, so a
  release can be rebuilt with the same result. Each run records the KG it used in its logs.

## What is written

`hm.term_closure` has three columns: `release`, `ancestor` and `descendant`. For a release the
command writes:

- **one self row per concept** with events (`ancestor` = `descendant`);
- **one row per pair** of such concepts where the KG puts the second under the first, at any
  depth. "Under" means a subclass of, a part of, or (for phenotypes) a phenotype affecting it.

What is left out:

| Left out | Why |
|---|---|
| Concepts with no events in the release, such as "disease" (`MONDO:0000001`) | `process-01-refresh-index` makes a search term of every ancestor, so they would add terms, past `--max-terms` |
| Events with no concept (`N/A`) | there is nothing to look up |
| Pairs whose concepts are recorded under different classes (e.g. a Condition under a concept used for a MeasurementObservation), or where either is recorded under more than one class | `process-01-refresh-index` refuses a term whose events span classes. Each one is logged |

Concepts the KG's closure doesn't relate to another concept of the release get only their self
row. In the current releases that includes every OMOP and drug code (RxCUI, ATC, NDFRT, VANDF,
MeSH): the pairs are all between MONDO, HP or OBA concepts.

Prefixes are matched without regard to case (`mondo:0005148` matches `MONDO:0005148`), and
rows keep the spelling used in `hm.event`.

## Rerunning

- A rerun replaces all of the release's closure rows, including self rows added by
  `process-01-refresh-index`. Other releases and tables stay as they are.
- The load is one transaction: if it stops, the release's closure is left as it was.
- Only one load of a release runs at a time. A second one fails at once with
  `another load of release ... is running`. The lock is held while the KG is being read.
- Run `process-refresh` (or `process-all`) afterwards.

## Output and logs

The command prints one line:

```
release 2026-12-11-SYNTH-V3: 373 closure rows (102 pairs, 271 self rows), 0 pairs across classes left out; logs in logs\2026-...Z_load-term-closure
```

Each run gets a folder, kept across runs:

```
logs/<UTC time>_load-term-closure/
  run.log         the KG used, a warning per pair left out, and the totals
  summary.json    the counts below
```

| `summary.json` | Meaning |
|---|---|
| `kg` | the KG that was read |
| `concepts` | concepts with events: one self row each |
| `pairs` | pairs written, self rows aside |
| `related` | concepts that are in at least one pair |
| `rows` | rows written: `pairs` + `concepts` |
| `dropped_across_classes` | the `[ancestor, descendant]` pairs left out because of their classes |
| `replaced` | rows the release had before |

A pair left out is logged as:

```
WARNING left out UBERON:1 -> MONDO:0005148: recorded as MeasurementObservation and Condition
```

## When something goes wrong

| Message | Cause and fix |
|---|---|
| `can't open the Monarch KG at ...` | a wrong URL or path, or no network access to it. Check `--kg` / `BDC_MONARCH_KG` |
| a DuckDB error (and a Python traceback) that mentions `httpfs` or an extension | DuckDB couldn't download its `httpfs` extension: allow `extensions.duckdb.org`, or use a local KG file |
| a DuckDB error (and a Python traceback): `Table with name closure does not exist` | the file isn't a Monarch KG, or is one without the `closure` table |
| `concepts ... and ... differ only in prefix case` | the release uses two spellings of the same code (`MONDO:1` and `mondo:1`): fix the data |
| warning: `release ... has no event concepts; its closure will be empty` | the event loads haven't run for the release (or `--release` names another one). The command still succeeds and writes nothing |

In all the error cases nothing is written. In `load-all`, a failure of this step stops
`load-checks` but keeps the loads before it: fix the cause, run `load-term-closure`, then
`load-checks`; or rerun `load-all`.

## Checking the result

```sql
-- Concepts with the most descendants
SELECT ancestor, count(*) AS descendants
FROM hm.term_closure
WHERE release = '2026-12-11-SYNTH-V3' AND ancestor <> descendant
GROUP BY 1 ORDER BY 2 DESC LIMIT 20;

-- What a search on heart valve disorder finds: its own events and those below it
SELECT c.descendant, e.source_class, count(*) AS events, count(DISTINCT e.ordinal) AS participants
FROM hm.term_closure c
JOIN hm.event e ON e.release = c.release AND e.concept = c.descendant
WHERE c.release = '2026-12-11-SYNTH-V3' AND c.ancestor = 'MONDO:0002869'
GROUP BY 1, 2 ORDER BY 1;
```

The synthetic releases, with the 2026-12-02 KG:

| Release | Concepts | Pairs | Rows | Left out |
|---|---|---|---|---|
| `2026-11-15-SYNTH-V1` | 36 | 19 | 55 | 0 |
| `2026-12-11-SYNTH-V3` | 271 | 102 (95 MONDO, 6 OBA, 1 HP) | 373 | 0 |
