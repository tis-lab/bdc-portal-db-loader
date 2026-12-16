# Term closure: comparing the two branches

For review by Kevin and Rudra. Written 2026-12-16.

Two branches, both started from `af23c0d`, add a `load-term-closure` command and keep the Monarch
hierarchy from creating too many search terms:

| | Branch | Commits | State |
|---|---|---|---|
| Kevin | `term-closure-from-kg` | `b196fe2` | merged into local `dev` |
| Rudra | `feature/public-terms-scope` | `98f34a8`, `f98a1bb` | not merged |

**Proposal:** keep Kevin's version and don't merge Rudra's branch. On the same KG both give the same
search tables (tested, see below). Two ideas in Rudra's branch are missing from `dev` and may be worth
adding separately: publishing broader terms (`--extra-terms`) and recording the KG version. Neither
branch relates drug codes to each other.

**Your input is needed** on the [questions](#questions) before the branch is closed.

How `load-term-closure` on `dev` works: [term-closure-loading.md](term-closure-loading.md) and
[term-closure-loading-dev.md](term-closure-loading-dev.md).

## The problem both solve

`process-01` makes a search term of every ancestor in `hm.term_closure` that has an event somewhere
below it. It then plans a public row for every term and every pair of terms, and refuses more than
500 terms. With all of Monarch's ancestors of the release's concepts, V3 has 798 terms, so
`process-01` stops. Its own concepts are 271.

- **Kevin** limits what is loaded: only relations between concepts that have events in the release.
  `process-01` and `process-02` are unchanged.
- **Rudra** loads the whole hierarchy and limits what is used: `process-01` and `process-02` take only
  the concepts with events (plus `--extra-terms`) as terms.

## Test on V3

Steps 01 (fast version) and 02 of each branch, run on `2026-12-11-SYNTH-V3` with the same noise key
and `--max-terms 300` unless noted, in transactions that were rolled back. "Full" is the KG's closure
of the release's concepts with all ancestors; "related only" is what Kevin's command loads. Both come
from Monarch KG 2026-12-02.

| Code | Closure | Closure rows | Terms | `term_member` rows | `public_summary` rows |
|---|---|---|---|---|---|
| `dev` (Kevin) | related only | 373 | 271 | 239,308 | 36,857 (47 reported) |
| `dev` (Kevin) | full, `--max-terms 500` | 2,470 | refused: 798 | | |
| Rudra | full | 2,470 | 271 | 239,308 | 36,857 (47 reported) |
| Rudra | related only | 373 | 271 | 239,308 | 36,857 (47 reported) |
| Rudra | full, `--extra-terms MONDO:0005087` | 2,470 | 272 | 242,812 | 37,129 (47 reported) |
| Rudra | related only, `--extra-terms MONDO:0005087` | 373 | 271: the extra term is ignored | 239,308 | 36,857 (47 reported) |

Every row with 271 terms has **identical contents** in `term_member` and `public_summary` (compared by
hash, noised counts included), and step 02 gave the same catalog counts for Kevin's version and
Rudra's without extra terms.

What this doesn't cover:

- Rudra's `load-term-closure` itself wasn't run: the full closure was built directly from the KG, not
  from a CSV made by bdc-dp-middleware's `build_term_closure.py`. The term count matches the 798 in
  the message of `98f34a8`.
- The slow version of step 01, and any release other than V3.
- `OMOP:45877986` (unknown) was added to the demographic codes for Rudra's run. The branch predates
  that fix, so as it stands its step 01 refuses V3.

## The two commands

| | Kevin (`dev`) | Rudra |
|---|---|---|
| Input | the KG's DuckDB file, by URL or local path (`--kg`) | a CSV built elsewhere (`--closure`) |
| Writes | `hm.term_closure`; step 02 copies it to the catalog | `hm.term_closure` and `catalog.term_closure` directly |
| Rerun | replaces the release's rows in `hm.term_closure` | adds missing rows, never deletes: relations dropped by a newer KG stay |
| Place in the workflow | a step of `load-all`, then `process-all` | `load-all`, `process-refresh`, `load-term-closure`, `process-refresh` again |
| Relation across classes | left out and logged | loaded; step 01 refuses the release if it makes a term span classes |
| KG version | in the run's logs only | `--kg-version`, stored in `catalog.release.kg_version` |
| Tests | unit tests, and a database test | unit tests, with a fake connection |
| New dependency | `duckdb` | none |

Neither release V1 nor V3 has a relation across classes today.

## What only Rudra's branch has

### 1. `--extra-terms`: publish broader terms — worth discussing

Publishes chosen terms that have no events of their own but have some below them. On `dev` a user
can't search for these at all. Examples from V3 (the KG puts this many of the release's concepts under
each):

| Term | | Concepts below it |
|---|---|---|
| `MONDO:0005385` | vascular disorder | 24 |
| `MONDO:0005071` | nervous system disorder | 10 |
| `MONDO:0005087` | respiratory system disorder | 8 |
| `MONDO:0005275` | lung disorder | 3 |

**Copying the option over isn't enough:** Kevin's closure has no rows for these terms, so they are
ignored without a message (last row of the test table).

