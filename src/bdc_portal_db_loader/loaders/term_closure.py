"""load-term-closure: a release's hm.term_closure rows, from a pinned Monarch KG release.

Each row pairs a concept with one of its descendants, so a search on a concept also finds
events recorded under more specific codes (diabetes mellitus finds type 2 diabetes). Only
concepts with events in the release are used, on both sides of a row: process-01 makes a
search term of every ancestor in hm.term_closure, so a term with no events of its own (all of
Monarch's ancestors of a concept) would only add terms, and run past --max-terms.

1. Read the release's concepts from hm.event, each with the BDC-HM classes it is recorded
   under (source_class).
2. Read the pairs of those concepts from the KG's closure table. Monarch builds it with
   relation-graph over rdfs:subClassOf, part of (BFO:0000050) and has phenotype affecting
   (UPHENO:0000001). The KG is a DuckDB file read in place over HTTPS (DuckDB fetches only
   what the query needs), or a local path. Pin a dated release: the default is one.
3. Keep a pair only when both concepts are recorded under the same single class. process-01
   refuses a term whose events span classes, because catalog.term holds one class a term; a
   pair across classes (a phenotype under an anatomy term recorded as a measurement) is
   dropped and logged.
4. Replace the release's hm.term_closure rows with the kept pairs plus a self row for every
   concept (process-01 would add the self rows anyway).

Concepts the KG doesn't have (OMOP, RxCUI, ATC, ... today) get only their self row. CURIE
prefixes are matched case-insensitively; rows keep hm.event's spelling.

Run it after the event loads (load-participant drops the release's closure with everything
else) and before process-01. load-all runs it after load-procedure.

Logic done in Python, not in SQL: the KG query (DuckDB, not PostgreSQL), matching prefixes,
the class filter, and logging.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import duckdb

from bdc_portal_db_loader.errors import LoaderError
from bdc_portal_db_loader.loaders.common import lock_release
from bdc_portal_db_loader.runlog import RunLog
from bdc_portal_db_loader.settings import HM_INDEX_DB, ConnectionSettings
from bdc_portal_db_loader.sources import resolve_release

log = logging.getLogger(__name__)

COMMAND = "load-term-closure"

# A dated Monarch KG release. Change it deliberately: a new KG can change which events a
# search on a term finds.
DEFAULT_KG = (
    "https://storage.googleapis.com/data-public-monarchinitiative/monarch-kg/2026-12-02/monarch-kg.duckdb"
)

# ---------------------------------------------------------------------------------------
# SQL (PostgreSQL)
# ---------------------------------------------------------------------------------------

EVENT_CONCEPTS = """
SELECT concept, array_agg(DISTINCT source_class ORDER BY source_class)
FROM hm.event
WHERE release = %(release)s AND concept IS NOT NULL AND concept <> 'N/A'
GROUP BY concept
ORDER BY concept
"""

DELETE_CLOSURE = "DELETE FROM hm.term_closure WHERE release = %(release)s"

COPY_CLOSURE = "COPY hm.term_closure (release, ancestor, descendant) FROM STDIN"

# ---------------------------------------------------------------------------------------
# SQL (DuckDB, on the KG)
# ---------------------------------------------------------------------------------------

# A CURIE with its prefix upper-cased, the way concepts and KG ids are matched.
_KEY = ("CASE WHEN strpos({0}, ':') > 0 THEN upper(split_part({0}, ':', 1)) || substr({0}, strpos({0}, ':'))"
        " ELSE upper({0}) END")

KG_PAIRS = f"""
SELECT DISTINCT a.curie AS ancestor, d.curie AS descendant
FROM kg.closure AS cl
JOIN concept AS a ON a.k = {_KEY.format('cl.object_id')}
JOIN concept AS d ON d.k = {_KEY.format('cl.subject_id')}
WHERE a.curie <> d.curie
ORDER BY ancestor, descendant
"""


# ---------------------------------------------------------------------------------------
# Python
# ---------------------------------------------------------------------------------------


@dataclass
class TermClosureResult:
    release: str
    run_dir: Path
    kg: str
    concepts: int = 0                   # concepts with events
    related: int = 0                    # of those, concepts in at least one kept pair
    pairs: int = 0                      # kept pairs, self rows aside
    rows: int = 0                       # rows written: pairs plus a self row a concept
    dropped: list[tuple[str, str]] = field(default_factory=list)  # pairs across classes
    replaced: int = 0                   # rows the release had before

    def to_dict(self) -> dict[str, Any]:
        return {
            "release": self.release,
            "run_dir": str(self.run_dir),
            "kg": self.kg,
            "concepts": self.concepts,
            "related": self.related,
            "pairs": self.pairs,
            "rows": self.rows,
            "dropped_across_classes": [list(p) for p in self.dropped],
            "replaced": self.replaced,
        }


def key(curie: str) -> str:
    """A CURIE with its prefix upper-cased: how concepts and KG ids are matched."""
    prefix, sep, local = curie.partition(":")
    return prefix.upper() + sep + local


def kg_pairs(kg: str, concepts: Iterable[str]) -> list[tuple[str, str]]:
    """Sorted (ancestor, descendant) pairs of distinct concepts in the KG's closure."""
    by_key: dict[str, str] = {}
    for curie in concepts:
        if by_key.setdefault(key(curie), curie) != curie:
            raise LoaderError(f"concepts {curie} and {by_key[key(curie)]} differ only in prefix case")
    con = duckdb.connect()
    try:
        if kg.startswith(("http://", "https://")):
            con.execute("INSTALL httpfs; LOAD httpfs")
        quoted = kg.replace("'", "''")  # ATTACH takes no bound parameters
        try:
            con.execute(f"ATTACH '{quoted}' AS kg (READ_ONLY)")
        except duckdb.Error as e:
            raise LoaderError(f"can't open the Monarch KG at {kg}: {e}") from None
        con.execute("CREATE TEMP TABLE concept (k VARCHAR PRIMARY KEY, curie VARCHAR)")
        if by_key:
            con.executemany("INSERT INTO concept VALUES (?, ?)", list(by_key.items()))
        return [tuple(row) for row in con.execute(KG_PAIRS).fetchall()]
    finally:
        con.close()


