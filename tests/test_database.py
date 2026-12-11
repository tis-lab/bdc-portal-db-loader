"""Tests against a real PostgreSQL 16 server (default localhost:5431, postgres/postgres).

They start by dropping everything (db-clean) and rebuilding it, and leave the result in
place for inspection: the repository's release from data/release, plus a small TEST-BAD
release that exercises rejected records. Skipped when the server cannot be reached.
"""

import json
import os
from pathlib import Path

import psycopg
import pytest

from bdc_portal_db_loader import (
    ConnectionSettings,
    bootstrap,
    clean,
    load_participants,
    setup,
)
from bdc_portal_db_loader.errors import LoaderError
from bdc_portal_db_loader.settings import HM_INDEX_DB

ROOT = Path(__file__).parents[1]
HOST = os.environ.get("PGHOST", "localhost")
PORT = int(os.environ.get("PGPORT", "5431"))
PASSWORD = os.environ.get("PGPASSWORD", "postgres")
ADMIN = ConnectionSettings(HOST, PORT, "postgres", PASSWORD)
SETUP = ADMIN.as_user("deploy_migrations", PASSWORD)
LOAD = ADMIN.as_user("rebuild_job", PASSWORD)


def _reachable() -> bool:
    try:
        ADMIN.connect("postgres").close()
        return True
    except psycopg.Error:
        return False


pytestmark = pytest.mark.skipif(not _reachable(), reason=f"no PostgreSQL at {HOST}:{PORT}")


@pytest.fixture(scope="module")
def database(tmp_path_factory):
    report = clean(ADMIN)
    assert not report.warnings, report.warnings
    bootstrap(ADMIN, PASSWORD)
    bootstrap(ADMIN, PASSWORD)  # re-runnable
    setup(SETUP, ROOT / "db" / "sql" / "setup")
    setup(SETUP, ROOT / "db" / "sql" / "setup")  # re-runnable
    return tmp_path_factory.mktemp("logs")


def query(sql, params=None):
    with ADMIN.connect(HM_INDEX_DB) as conn:
        return conn.execute(sql, params).fetchall()


def test_load_repository_release(database):
    first = load_participants(LOAD, ROOT / "data" / "release", database)
    assert first.dropped == {}
    second = load_participants(LOAD, ROOT / "data" / "release", database, batch_size=128)
    assert set(second.dropped) == {"participant_ordinal", "participant_attribute", "group_range"}
    assert second.failures == 0
    release = second.release
    expected = sum(
        sum(1 for line in p.open() if line.strip())
        for p in (ROOT / "data" / "release" / release).glob("*/harmonized/*-Participant.jsonl")
    )
    assert second.participants == expected
    assert query(
        "SELECT count(*), count(DISTINCT ordinal), min(ordinal), max(ordinal) FROM hm.participant_ordinal WHERE release = %s",
        (release,),
    ) == [(expected, expected, 1, expected)]
    # Attributes are matched to participants by ordinal.
    assert query(
        "SELECT count(*) FROM hm.participant_attribute a JOIN hm.participant_ordinal p USING (release, ordinal) WHERE release = %s",
        (release,),
    ) == [(expected,)]
    # One contiguous range per study.
    ranges = query("SELECT research_study_id, consent_group, lo, hi FROM hm.group_range WHERE release = %s ORDER BY lo", (release,))
    assert [r[1] for r in ranges] == [f"{r[0]}.N/A" for r in ranges]
    assert all(ranges[i][3] + 1 == ranges[i + 1][2] for i in range(len(ranges) - 1))


