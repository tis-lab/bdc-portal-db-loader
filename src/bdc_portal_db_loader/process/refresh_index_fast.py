"""process-01-refresh-index-fast: the same results as 01_refresh_index.sql, much faster.

01_refresh_index.sql plans one public row per population (the overview, every term, every
pair of terms) in a PL/pgSQL loop that appends to growing jsonb values (planned, candidates,
released): each append copies the whole value, so its time grows with the square of the
rows (V2: 36,857 rows; planning alone took about 10 minutes, and the release decisions
compare every candidate with every "atom" through SQL subqueries). This module produces the
same rows:

- SQL, in one transaction, for everything that is cheap and set-based: the file's checks
  (same messages), the closure self-edges, term_member, group_range, the term limit, and the
  handoff (the same queries as process-02-refresh-catalog's PAYLOAD, without study labels,
  as refresh_index's DO block).
- Python for the populations, facets, release decisions and noise, keeping the file's
  order and keys exactly (see plan_populations, decide, entry ids), then one COPY into
  hm.public_summary.

What makes it fast: populations and facets are computed once from the members, not by
one query each; candidates and decisions are dicts, not jsonb values copied on each
append; the "atoms" (the partition of participants the released counts can tell apart) are
one label per participant, so checking a candidate is one pass over its members instead of
two set operations per atom. The decisions stay sequential, in the file's order (largest
population first, then key), because each reported count refines the atoms for the next.

The noise is the file's: HMAC-SHA256 with the noise key over the release name, a zero byte
and the members' bitmap; its first four bytes as a signed 32-bit integer; count + (h mod 7)
- 3, at least 10. Entry ids are md5 of the jsonb text of the terms, the slot and the fields,
as the file computes them; JSONB_TEXT reproduces PostgreSQL's jsonb text output for that.

Equality with the file is tested (tests/test_database.py): the file and this command are
run on the same releases with the same noise key, and every row they write is compared.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import re
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import psycopg
from psycopg.types.json import Jsonb

from bdc_portal_db_loader.errors import LoaderError
from bdc_portal_db_loader.loaders.common import lock_release
from bdc_portal_db_loader.process.common import core_fingerprint, parse_extra_terms, public_terms, set_local
from bdc_portal_db_loader.process.refresh_catalog import PAYLOAD
from bdc_portal_db_loader.process.refresh_index import (
    DEFAULT_LOCK_TIMEOUT,
    DEFAULT_MAX_TERMS,
    PUBLISHED,
    REFRESH_INDEX,
    RefreshIndexResult,
)
from bdc_portal_db_loader.runlog import RunLog
from bdc_portal_db_loader.settings import HM_INDEX_DB, ConnectionSettings
from bdc_portal_db_loader.sources import resolve_release

log = logging.getLogger(__name__)

COMMAND = "process-01-refresh-index-fast"
THRESHOLD = 10                       # the file's threshold constant
MAX_ORDINAL = 10_000_000             # the file's bound on ordinals
RELEASE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,30}")

# The file's alias table, taken from the embedded DO block so the two can't differ.
ALIASES_JSON = re.search(r"aliases jsonb := '(.*?)'::jsonb;", REFRESH_INDEX).group(1)
ALIASES: dict[str, dict[str, str]] = json.loads(ALIASES_JSON)

# ---------------------------------------------------------------------------------------
# SQL: the file's statements, with r as %(release)s and aliases as %(aliases)s
# ---------------------------------------------------------------------------------------

ADVISORY_LOCK = "SELECT pg_advisory_xact_lock(hashtext('synthetic-sql-index:'||%(release)s))"
LOCK_TABLES = "LOCK TABLE hm.participant_ordinal, hm.participant_attribute, hm.event, hm.release_check IN SHARE MODE"

HAS_ORPHANS = """
SELECT EXISTS (SELECT FROM hm.participant_attribute a WHERE a.release=%(release)s AND NOT EXISTS (SELECT FROM hm.participant_ordinal p WHERE p.release=%(release)s AND p.ordinal=a.ordinal))
    OR EXISTS (SELECT FROM hm.event e WHERE e.release=%(release)s AND NOT EXISTS (SELECT FROM hm.participant_ordinal p WHERE p.release=%(release)s AND p.ordinal=e.ordinal))