def same_class_pairs(
    pairs: Iterable[tuple[str, str]], classes: dict[str, list[str]]
) -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
    """Split pairs into those whose two concepts share one class, and the rest."""
    kept, dropped = [], []
    for ancestor, descendant in pairs:
        same = len(classes[ancestor]) == 1 and classes[ancestor] == classes[descendant]
        (kept if same else dropped).append((ancestor, descendant))
    return kept, dropped


def load_term_closure(
    settings: ConnectionSettings,
    release_dir: str | Path,
    log_dir: str | Path,
    *,
    kg: str = DEFAULT_KG,
    command: str = COMMAND,
) -> TermClosureResult:
    """Replace the hm.term_closure rows of the release in release_dir (its name is the
    folder's name) with the KG closure between its event concepts. See the module docstring."""
    release = resolve_release(release_dir).name
    params = {"release": release}

    with RunLog(log_dir, command) as run_log:
        result = TermClosureResult(release=release, run_dir=run_log.dir, kg=kg)

        with settings.connect(HM_INDEX_DB) as conn:
            with conn.transaction():
                lock_release(conn, release)
                classes = {concept: list(cls) for concept, cls in conn.execute(EVENT_CONCEPTS, params)}
                result.concepts = len(classes)
                if not classes:
                    log.warning("release %s has no event concepts; its closure will be empty", release)

                log.info("reading the closure of %d concepts from %s", len(classes), kg)
                kept, result.dropped = same_class_pairs(kg_pairs(kg, classes), classes)
                for ancestor, descendant in result.dropped:
                    log.warning("left out %s -> %s: recorded as %s and %s", ancestor, descendant,
                                "/".join(classes[ancestor]), "/".join(classes[descendant]))
                result.pairs = len(kept)
                result.related = len({c for pair in kept for c in pair})
                rows = sorted(kept + [(c, c) for c in classes])

                result.replaced = conn.execute(DELETE_CLOSURE, params).rowcount
                with conn.cursor().copy(COPY_CLOSURE) as copy:
                    for ancestor, descendant in rows:
                        copy.write_row((release, ancestor, descendant))
                result.rows = len(rows)

            log.info("release %s: %d closure rows (%d pairs, %d self rows; %d of %d concepts related to another), "
                     "%d pairs across classes left out, %d rows replaced",
                     release, result.rows, result.pairs, result.concepts, result.related, result.concepts,
                     len(result.dropped), result.replaced)

        summary = result.to_dict()
        summary["finished_at"] = datetime.now(UTC).isoformat()
        run_log.write_summary(summary)
        return result