def test_rejected_records_are_logged_and_skipped(database, tmp_path):
    release = "TEST-BAD"
    data = tmp_path / "release"
    a = data / release / "A" / "harmonized"
    b = data / release / "B" / "harmonized"
    a.mkdir(parents=True)
    b.mkdir(parents=True)
    (a / "T-Participant.jsonl").write_text(
        "\n".join(
            [
                json.dumps({"id": "a1", "age_at_index": 100}),
                json.dumps({"id": "a2", "age_at_index": "not a number"}),  # attribute rejected
                json.dumps({"id": "a1"}),  # duplicate id: rejected
                "{broken",  # not JSON: rejected
                json.dumps({"associated_person": "p"}),  # no id: "N/A"
                json.dumps({"associated_person": "q"}),  # second "N/A": rejected
                json.dumps({"id": "a3", "consents": ["phs000001.c2"]}),
                json.dumps({"id": "a4", "consents": [{"id": "phs000001.c1"}]}),
                "[1, 2]",  # JSON but not an object: rejected
            ]
        )
        + "\n"
    )
    (b / "T-Participant.jsonl").write_text(json.dumps({"id": "b1"}) + "\n")

    result = load_participants(LOAD, data, tmp_path / "logs", release=release, batch_size=3)
    counts = result.studies
    assert (counts["A"].lines, counts["A"].participants, counts["A"].participants_failed) == (9, 5, 4)
    assert counts["A"].consent_groups == 3
    assert counts["A"].attributes_failed == 1
    assert counts["B"].participants == 1

    rows = query(
        "SELECT ordinal, participant_id, research_study_id, consent_group FROM hm.participant_ordinal WHERE release = %s ORDER BY ordinal",
        (release,),
    )
    # Dense ordinals; study A in consent-group order, file order within a group.
    assert rows == [
        (1, "a1", "A", "A.N/A"),
        (2, "a2", "A", "A.N/A"),
        (3, "N/A", "A", "A.N/A"),
        (4, "a4", "A", "phs000001.c1"),
        (5, "a3", "A", "phs000001.c2"),
        (6, "b1", "B", "B.N/A"),
    ]
    assert query("SELECT ordinal, age_at_index_days FROM hm.participant_attribute WHERE release = %s ORDER BY 1", (release,)) == [
        (1, 100), (3, None), (4, None), (5, None), (6, None)
    ]
    assert query("SELECT consent_group, lo, hi FROM hm.group_range WHERE release = %s ORDER BY lo", (release,)) == [
        ("A.N/A", 1, 3), ("phs000001.c1", 4, 4), ("phs000001.c2", 5, 5), ("B.N/A", 6, 6)
    ]

    failed = result.run_dir / HM_INDEX_DB / "hm"
    ordinal_failures = [json.loads(l) for l in (failed / "participant_ordinal.failed.jsonl").read_text().splitlines()]
    assert {f["line"]: f["sqlstate"] for f in ordinal_failures} == {
        3: "23505",  # unique_violation: duplicate id
        4: "22P02",  # invalid_text_representation: not JSON
        6: "23505",  # second "N/A"
        9: "23502",  # not_null_violation: not a JSON object
    }
    attribute_failures = [json.loads(l) for l in (failed / "participant_attribute.failed.jsonl").read_text().splitlines()]
    assert [(f["line"], json.loads(f["text"])["id"], f["sqlstate"]) for f in attribute_failures] == [(2, "a2", "22P02")]
    assert json.loads((result.run_dir / "summary.json").read_text())["participants"] == 6


def test_release_is_locked_while_loading(database, tmp_path):
    release = query("SELECT DISTINCT release FROM hm.participant_ordinal WHERE release <> 'TEST-BAD'")[0][0]
    with LOAD.connect(HM_INDEX_DB) as conn:
        conn.execute("SELECT pg_advisory_lock(hashtextextended(%s, 0))", (f"bdc_portal_db_loader:release:{release}",))
        with pytest.raises(LoaderError, match="another load"):
            load_participants(LOAD, ROOT / "data" / "release", tmp_path)
    # The failed attempt changed nothing.
    assert query("SELECT count(*) > 0 FROM hm.participant_ordinal WHERE release = %s", (release,)) == [(True,)]