"""

HAS_BAD_DEMOGRAPHICS = """
SELECT EXISTS (SELECT FROM hm.participant_attribute a CROSS JOIN (SELECT %(aliases)s::jsonb AS aliases) x WHERE a.release=%(release)s AND (
       (a.sex IS NOT NULL AND NOT (aliases->'sex' ? a.sex)) OR
       (a.ethnicity IS NOT NULL AND NOT (aliases->'ethnicity' ? a.ethnicity)) OR
       EXISTS (SELECT FROM unnest(a.race) v WHERE v IS NULL OR NOT (aliases->'race' ? v)) OR
       a.age_at_baseline_days<0 OR a.age_at_index_days<0))
"""

HAS_BAD_EVENTS = r"""
SELECT EXISTS (SELECT FROM hm.event e CROSS JOIN (SELECT %(aliases)s::jsonb AS aliases) x WHERE e.release=%(release)s AND e.concept IS NOT NULL AND e.concept<>'N/A' AND (
      e.concept !~ '^[A-Za-z][A-Za-z0-9._-]*:[^[:space:]|*?]+$' OR
      e.source_class NOT IN ('Condition','Procedure','DrugExposure','MeasurementObservation') OR
      (e.source_class='Condition' AND (e.relationship IS NULL OR NOT (aliases->'relationship' ? e.relationship))) OR
      (e.source_class IN ('Condition','DrugExposure') AND (e.status IS NULL OR e.status NOT IN ('PRESENT','ABSENT','UNKNOWN','HISTORICAL'))) OR
      (e.source_class='Procedure' AND (e.status IS NULL OR e.status NOT IN ('PRESENT','ABSENT','UNKNOWN')))))
"""

ADD_SELF_EDGES = """
INSERT INTO hm.term_closure(release,ancestor,descendant)
    SELECT DISTINCT %(release)s,concept,concept FROM hm.event WHERE release=%(release)s AND concept IS NOT NULL AND concept<>'N/A'
    ON CONFLICT DO NOTHING
"""

HAS_MULTI_CLASS_TERM = """
SELECT EXISTS (SELECT c.ancestor FROM hm.term_closure c JOIN hm.event e ON e.release=c.release AND e.concept=c.descendant
               WHERE c.release=%(release)s AND e.concept<>'N/A' AND c.ancestor=ANY(%(public_terms)s::text[]) GROUP BY c.ancestor HAVING count(DISTINCT e.source_class)>1)
"""

DELETE_TERM_MEMBERS = "DELETE FROM hm.term_member WHERE release=%(release)s"

INSERT_TERM_MEMBERS = """
INSERT INTO hm.term_member(release,concept,status_rule,ordinal)
    SELECT DISTINCT %(release)s,c.ancestor,rules.rule,e.ordinal
    FROM hm.event e JOIN hm.term_closure c ON c.release=e.release AND c.descendant=e.concept
    CROSS JOIN (SELECT %(aliases)s::jsonb AS aliases) x
    CROSS JOIN LATERAL unnest(CASE
      WHEN e.source_class='MeasurementObservation' THEN ARRAY['present','present_or_historical']
      WHEN e.status='PRESENT' THEN ARRAY['present','present_or_historical']
      WHEN e.status='HISTORICAL' THEN ARRAY['present_or_historical']
      WHEN e.status='ABSENT' THEN ARRAY['absent'] ELSE ARRAY['unknown'] END) rules(rule)
    WHERE e.release=%(release)s AND e.concept<>'N/A' AND c.ancestor=ANY(%(public_terms)s::text[])
      AND (e.source_class<>'Condition' OR aliases->'relationship'->>e.relationship='ONESELF')
"""

DELETE_GROUP_RANGES = "DELETE FROM hm.group_range WHERE release=%(release)s"

# The file's group_range loop as two statements: the ranges it inserts, and its warnings.
GROUPS = """
SELECT consent_group,min(research_study_id) study,min(ordinal) lo,max(ordinal) hi,
       count(*) n,count(DISTINCT research_study_id) study_count