A simpler way to get it on `dev`: give the list to `load-term-closure`, and have it keep the pairs
whose ancestor is on the list as well. `process-01` and `process-02` would need no change, because they
already make a term of every ancestor, and there would be no need to pass the same list to several
commands. To decide:

- how the class filter treats them: `same_class_pairs()` looks up the ancestor's own class, and these
  have none. Use the class of the concepts below, and leave the term out if they differ;
- whether to warn about a listed term with nothing below it;
- each extra term counts towards `--max-terms` and adds a public row for every other term.

### 2. Recording the KG version — worth adding

`catalog.release.kg_version` is described in `metadata.sql` as the "pinned BDC-KG version for terms,
closure and mappings". On `dev`, step 02 always writes `synthetic-observed-closure`, so the catalog
doesn't say which Monarch release a closure came from; only the logs of `load-term-closure` do.

To decide:

- **How step 02 learns it.** `hm.term_closure` has no column for it. An option on step 02 is simple
  but can be wrong or forgotten; having `load-term-closure` write it needs the release's catalog row,
  which only step 02 creates.
- **Existing rows.** `02_refresh_catalog.sql` never changes an existing `catalog.release` row, and raises
  an error if it did. The embedded copy must match the file (a unit test compares them), so either
  change both or update the column in a separate statement after it.
- **What to write** when the closure was skipped.

### 3. Smaller differences

| Feature | On `dev` |
|---|---|
| Clearer "too many terms" error, naming the options that fix it | not there; easy to copy |
| `--sql-out`: write the load as SQL files to run by hand | not there; useful only where this tool can't connect to the database |
| Loading without access to the KG | covered by `--kg <local file>`, but that needs the whole KG file, not a small CSV |
| Ancestors without events in `catalog.term_closure` | not there; matters only if the middleware reads them |
| `--lock-timeout` on `load-term-closure` | not there |
| Steps 01 and 02 safe with any closure in the table | not needed while `load-term-closure` is the only source of rows; a full closure loaded another way makes step 01 stop, as above |

## A gap in both: drug codes

`docs/running-all.md` in Rudra's branch says a public term such as `ATC:A10` includes events coded with
`ATC:A10A`. Monarch KG 2026-12-02 has no relations for any of V3's drug codes (ATC, RxCUI, NDFRT,
VANDF, MeSH), or for its OMOP codes, so this doesn't happen: each finds only its own events. It would
be different only if `build_term_closure.py` adds drug relations from another source.

ATC codes carry their hierarchy in the code itself (levels of 1, 3, 4, 5 and 7 characters). V3 has
these parent and child codes, where a search on the parent misses the child's events:

| Parent | Children with events | `PRESENT` events: parent | `PRESENT` events: children |
|---|---|---|---|
| `ATC:A10` | `A10A`, `A10B` | 344 | 69, 73 |
| `ATC:C02` | `C02L` | 4,785 | 29 |
| `ATC:C03` | `C03DA` | 2,383 | 0 |
| `ATC:C10A` | `C10AA`, `C10AB`, `C10AC`, `C10AD` | 299 | 597, 77, 12, 14 |

For `ATC:C10A` the children have more events than the parent. Pairs like these could be derived from
the codes, without the KG. RxCUI, NDFRT and VANDF have no such structure and would need another source.

## If Rudra's branch were merged anyway

Merging it into `dev` at `b196fe2` conflicts in `loaders/term_closure.py` (two different modules for the
same command), `tests/test_unit.py` and `docs/processing.md`. `cli.py` merges without a conflict but would
define `load-term-closure` twice, so it needs a manual fix as well. The README links to
`docs/term-closure.md`, which isn't in the branch. Commit `98f34a8` (the term filter and
`--extra-terms`) is independent of the command and could be taken alone, but is useful only with a closure
that has the extra terms' rows.

## Questions

**Rudra**

1. Does anyone need `--extra-terms`? If so, which terms, and who picks them?
2. Does anyone need `--sql-out`, or loading from a CSV?
3. Does the middleware read ancestors without events from `catalog.term_closure`?
4. Does `build_term_closure.py` add any relations besides Monarch's, e.g. for ATC?
5. Is anything else in the branch needed that isn't listed here?

**Kevin**

1. Should a search on a drug class include the more specific codes? If so, from the ATC codes, or from
   another source?
2. Is the proposal under `--extra-terms` a good fit for `load-term-closure`?
3. How should the KG version reach `catalog.release.kg_version`?
4. Is this intended: a participant recorded as `ABSENT` for one specific concept also becomes `absent`
   for everything above it. Not having one valve disorder then counts as not having heart valve
   disorder. Published counts use only `present`, but anything that reads the `absent` rule of
   `hm.term_member` would be affected. It applies to both branches: it comes from how `process-01` uses
   the closure.

Other known limits of the command on `dev` (a closure reloaded after step 01 isn't noticed, old
relations stay in the catalog, some errors show a traceback) are in
[term-closure-loading-dev.md](term-closure-loading-dev.md#how-processing-uses-it).

## Reproducing the comparison

```sh
git log --oneline dev..origin/feature/public-terms-scope
git diff af23c0d origin/feature/public-terms-scope                       # everything in Rudra's branch
git diff af23c0d b196fe2                                                 # everything in Kevin's
git merge-tree --write-tree --name-only b196fe2 origin/feature/public-terms-scope   # conflicts, without merging
```