FROM hm.participant_ordinal WHERE release=%(release)s GROUP BY consent_group ORDER BY consent_group
"""
INSERT_GROUP_RANGE = "INSERT INTO hm.group_range VALUES (%(release)s, %(group)s, %(study)s, %(lo)s, %(hi)s)"

TERM_COUNT = """
SELECT count(DISTINCT c.ancestor) FROM hm.term_closure c JOIN hm.event e ON e.release=c.release AND e.concept=c.descendant
WHERE c.release=%(release)s AND e.concept<>'N/A' AND c.ancestor=ANY(%(public_terms)s::text[])
"""

# The file's singles: each term with an observed descendant, and its 'present' members.
SINGLES = """
WITH terms_in_release AS (
  SELECT DISTINCT c.ancestor concept FROM hm.term_closure c JOIN hm.event e ON e.release=c.release AND e.concept=c.descendant WHERE c.release=%(release)s AND e.concept<>'N/A' AND c.ancestor=ANY(%(public_terms)s::text[])
)
SELECT t.concept,coalesce(array_agg(DISTINCT m.ordinal ORDER BY m.ordinal) FILTER(WHERE m.ordinal IS NOT NULL),'{}'::integer[]) members
FROM terms_in_release t LEFT JOIN hm.term_member m ON m.release=%(release)s AND m.concept=t.concept AND m.status_rule='present' GROUP BY t.concept
"""

PARTICIPANTS = "SELECT ordinal, research_study_id FROM hm.participant_ordinal WHERE release=%(release)s ORDER BY ordinal"

# The attribute values the file's facet query reads, already mapped through the aliases.
ATTRIBUTES = """
SELECT a.ordinal,
       aliases->'sex'->>a.sex,
       aliases->'ethnicity'->>a.ethnicity,
       ARRAY(SELECT aliases->'race'->>v FROM unnest(a.race) v),
       a.age_at_baseline_days
FROM hm.participant_attribute a CROSS JOIN (SELECT %(aliases)s::jsonb AS aliases) x
WHERE a.release=%(release)s
"""

DELETE_PUBLIC_SUMMARY = "DELETE FROM hm.public_summary WHERE release=%(release)s"
COPY_PUBLIC_SUMMARY = ("COPY hm.public_summary (release, filter_terms, total_status, total_count, listed_studies, "
                       "suppressed_study_count, facets) FROM STDIN")
HAS_BAD_FACETS = "SELECT EXISTS(SELECT FROM hm.public_summary WHERE release=%(release)s AND NOT hm.valid_public_facets(facets))"
SET_HANDOFF = "SELECT set_config('synthetic.handoff', %(payload)s, false)"


# ---------------------------------------------------------------------------------------
# Python: the file's planning and release decisions
# ---------------------------------------------------------------------------------------


def jsonb_text(value: Any) -> str:
    """PostgreSQL's jsonb text output: object keys by length, then bytes; ", " and ": "."""
    if isinstance(value, dict):
        keys = sorted(value, key=lambda k: (len(k.encode()), k.encode()))
        return "{" + ", ".join(f"{json.dumps(k, ensure_ascii=False)}: {jsonb_text(value[k])}" for k in keys) + "}"
    if isinstance(value, list):
        return "[" + ", ".join(jsonb_text(v) for v in value) + "]"
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    return str(value)


def set_key(members: list[int]) -> str:
    """The file's key for a population: sha256 of its members' jsonb text."""
    return hashlib.sha256(jsonb_text(members).encode()).hexdigest()


def summary_id(*parts: str) -> str:
    return "urn:synthetic:summary:" + hashlib.md5("".join(parts).encode()).hexdigest()


@dataclass
class Bucket:
    cls: str
    slot: str
    members: list[int]
    values: list[tuple[dict[str, Any], str, list[int]]]   # (fields, fields as jsonb text, members)


@dataclass
class Population:
    terms: list[str]
    members: list[int]
    roots: list[Bucket]


def attribute_values(rows: list[tuple]) -> dict[int, list[tuple[str, str, dict[str, Any]]]]:
    """Per participant, the (class, slot, fields) the file's facet query yields."""
    values: dict[int, list[tuple[str, str, dict[str, Any]]]] = {}
    for ordinal, sex, ethnicity, races, baseline in rows:
        out = values.setdefault(ordinal, [])
        if sex is not None:
            out.append(("demographics", "sex", {"sex": sex}))
        if ethnicity is not None:
            out.append(("demographics", "ethnicity", {"ethnicity": ethnicity}))
        for race in races or []:
            out.append(("demographics", "race", {"race": [race]}))
        if baseline is not None:
            low = baseline // 3650 * 10
            out.append(("participants", "age_at_index", {
                "bin_low": min(low, 90),
                "bin_high": None if baseline >= 32850 else low + 10,
                "bin_unit": "a",
            }))
    return values


def plan_populations(all_members: list[int], singles: dict[str, list[int]],
                     values: dict[int, list[tuple[str, str, dict[str, Any]]]]) -> list[Population]:
    """The file's populations (overview, terms, pairs of terms in C order) with their facet buckets."""
    terms = sorted(singles)                                   # C order: code points
    member_sets = {t: set(singles[t]) for t in terms}
    pops: list[tuple[list[str], list[int]]] = [([], all_members)]
    pops += [([t], singles[t]) for t in terms]
    for i, a in enumerate(terms):
        for b in terms[i + 1:]:
            pops.append(([a, b], sorted(member_sets[a] & member_sets[b])))
    pops.sort(key=lambda p: p[0])                             # the file orders by filter_terms COLLATE "C"
    return [Population(t, m, roots(m, values)) for t, m in pops]


def roots(members: list[int], values: dict[int, list[tuple[str, str, dict[str, Any]]]]) -> list[Bucket]:
    if not values:
        return []
    buckets: dict[tuple[str, str, str], tuple[dict[str, Any], set[int]]] = {}
    parents: dict[tuple[str, str], set[int]] = {}
    for ordinal in members:
        for cls, slot, fields in values.get(ordinal, ()):
            text = jsonb_text(fields)
            buckets.setdefault((cls, slot, text), (fields, set()))[1].add(ordinal)
            parents.setdefault((cls, slot), set()).add(ordinal)
    out = []
    for cls, slot in sorted(parents):
        children = sorted(((f, text, sorted(m)) for (c, s, text), (f, m) in buckets.items() if (c, s) == (cls, slot)),
                          key=lambda v: v[1].encode())
        out.append(Bucket(cls, slot, sorted(parents[(cls, slot)]), children))
    return out


class Atoms:
    """The file's atoms as one label per participant: the partition of participants that the
    counts released so far can tell apart."""

    def __init__(self, ordinals: list[int]) -> None:
        self.label = dict.fromkeys(ordinals, 0)
        self.size = {0: len(ordinals)}
        self.small = {0} if 0 < len(ordinals) < THRESHOLD else set()
        self.next_label = 1

    def try_release(self, members: list[int]) -> bool:
        """The file's test: releasing this population must not split any atom into a nonempty
        part smaller than the threshold. If it passes, the atoms are refined."""
        inside = Counter(self.label[o] for o in members)
        for atom, n in inside.items():
            outside = self.size[atom] - n
            if 1 <= n <= THRESHOLD - 1 or 1 <= outside <= THRESHOLD - 1:
                return False
        if any(atom not in inside for atom in self.small):     # untouched atoms: all outside
            return False
        for atom, n in inside.items():
            if n < self.size[atom]:                           # split: members get a new label
                new = self.next_label
                self.next_label += 1
                for o in members:
                    if self.label[o] == atom:
                        self.label[o] = new
                self.size[new], self.size[atom] = n, self.size[atom] - n
        return True


def decide(release: str, noise_key: str, ordinals: list[int], populations: list[Population]) -> dict[str, dict[str, Any]]:
    """The file's release decisions, in its order: phase 1 the populations' totals, phase 2 the
    facet buckets of reported totals; each by size (largest first), then key."""
    key_bytes = noise_key.encode("utf-8")
    message_prefix = release.encode("utf-8") + b"\x00"
    atoms = Atoms(ordinals)
    released: dict[str, dict[str, Any]] = {}

    def run_phase(candidates: dict[str, list[int]]) -> None:
        for key, members in sorted(candidates.items(), key=lambda kv: (-len(kv[1]), kv[0])):
            if key in released:
                continue
            state = "REPORTED"
            if len(members) < THRESHOLD:
                state = "BELOW_MIN_COUNT"
            elif not atoms.try_release(members):
                state = "WITHHELD"
            entry: dict[str, Any] = {"count_mode": "OBFUSCATED", "count_status": state}
            if state == "REPORTED":
                if members[0] < 0 or members[-1] > MAX_ORDINAL:
                    raise LoaderError("Ordinal outside supported synthetic bounds")
                bits = bytearray(members[-1] // 8 + 1)
                for o in members:
                    bits[o // 8] |= 1 << (o % 8)
                digest = hmac.new(key_bytes, message_prefix + bytes(bits), hashlib.sha256).digest()
                h = int.from_bytes(digest[:4], "big", signed=True)
                entry["participant_count"] = max(THRESHOLD, len(members) + h % 7 - 3)
            released[key] = entry

    totals = {set_key(p.members): p.members for p in populations}
    run_phase(totals)
    phase2: dict[str, list[int]] = {}
    for p in populations:
        if released[set_key(p.members)]["count_status"] != "REPORTED":
            continue
        for bucket in p.roots:
            phase2[set_key(bucket.members)] = bucket.members
            for _fields, _text, members in bucket.values:
                phase2[set_key(members)] = members
    run_phase(phase2)
    return released


def summary_rows(release: str, populations: list[Population], released: dict[str, dict[str, Any]],
                 study_of: dict[int, str]) -> list[tuple]:
    """The file's hm.public_summary rows."""
    studies = sorted(set(study_of.values()))
    rows = []
    for p in populations:
        entry = released[set_key(p.members)]
        state = entry["count_status"]
        facets: dict[str, list[dict[str, Any]]] = {}
        terms_text = jsonb_text(p.terms)
        if state == "REPORTED":
            for bucket in p.roots:
                children = []
                for fields, text, members in bucket.values:
                    children.append({**released[set_key(members)],
                                     "id": summary_id(terms_text, bucket.slot, text),
                                     "summarized_slot": bucket.slot, **fields})
                facets.setdefault(bucket.cls, []).append({
                    **released[set_key(bucket.members)], "id": summary_id(terms_text, bucket.slot),
                    "summarized_slot": bucket.slot, "values": children})
        if not p.terms:
            listed, suppressed = studies, 0
        else:
            per_study = Counter(study_of[o] for o in p.members)
            listed = [s for s in studies if per_study[s] >= THRESHOLD]
            suppressed = sum(1 for s in studies if per_study[s] < THRESHOLD)
        rows.append((release, p.terms, state, entry.get("participant_count"), listed, suppressed, Jsonb(facets)))
    return rows


# ---------------------------------------------------------------------------------------
# The command
# ---------------------------------------------------------------------------------------


def refresh_index_fast(
    settings: ConnectionSettings,
    release_dir: str | Path,
    log_dir: str | Path,
    *,
    noise_key: str | None,
    confirm: bool = False,
    accept_demo_republication: bool = False,
    max_terms: int = DEFAULT_MAX_TERMS,
    extra_terms: str | None = None,
    lock_timeout: str = DEFAULT_LOCK_TIMEOUT,
    statement_timeout: str | None = None,
    command: str = COMMAND,
) -> RefreshIndexResult:
    """The same results as refresh_index() (01_refresh_index.sql), computed faster. The same
    inputs, checks and messages; LoaderError where the file raises an exception."""
    release = resolve_release(release_dir).name
    # The file's input checks, in its order and with its messages.
    if not RELEASE_NAME.fullmatch(release):
        raise LoaderError("Set synthetic.release to the existing release (for example 2026.10)")
    if not confirm:
        raise LoaderError("Set synthetic.confirm=true only for confirmed synthetic data")
    if max_terms < 1 or max_terms > 500:
        raise LoaderError("synthetic.max_terms must be 1..500")
    if noise_key is None or len(noise_key) < 32:
        raise LoaderError("Set synthetic.noise_key to the existing middleware synthetic noise key (32+ characters)")
    if not accept_demo_republication:
        raise LoaderError("This changes an existing synthetic publication; confirm an isolated demo with "
                          "synthetic.accept_demo_republication=true")
    extras = parse_extra_terms(extra_terms)
    params = {"release": release, "aliases": ALIASES_JSON}

    with RunLog(log_dir, command) as run_log:
        result = RefreshIndexResult(release=release, run_dir=run_log.dir)
        log.info("01_refresh_index.sql (fast) for release %s as %s (max_terms %d)", release, settings.describe(),
                 max_terms)
        started = datetime.now(UTC)
        with settings.connect(HM_INDEX_DB) as conn:
            with conn.transaction():
                lock_release(conn, release)
                set_local(conn, {"lock_timeout": lock_timeout, "statement_timeout": statement_timeout})
                try:
                    conn.execute(ADVISORY_LOCK, params)
                    conn.execute(LOCK_TABLES)
                except psycopg.errors.LockNotAvailable as e:
                    raise LoaderError(
                        f"release {release}: waited {lock_timeout} (--lock-timeout) for a lock and gave up; another "
                        f"refresh of this release, or a session writing its tables, is still running. Nothing was "
                        f"changed. ({str(e).strip().splitlines()[0]})"
                    ) from e
                # The file's before_core/after_core, as a streamed fingerprint (common.core_fingerprint):
                # the file builds the whole snapshot in the server's memory (almost 900 MB on V2).
                before = core_fingerprint(conn, release)
                if before[1]["participant_ordinal"] == 0:
                    raise LoaderError(f"No core participants for release {release}")
                if conn.execute(HAS_ORPHANS, params).fetchone()[0]:
                    raise LoaderError("Orphan attributes/events; correct the source load first")
                if conn.execute(HAS_BAD_DEMOGRAPHICS, params).fetchone()[0]:
                    raise LoaderError("Unknown demographic enum or negative age; no source data is rewritten")
                if conn.execute(HAS_BAD_EVENTS, params).fetchone()[0]:
                    raise LoaderError("Invalid searchable event class/concept/status/relationship")
                # The file's public_terms: observed concepts plus the extra terms (not every closure ancestor).
                params = {**params, "public_terms": public_terms(conn, release, extras)}
                conn.execute(ADD_SELF_EDGES, params)
                if conn.execute(HAS_MULTI_CLASS_TERM, params).fetchone()[0]:
                    raise LoaderError("A term spans multiple BDC-HM classes; catalog.term cannot represent it")
                conn.execute(DELETE_TERM_MEMBERS, params)
                conn.execute(INSERT_TERM_MEMBERS, params)
                conn.execute(DELETE_GROUP_RANGES, params)
                warnings = []
                for group, study, lo, hi, n, study_count in conn.execute(GROUPS, params).fetchall():
                    if study_count == 1 and hi - lo + 1 == n:
                        conn.execute(INSERT_GROUP_RANGE, {**params, "group": group, "study": study, "lo": lo, "hi": hi})
                    else:
                        warnings.append(f"No group_range for {group}: shared across studies or noncontiguous "
                                        "ordinals; source preserved")
                (term_count,) = conn.execute(TERM_COUNT, params).fetchone()
                if term_count > max_terms:
                    raise LoaderError(f"{term_count} public terms exceed synthetic.max_terms={max_terms} (observed "
                                      "concepts plus --extra-terms; raise --max-terms up to 500 or trim "
                                      "--extra-terms); no partial publication is committed")

                study_of = dict(conn.execute(PARTICIPANTS, params).fetchall())
                ordinals = sorted(study_of)
                singles = dict(conn.execute(SINGLES, params).fetchall())
                values = attribute_values(conn.execute(ATTRIBUTES, params).fetchall())
                populations = plan_populations(ordinals, singles, values)
                log.info("planned %d public rows for %d terms", len(populations), len(singles))
                released = decide(release, noise_key, ordinals, populations)
                rows = summary_rows(release, populations, released, study_of)
                log.info("decided %d populations", len(released))

                conn.execute(DELETE_PUBLIC_SUMMARY, params)
                with conn.cursor().copy(COPY_PUBLIC_SUMMARY) as copy:
                    for row in rows:
                        copy.write_row(row)
                if conn.execute(HAS_BAD_FACETS, params).fetchone()[0]:
                    raise LoaderError("Published facets violate DDL")

                after = core_fingerprint(conn, release)
                if after != before:
                    raise LoaderError("Core data changed; rolling back")
                # No study labels, as in refresh_index's DO block: default titles.
                (payload,) = conn.execute(PAYLOAD, {**params, "meta": "{}", "fingerprint": after[0]}).fetchone()
                payload["warnings"] = warnings                 # the file's, in its loop order
                conn.execute(SET_HANDOFF, {"payload": json.dumps(payload)})
                log.info("Release %s, core unchanged: %d participants, %d attributes, %d events, %d release checks. "
                         "%d public rows. Core fingerprint %s", release, after[1]["participant_ordinal"],
                         after[1]["participant_attribute"], after[1]["event"], after[1]["release_check"],
                         len(populations), after[0])
                log.info("Warnings: %s. Consent/eligibility and baseline configuration are never invented. Existing "
                         "release checks are not re-certified.", jsonb_text(warnings))

            result.handoff = payload
            result.core_fingerprint = payload["core_fingerprint"]
            result.terms, result.studies = len(payload["terms"]), len(payload["studies"])
            result.warnings = warnings
            (result.public_rows, result.reported_rows, result.term_members, result.term_closure,
             result.group_ranges) = conn.execute(PUBLISHED, {"release": release}).fetchone()
        for warning in result.warnings:
            log.warning("%s: %s", command, warning)
        log.info("release %s: %s (in %.1fs)", release, result.summary(),
                 (datetime.now(UTC) - started).total_seconds())
        summary = result.to_dict()
        summary["finished_at"] = datetime.now(UTC).isoformat()
        run_log.write_summary(summary)
        return result
