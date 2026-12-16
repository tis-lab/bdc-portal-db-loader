"""Tests against a real PostgreSQL 16 server (default localhost:5431, postgres/postgres).

They start by dropping everything (db-clean) and rebuilding it, and leave the result in
place for inspection: the repository's release from data/release, plus a small TEST-BAD
release that exercises rejected records. Skipped when the server cannot be reached.
"""

import json
import os
import re
from pathlib import Path

import psycopg
import pytest

from bdc_portal_db_loader import (
    ConnectionSettings,
    audit_index_age,
    bootstrap,
    clean,
    load_conditions,
    load_drug_exposures,
    load_measurement_observations,
    load_participants,
    load_procedures,
    load_term_closure,
    process_all,
    process_refresh,
    process_report,
    record_checks_passed,
    refresh_catalog,
    refresh_index,
    refresh_index_fast,
    setup,
    truncate_all,
    verify_index,
)
from bdc_portal_db_loader import load_all as _load_all
from bdc_portal_db_loader.errors import LoaderError
from bdc_portal_db_loader.settings import HM_INDEX_DB, METADATA_DB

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


def _kg(path, closure=()):
    """A DuckDB file with the Monarch KG's closure table (subject_id under object_id)."""
    import duckdb

    con = duckdb.connect(str(path))
    con.execute("CREATE TABLE closure (subject_id VARCHAR, predicate_id VARCHAR, object_id VARCHAR)")
    if closure:
        con.executemany("INSERT INTO closure VALUES (?, 'rdfs:subClassOf', ?)", list(closure))
    con.close()
    return str(path)


# load-all's load-term-closure reads a local KG with an empty closure, not the network.
EMPTY_KG = Path(__import__("tempfile").mkdtemp()) / "kg.duckdb"


def load_all(*args, **kwargs):
    if not EMPTY_KG.exists():
        _kg(EMPTY_KG)
    kwargs.setdefault("kg", str(EMPTY_KG))
    return _load_all(*args, **kwargs)


def query(sql, params=None):
    with ADMIN.connect(HM_INDEX_DB) as conn:
        return conn.execute(sql, params).fetchall()


# The sample releases in data/release aren't in the repository (data/release/.gitignore):
# the tests that use them are skipped when they aren't there.
DATA = ROOT / "data" / "release"
RELEASES = sorted(p.name for p in DATA.iterdir() if p.is_dir()) if DATA.is_dir() else []
V1 = DATA / "2026-11-15-SYNTH-V1"
needs_v1 = pytest.mark.skipif(not V1.is_dir(), reason=f"sample release {V1.name} not in data/release")


def _records(release, class_name):
    """(study, record) of each line of the sample release's files of a class, e.g.
    SYNTH-Participant.jsonl, SYNTH1-Participant--data.jsonl or SYNTHETIC.Participant.jsonl."""
    for path in sorted((DATA / release).glob("*/harmonized/*.jsonl")):
        if re.split(r"[-.]", path.name)[1] == class_name:
            with path.open(encoding="utf-8") as lines:
                yield from ((path.parents[1].name, json.loads(line)) for line in lines if line.strip())


@pytest.mark.parametrize("release", RELEASES)
def test_load_repository_release(database, release):
    first = load_participants(LOAD, DATA / release, database)
    assert first.dropped == {}
    second = load_participants(LOAD, DATA / release, database, batch_size=128)
    assert set(second.dropped) == {"participant_ordinal", "participant_attribute", "group_range"}
    assert second.failures == 0
    participants = {(study, record["id"]) for study, record in _records(release, "Participant")}
    expected = len(participants)
    assert expected > 0 and second.participants == expected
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
    # Demography, where the release has it. A participant can have several records (V3): sex and
    # ethnicity are NULL when they disagree, race is the union.
    values = {participant: (set(), set(), set()) for participant in participants}
    for study, record in _records(release, "Demography"):
        sex, ethnicity, race = values[study, record["associated_participant"]]
        sex.update(filter(None, [record.get("sex")]))
        ethnicity.update(filter(None, [record.get("ethnicity")]))
        race.update(record.get("race") or [])
    demography = {
        participant: (*(next(iter(v)) if len(v) == 1 else None for v in (sex, ethnicity)), sorted(race) or None)
        for participant, (sex, ethnicity, race) in values.items()
    }
    assert {(study, id_): tuple(row) for study, id_, *row in query(
        "SELECT research_study_id, participant_id, sex, ethnicity, race"
        " FROM hm.participant_attribute JOIN hm.participant_ordinal USING (release, ordinal) WHERE release = %s",
        (release,),
    )} == demography
    assert sum(s.with_demography for s in second.studies.values()) == sum(any(v) for v in demography.values())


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
    (a / "T-Demography--data.jsonl").write_text(
        "\n".join(
            [
                json.dumps({"associated_participant": "a1", "sex": "OMOP:8507", "race": ["OMOP:8527"],
                            "ethnicity": "OMOP:38003564"}),
                json.dumps({"associated_participant": "a1", "sex": "OMOP:8507", "race": ["OMOP:8516", "OMOP:8527"]}),
                json.dumps({"associated_participant": "a3", "sex": "OMOP:8507", "race": "OMOP:8515"}),
                json.dumps({"associated_participant": "b1", "sex": "OMOP:8532"}),  # not in study A: rejected
                "{broken",  # not JSON: rejected
                json.dumps({"associated_participant": {"id": "a3"}, "sex": "OMOP:8532"}),  # sex disagrees: NULL
                json.dumps({"associated_participant": "a4", "ethnicity": "OMOP:38003563"}),
            ]
        )
        + "\n"
    )

    result = load_participants(LOAD, data / release, tmp_path / "logs", batch_size=3)
    counts = result.studies
    assert (counts["A"].lines, counts["A"].participants, counts["A"].participants_failed) == (9, 5, 4)
    assert counts["A"].consent_groups == 3
    assert counts["A"].attributes_failed == 1
    assert counts["B"].participants == 1
    assert (counts["A"].demography_lines, counts["A"].demography_failed, counts["A"].demography_conflicts) == (7, 2, 1)
    assert counts["A"].with_demography == 3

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
    assert query(
        "SELECT ordinal, sex, ethnicity, race FROM hm.participant_attribute WHERE release = %s ORDER BY 1", (release,)
    ) == [
        (1, "OMOP:8507", "OMOP:38003564", ["OMOP:8516", "OMOP:8527"]),
        (3, None, None, None),
        (4, None, "OMOP:38003563", None),
        (5, None, None, ["OMOP:8515"]),  # a3: sex disagreed
        (6, None, None, None),
    ]
    assert query("SELECT consent_group, lo, hi FROM hm.group_range WHERE release = %s ORDER BY lo", (release,)) == [
        ("A.N/A", 1, 3), ("phs000001.c1", 4, 4), ("phs000001.c2", 5, 5), ("B.N/A", 6, 6)
    ]

    failed = result.run_dir / HM_INDEX_DB / "hm"
    ordinal_failures = [json.loads(line) for line in (failed / "participant_ordinal.failed.jsonl").read_text().splitlines()]
    assert {f["line"]: f["sqlstate"] for f in ordinal_failures} == {
        3: "23505",  # unique_violation: duplicate id
        4: "22P02",  # invalid_text_representation: not JSON
        6: "23505",  # second "N/A"
        9: "23502",  # not_null_violation: not a JSON object
    }
    attribute_failures = [json.loads(line) for line in (failed / "participant_attribute.failed.jsonl").read_text().splitlines()]
    assert [(f["class"], f["line"], f["sqlstate"]) for f in attribute_failures] == [
        ("Participant", 2, "22P02"),  # age_at_index not a number
        ("Demography", 4, "P0002"),  # no_data_found: b1 is not in study A
        ("Demography", 5, "22P02"),  # not JSON
    ]
    assert json.loads((result.run_dir / "summary.json").read_text())["participants"] == 6


def test_release_is_locked_while_loading(database, tmp_path):
    release = "TEST-LOCK"
    harmonized = tmp_path / release / "A" / "harmonized"
    harmonized.mkdir(parents=True)
    (harmonized / "T-Participant.jsonl").write_text(json.dumps({"id": "a1"}) + "\n")
    load_participants(LOAD, tmp_path / release, tmp_path / "logs")
    with LOAD.connect(HM_INDEX_DB) as conn:
        conn.execute("SELECT pg_advisory_lock(hashtextextended(%s, 0))", (f"bdc_portal_db_loader:release:{release}",))
        with pytest.raises(LoaderError, match="another load"):
            load_participants(LOAD, tmp_path / release, tmp_path / "logs")
    # The failed attempt changed nothing.
    assert query("SELECT count(*) > 0 FROM hm.participant_ordinal WHERE release = %s", (release,)) == [(True,)]


def test_load_condition(database, tmp_path):
    release = "TEST-COND"
    data = tmp_path / "release"
    a = data / release / "A" / "harmonized"
    b = data / release / "B" / "harmonized"
    a.mkdir(parents=True)
    b.mkdir(parents=True)
    (a / "T-Participant.jsonl").write_text("\n".join(json.dumps({"id": p}) for p in ("a1", "a2")) + "\n")
    (b / "T-Participant.jsonl").write_text(json.dumps({"id": "b1"}) + "\n")

    with pytest.raises(LoaderError, match="load-participant first"):
        load_conditions(LOAD, data / release, tmp_path / "logs")
    load_participants(LOAD, data / release, tmp_path / "logs")

    def cond(id_, participant="a1", **fields):
        return json.dumps({"id": id_, "associated_participant": participant, "condition_concept": "HP:1",
                           "condition_status": "PRESENT", "relationship_to_participant": "ONESELF", **fields})

    (a / "T-Condition--data.jsonl").write_text(
        "\n".join(
            [
                cond("c1", age_at_condition_start=100, age_at_condition_end=200.0, associated_visit="v1",
                     condition_provenance="STUDY_RECORD"),
                cond("c2", condition_concept=" ", relationship_to_participant=None),  # N/A, N/A
                cond("c1", age_at_condition_start=100, age_at_condition_end=200.0, associated_visit="v1",
                     condition_provenance="STUDY_RECORD"),  # identical copy, next batch: written once
                cond("c3"),
                cond("c3", condition_status="ABSENT"),  # differs, next batch: both out
                cond("c4"),
                cond("c5", age_at_condition_start=1.5),  # not a whole number
                cond("c6", participant="zz"),  # no such participant
                "{broken",  # not JSON
                cond("c4", condition_status="ABSENT"),  # differs from c4 written earlier: both out
                json.dumps({"associated_participant": "a1"}),  # no id
                cond("c7", condition_concept=["HP:1"]),  # a list
                cond("c4"),  # a third copy of c4: skipped too
            ]
        )
        + "\n"
    )
    (b / "T-Condition.jsonl").write_text(
        "\n".join(
            [
                cond("b-c2", participant="b1"),
                cond("b-c2", participant="b1", associated_visit="v2"),  # differs, same batch: both skipped
                cond("b-c1", participant="b1", condition_status="ABSENT"),
            ]
        )
        + "\n"
    )

    result = load_conditions(LOAD, data / release, tmp_path / "logs", batch_size=2)
    counts = result.studies
    assert counts["A"].lines == 13
    assert (counts["A"].written, counts["A"].duplicates, counts["A"].failed, counts["A"].removed) == (2, 1, 1, 2)
    # Later copies of c3 and c4, c5, c6, no id, c7; c3 and c4's first copies, written in
    # earlier batches (of 2 lines), are removed.
    assert counts["A"].skipped == 7
    assert counts["A"].notes == {
        "with no condition_concept (written as N/A)": 1,
        "with no relationship_to_participant (written as N/A)": 1,
    }
    assert (counts["B"].written, counts["B"].skipped, counts["B"].removed) == (1, 2, 0)
    rows = query(
        """SELECT source_record_id, source_class, source_file, record_provenance, ordinal, visit_id, age_start_days,
                  age_end_days, age_start_slot, concept, status, relationship
           FROM hm.event WHERE release = %s ORDER BY 1""",
        (release,),
    )
    assert rows == [
        ("b-c1", "Condition", "T-Condition.jsonl", None, 3, None, None, None, "age_at_condition_start", "HP:1", "ABSENT", "ONESELF"),
        ("c1", "Condition", "T-Condition--data.jsonl", "STUDY_RECORD", 1, "v1", 100, 200, "age_at_condition_start", "HP:1", "PRESENT", "ONESELF"),
        ("c2", "Condition", "T-Condition--data.jsonl", None, 1, None, None, None, "age_at_condition_start", "N/A", "PRESENT", "N/A"),
    ]
    failures = [json.loads(line) for line in (result.run_dir / HM_INDEX_DB / "hm" / "event.failed.jsonl").read_text().splitlines()]
    assert len(failures) == result.failures == 12
    assert {f.get("line"): f["sqlstate"] for f in failures if f["sqlstate"]} == {9: "22P02"}

    # A rerun replaces the release's Condition rows only.
    again = load_conditions(LOAD, data / release, tmp_path / "logs")
    assert again.replaced == 3 and again.written == 3
    assert query("SELECT count(*) FROM hm.participant_ordinal WHERE release = %s", (release,)) == [(3,)]


def test_load_drug_exposure(database, tmp_path):
    release = "TEST-DRUG"
    data = tmp_path / "release"
    a = data / release / "A" / "harmonized"
    a.mkdir(parents=True)
    (a / "T-Participant.jsonl").write_text("\n".join(json.dumps({"id": p}) for p in ("a1", "a2")) + "\n")
    (a / "T-Condition.jsonl").write_text(
        json.dumps({"id": "shared", "associated_participant": "a1", "condition_concept": "HP:1"}) + "\n"
    )

    with pytest.raises(LoaderError, match="load-participant first"):
        load_drug_exposures(LOAD, data / release, tmp_path / "logs")
    load_participants(LOAD, data / release, tmp_path / "logs")
    load_conditions(LOAD, data / release, tmp_path / "logs")

    def drug(id_, participant="a1", **fields):
        return json.dumps({"id": id_, "associated_participant": participant, "drug_concept": "RXNORM:1",
                           "exposure_status": "PRESENT", "exposure_provenance": "MEDICATION_INVENTORY",
                           "route_concept": "OMOP:1", **fields})

    (a / "T-DrugExposure--data.jsonl").write_text(
        "\n".join(
            [
                drug("d1", associated_visit="v1", age_at_exposure_start=10, age_at_exposure_end=20),
                drug("d2", drug_concept=None, exposure_status="ABSENT"),  # concept N/A; ABSENT kept
                drug("d1", associated_visit="v1", age_at_exposure_start=10, age_at_exposure_end=20,
                     route_concept="OMOP:2"),  # differs only in an unloaded field: identical copy
                drug("d3", age_at_exposure_end="20"),  # not a number
                drug("d4", participant="a2", exposure_status=["PRESENT"]),  # a list
                drug("shared"),  # id of the Condition row: skipped, the Condition row stays
                drug("d5", participant="a2"),
            ]
        )
        + "\n"
    )
    result = load_drug_exposures(LOAD, data / release, tmp_path / "logs", batch_size=2)
    counts = result.studies["A"]
    assert (counts.lines, counts.written, counts.duplicates, counts.skipped, counts.removed, counts.failed) == (
        7, 3, 1, 3, 0, 0
    )
    assert counts.notes == {"with no drug_concept (written as N/A)": 1}
    assert result.problems == {
        "with a bad age_at_exposure_end (not a number)": 1,
        "with a bad exposure_status (not a single value)": 1,
        "with different content in different records with the same id": 1,
    }
    assert query(
        """SELECT source_record_id, source_class, source_file, record_provenance, ordinal, visit_id, age_start_days,
                  age_end_days, age_start_slot, concept, status, relationship
           FROM hm.event WHERE release = %s ORDER BY 1""",
        (release,),
    ) == [
        ("d1", "DrugExposure", "T-DrugExposure--data.jsonl", "MEDICATION_INVENTORY", 1, "v1", 10, 20,
         "age_at_exposure_start", "RXNORM:1", "PRESENT", None),
        ("d2", "DrugExposure", "T-DrugExposure--data.jsonl", "MEDICATION_INVENTORY", 1, None, None, None,
         "age_at_exposure_start", "N/A", "ABSENT", None),
        ("d5", "DrugExposure", "T-DrugExposure--data.jsonl", "MEDICATION_INVENTORY", 2, None, None, None,
         "age_at_exposure_start", "RXNORM:1", "PRESENT", None),
        ("shared", "Condition", "T-Condition.jsonl", None, 1, None, None, None,
         "age_at_condition_start", "HP:1", None, "N/A"),
    ]

    # A rerun replaces only the DrugExposure rows; a Condition rerun leaves them alone.
    again = load_drug_exposures(LOAD, data / release, tmp_path / "logs")
    assert again.replaced == 3 and again.written == 3
    assert load_conditions(LOAD, data / release, tmp_path / "logs").replaced == 1
    assert query("SELECT source_class, count(*) FROM hm.event WHERE release = %s GROUP BY 1 ORDER BY 1", (release,)) == [
        ("Condition", 1), ("DrugExposure", 3)
    ]


def test_load_measurement_observation(database, tmp_path):
    release = "TEST-MEAS"
    data = tmp_path / "release"
    a = data / release / "A" / "harmonized"
    a.mkdir(parents=True)
    (a / "T-Participant.jsonl").write_text("\n".join(json.dumps({"id": p}) for p in ("a1", "a2")) + "\n")

    with pytest.raises(LoaderError, match="load-participant first"):
        load_measurement_observations(LOAD, data / release, tmp_path / "logs")
    load_participants(LOAD, data / release, tmp_path / "logs")

    def obs(id_, participant="a1", **fields):
        return json.dumps({"id": id_, "associated_participant": participant, "associated_visit": "v1",
                           "observation_type": "OMOP:1", "method_type": "OMOP:9", **fields})

    # Written raw, so that 5.40 keeps its trailing zero in the file.
    (a / "T-MeasurementObservation--data.jsonl").write_text(
        "\n".join(
            [
                obs("m1", age_at_observation=100)[:-1] + ', "value_quantity": {"value_decimal": 5.40, "unit": "mg"}}',
                obs("m2", value_quantity={"value_integer": 7, "operator": "LESS_THAN", "unit": "%"}),
                obs("m3", value_quantity={"value_decimal": 2.5, "value_integer": 3}),  # decimal written, noted
                obs("m4", observation_type=None, value_quantity={"value_concept": "OMOP:5"}),  # N/A, no number
                obs("m5"),  # no value_quantity
                obs("m1", age_at_observation=100, value_quantity={"value_decimal": 5.4, "unit": "mg"},
                    method_type="OMOP:8"),  # same number and unloaded field differs: identical copy
                obs("m6", value_quantity=[1]),  # not an object
                obs("m7", value_quantity={"value_decimal": "5"}),  # not a number
                obs("m8", value_quantity={"value_integer": 2.5}),  # not a whole number
                obs("m9", value_quantity={"value_decimal": 1, "operator": ["<"]}),  # not a single value
                obs("m10", age_at_observation=1.5),  # age not a whole number
                obs("m2", value_quantity={"value_integer": 7, "operator": "LESS_THAN", "unit": "mmol"}),  # unit differs
                obs("m11", participant="a2", value_quantity={"value_decimal": -0.001, "unit": "g"}),
            ]
        )
        + "\n"
    )
    result = load_measurement_observations(LOAD, data / release, tmp_path / "logs", batch_size=4)
    counts = result.studies["A"]
    assert (counts.lines, counts.written, counts.duplicates, counts.skipped, counts.removed, counts.failed) == (
        13, 5, 1, 6, 1, 0
    )
    assert counts.notes == {
        "with no observation_type (written as N/A)": 1,
        "with value_quantity.value_decimal and value_integer different (value_decimal written)": 1,
    }
    assert result.problems == {
        "with a bad value_quantity (not an object)": 1,
        "with a bad value_quantity.value_decimal (not a number)": 1,
        "with a bad value_quantity.value_integer (not a whole number)": 1,
        "with a bad value_quantity.operator (not a single value)": 1,
        "with a bad age_at_observation (not a whole number)": 1,
        "with different content in different records with the same id": 2,  # m2: skipped and removed
    }
    rows = query(
        """SELECT source_record_id, source_file, record_provenance, ordinal, visit_id, age_start_days, age_end_days,
                  age_start_slot, concept, status, relationship, value_numeric::text, value_operator, unit
           FROM hm.event WHERE release = %s ORDER BY 1""",
        (release,),
    )
    f = "T-MeasurementObservation--data.jsonl"
    assert rows == [
        ("m1", f, None, 1, "v1", 100, None, "age_at_observation", "OMOP:1", None, None, "5.40", None, "mg"),
        ("m11", f, None, 2, "v1", None, None, "age_at_observation", "OMOP:1", None, None, "-0.001", None, "g"),
        ("m3", f, None, 1, "v1", None, None, "age_at_observation", "OMOP:1", None, None, "2.5", None, None),
        ("m4", f, None, 1, "v1", None, None, "age_at_observation", "N/A", None, None, None, None, None),
        ("m5", f, None, 1, "v1", None, None, "age_at_observation", "OMOP:1", None, None, None, None, None),
    ]
    again = load_measurement_observations(LOAD, data / release, tmp_path / "logs")
    assert again.replaced == 5 and again.written == 5


def test_load_checks(database, tmp_path):
    from bdc_portal_db_loader.loaders.release_check import CHECK_NAMES

    # The list matches hm.release_check's check_name constraint.
    (definition,) = query(
        "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
        "WHERE conrelid = 'hm.release_check'::regclass AND contype = 'c' AND pg_get_constraintdef(oid) LIKE '%%check_name%%'"
    )[0]
    assert re.findall(r"'(\w+)'::text", definition) == list(CHECK_NAMES)

    release = "TEST-CHECK"
    data = tmp_path / "release"
    a = data / release / "A" / "harmonized"
    a.mkdir(parents=True)
    (a / "T-Participant.jsonl").write_text(json.dumps({"id": "a1"}) + "\n")

    first = record_checks_passed(LOAD, data / release, tmp_path / "logs")  # before any participants
    assert not first.has_participants
    assert first.recorded == list(CHECK_NAMES) and first.replaced == []

    load_participants(LOAD, data / release, tmp_path / "logs")
    query("UPDATE hm.release_check SET passed = false, expected = 5 WHERE release = %s AND check_name = 'unit_missing' RETURNING 1",
          (release,))
    again = record_checks_passed(LOAD, data / release, tmp_path / "logs")
    assert again.has_participants and again.replaced == list(CHECK_NAMES)
    assert query(
        "SELECT count(*), bool_and(passed), sum(expected), sum(actual) FROM hm.release_check WHERE release = %s", (release,)
    ) == [(len(CHECK_NAMES), True, 0, 0)]
    # Retiring the release (load-participant starts it over) keeps the checks: they are history.
    load_participants(LOAD, data / release, tmp_path / "logs")
    assert query("SELECT count(*) FROM hm.release_check WHERE release = %s", (release,)) == [(len(CHECK_NAMES),)]
    # The load role can't delete them.
    with LOAD.connect(HM_INDEX_DB) as conn, pytest.raises(psycopg.errors.InsufficientPrivilege):
        conn.execute("DELETE FROM hm.release_check WHERE release = %s", (release,))


def test_load_all(database, tmp_path):
    from bdc_portal_db_loader.loaders.load_all import STEPS

    release = "TEST-ALL"
    data = tmp_path / "release"
    a = data / release / "A" / "harmonized"
    a.mkdir(parents=True)
    (a / "T-Participant.jsonl").write_text("\n".join(json.dumps({"id": p}) for p in ("a1", "a2")) + "\n")
    (a / "T-Condition.jsonl").write_text(json.dumps({"id": "c1", "associated_participant": "a1"}) + "\n")
    (a / "T-DrugExposure.jsonl").write_text(json.dumps({"id": "d1", "associated_participant": "zz"}) + "\n")  # skipped
    (a / "T-MeasurementObservation.jsonl").write_text(
        json.dumps({"id": "m1", "associated_participant": "a2", "value_quantity": {"value_decimal": 1.5}}) + "\n"
    )
    (a / "T-Procedure.jsonl").write_text(json.dumps({"id": "p1", "associated_participant": "a1"}) + "\n")

    result = load_all(LOAD, data / release, tmp_path / "logs")
    assert result.ok and result.not_run == []
    assert [s.command for s in result.steps] == list(STEPS)
    assert [s.summary for s in result.steps] == [
        "2 participants loaded, 0 failed record(s)",
        "1 Condition events loaded, 0 skipped record(s)",
        "0 DrugExposure events loaded, 1 skipped record(s)",  # skipped records don't stop load-all
        "1 MeasurementObservation events loaded, 0 skipped record(s)",
        "1 Procedure events loaded, 0 skipped record(s)",
        "0 closure rows, 0 pairs across classes left out",  # the events have no concepts
        "11 release checks recorded as passed, NOT verified",
    ]
    assert query("SELECT source_class, count(*) FROM hm.event WHERE release = %s GROUP BY 1 ORDER BY 1", (release,)) == [
        ("Condition", 1), ("MeasurementObservation", 1), ("Procedure", 1)
    ]
    # Each step's run folder is inside load-all's.
    assert sorted(p.name.split("_", 1)[1] for p in result.run_dir.iterdir() if p.is_dir()) == sorted(STEPS)
    summary = json.loads((result.run_dir / "summary.json").read_text())
    assert summary["ok"] and len(summary["steps"]) == 7

    # Without checks; a failing step stops the rest and the earlier steps stay committed.
    skipped = load_all(LOAD, data / release, tmp_path / "logs", include_checks=False)
    assert skipped.ok and [s.command for s in skipped.steps] == list(STEPS[:-1])
    with LOAD.connect(HM_INDEX_DB) as conn:
        conn.execute("SELECT pg_advisory_lock(hashtextextended(%s, 0))", (f"bdc_portal_db_loader:release:{release}",))
        locked = load_all(LOAD, data / release, tmp_path / "logs")
    assert not locked.ok and locked.failed_step.command == "load-participant"
    assert "another load" in locked.failed_step.error
    assert locked.not_run == list(STEPS[1:])
    assert query("SELECT count(*) FROM hm.event WHERE release = %s", (release,)) == [(3,)]  # as before


def test_load_term_closure(database, tmp_path):
    release = "TEST-CLOSURE"
    data = tmp_path / "release"
    a = data / release / "A" / "harmonized"
    a.mkdir(parents=True)
    (a / "T-Participant.jsonl").write_text(json.dumps({"id": "a1"}) + "\n")

    def cond(id_, concept):
        return json.dumps({"id": id_, "associated_participant": "a1", "condition_concept": concept,
                           "condition_status": "PRESENT", "relationship_to_participant": "ONESELF"})

    (a / "T-Condition.jsonl").write_text("\n".join([
        cond("c1", "MONDO:0005015"),   # diabetes mellitus
        cond("c2", "MONDO:0005148"),   # type 2 diabetes, under it
        cond("c3", "HP:0000822"),      # hypertension: no relation to the others
        cond("c4", "OMOP:1"),          # not in the KG: its self row only
    ]) + "\n")
    (a / "T-MeasurementObservation.jsonl").write_text(json.dumps(
        {"id": "m1", "associated_participant": "a1", "observation_type": "UBERON:1",
         "value_quantity": {"value_decimal": 1.0}}) + "\n")
    load_participants(LOAD, data / release, tmp_path / "logs")
    load_conditions(LOAD, data / release, tmp_path / "logs")
    load_measurement_observations(LOAD, data / release, tmp_path / "logs")

    kg = _kg(tmp_path / "kg.duckdb", [
        ("MONDO:0005148", "MONDO:0005015"),
        ("MONDO:0005148", "MONDO:0000001"),  # disease: no events, so not a term
        ("MONDO:0005148", "UBERON:1"),       # a Condition under a MeasurementObservation concept: left out
    ])
    result = load_term_closure(LOAD, data / release, tmp_path / "logs", kg=kg)
    expected = [
        ("HP:0000822", "HP:0000822"),
        ("MONDO:0005015", "MONDO:0005015"),
        ("MONDO:0005015", "MONDO:0005148"),
        ("MONDO:0005148", "MONDO:0005148"),
        ("OMOP:1", "OMOP:1"),
        ("UBERON:1", "UBERON:1"),
    ]
    assert query("SELECT ancestor, descendant FROM hm.term_closure WHERE release = %s ORDER BY 1, 2", (release,)) == expected
    assert (result.concepts, result.pairs, result.related, result.rows, result.replaced) == (5, 1, 2, 6, 0)
    assert result.dropped == [("UBERON:1", "MONDO:0005148")]

    again = load_term_closure(LOAD, data / release, tmp_path / "logs", kg=kg)  # replaces, doesn't add
    assert (again.rows, again.replaced) == (6, 6)
    assert query("SELECT count(*) FROM hm.term_closure WHERE release = %s", (release,)) == [(6,)]


def test_release_folder_without_participants_changes_nothing(database, tmp_path):
    release = "TEST-GUARD"
    good = tmp_path / "good" / release / "A" / "harmonized"
    good.mkdir(parents=True)
    (good / "T-Participant.jsonl").write_text(json.dumps({"id": "a1"}) + "\n")
    load_participants(LOAD, tmp_path / "good" / release, tmp_path / "logs")

    # Another folder with the same name but no Participant files (e.g. the wrong level).
    (tmp_path / "wrong" / release / "A").mkdir(parents=True)
    with pytest.raises(LoaderError, match="no Participant files"):
        load_participants(LOAD, tmp_path / "wrong" / release, tmp_path / "logs")
    assert query("SELECT participant_id FROM hm.participant_ordinal WHERE release = %s", (release,)) == [("a1",)]
    failed = load_all(LOAD, tmp_path / "wrong" / release, tmp_path / "logs", include_checks=False)
    assert failed.failed_step.command == "load-participant" and len(failed.not_run) == 5
    assert query("SELECT count(*) FROM hm.participant_ordinal WHERE release = %s", (release,)) == [(1,)]


def test_load_procedure(database, tmp_path):
    release = "TEST-PROC"
    data = tmp_path / "release"
    a = data / release / "A" / "harmonized"
    b = data / release / "B" / "harmonized"
    a.mkdir(parents=True)
    b.mkdir(parents=True)
    (a / "T-Participant.jsonl").write_text("\n".join(json.dumps({"id": p}) for p in ("a1", "a2")) + "\n")
    (b / "T-Participant.jsonl").write_text(json.dumps({"id": "b1"}) + "\n")  # B has no Procedure file

    with pytest.raises(LoaderError, match="load-participant first"):
        load_procedures(LOAD, data / release, tmp_path / "logs")
    load_participants(LOAD, data / release, tmp_path / "logs")

    def proc(id_, participant="a1", **fields):
        return json.dumps({"id": id_, "associated_participant": participant, "procedure_concept": "OMOP:4",
                           "procedure_status": "PRESENT", "procedure_provenance": "STUDY_RECORD", **fields})

    (a / "T-Procedure--data.jsonl").write_text(
        "\n".join(
            [
                proc("p1", associated_visit="v1", age_at_procedure=365,
                     quantity={"value_integer": 2}, affected_body_site={"site": "UBERON:1"}),  # not loaded
                proc("p2", procedure_concept="", procedure_status="ABSENT"),  # concept N/A; ABSENT kept
                proc("p3", age_at_procedure="365"),  # not a number
                proc("p4", age_at_procedure=2**31),  # out of range
                proc("p5", procedure_provenance=["STUDY_RECORD"]),  # a list
                proc("p6", participant="b1"),  # a participant of another study: looked up release-wide
                proc("p1", associated_visit="v1", age_at_procedure=365, quantity={"value_integer": 3}),  # identical copy
            ]
        )
        + "\n"
    )
    result = load_procedures(LOAD, data / release, tmp_path / "logs", batch_size=3)
    assert set(result.studies) == {"A", "B"}  # B: written by its participant's study
    counts = result.studies["A"]
    assert (counts.lines, counts.written, counts.duplicates, counts.skipped) == (7, 2, 1, 3)
    assert result.studies["B"].written == 1 and result.studies["B"].lines == 0
    assert counts.notes == {"with no procedure_concept (written as N/A)": 1}
    assert result.problems == {
        "with a bad age_at_procedure (not a number)": 1,
        "with a bad age_at_procedure (out of range)": 1,
        "with a bad procedure_provenance (not a single value)": 1,
    }
    assert query(
        """SELECT source_record_id, source_class, source_file, record_provenance, ordinal, visit_id, age_start_days,
                  age_end_days, age_start_slot, concept, status, relationship, value_numeric, value_operator, unit
           FROM hm.event WHERE release = %s ORDER BY 1""",
        (release,),
    ) == [
        ("p1", "Procedure", "T-Procedure--data.jsonl", "STUDY_RECORD", 1, "v1", 365, None, "age_at_procedure",
         "OMOP:4", "PRESENT", None, None, None, None),
        ("p2", "Procedure", "T-Procedure--data.jsonl", "STUDY_RECORD", 1, None, None, None, "age_at_procedure",
         "N/A", "ABSENT", None, None, None, None),
        ("p6", "Procedure", "T-Procedure--data.jsonl", "STUDY_RECORD", 3, None, None, None, "age_at_procedure",
         "OMOP:4", "PRESENT", None, None, None, None),
    ]
    again = load_procedures(LOAD, data / release, tmp_path / "logs")
    assert again.replaced == 3 and again.written == 3


SYNTHETIC = ROOT / "db" / "sql" / "synthetic"
NOISE_KEY = "k" * 40  # any 32+ characters; the same key gives the same noise


def _hm_snapshot(release):
    """What 01 writes, as comparable rows."""
    return {
        table: query(f"SELECT to_jsonb(t) - 'release' FROM hm.{table} t WHERE release = %s ORDER BY to_jsonb(t)::text",
                     (release,))
        for table in ("term_closure", "term_member", "group_range", "public_summary")
    }


def _catalog_snapshot(release):
    with ADMIN.connect(METADATA_DB) as conn:
        return {
            table: conn.execute(f"SELECT to_jsonb(t) - 'loaded_at' FROM catalog.{table} t WHERE release = %s "
                                "ORDER BY to_jsonb(t)::text", (release,)).fetchall()
            for table in ("release", "study", "term", "term_closure", "term_availability")
        }


def _clear_catalog(release):
    with ADMIN.connect(METADATA_DB) as conn:
        for table in ("term_availability", "term_closure", "term", "study", "release"):
            conn.execute(f"DELETE FROM catalog.{table} WHERE release = %s", (release,))


@needs_v1
def test_process_commands_match_the_sql_files(database, tmp_path):
    release_dir = V1
    release = release_dir.name
    assert load_all(LOAD, release_dir, tmp_path / "logs").ok

    # 1. The files, run as their comments say (session settings, the handoff copied over).
    with LOAD.connect(HM_INDEX_DB, autocommit=True) as conn:
        for name, value in (("release", release), ("confirm", "true"), ("noise_key", NOISE_KEY),
                            ("accept_demo_republication", "true")):
            conn.execute(f"SET synthetic.{name} = '{value}'")
        cur = conn.execute((SYNTHETIC / "01_refresh_index.sql").read_text())
        while cur.nextset():
            pass
        (handoff_sql,) = cur.fetchone()
        file_handoff = json.loads(conn.execute("SELECT current_setting('synthetic.handoff')").fetchone()[0])
    file_index = _hm_snapshot(release)
    _clear_catalog(release)
    with LOAD.connect(METADATA_DB, autocommit=True) as conn:
        conn.execute(handoff_sql)
        cur = conn.execute((SYNTHETIC / "02_refresh_catalog.sql").read_text())
        while cur.nextset():
            pass
    file_catalog = _catalog_snapshot(release)
    assert file_index["public_summary"] and file_catalog["term"]

    # 2. The commands, each on its own.
    _clear_catalog(release)
    with pytest.raises(psycopg.errors.RaiseException, match="synthetic.confirm"):
        refresh_index(LOAD, release_dir, tmp_path / "logs", noise_key=NOISE_KEY)  # not confirmed
    with pytest.raises(psycopg.errors.RaiseException, match="noise_key"):
        refresh_index(LOAD, release_dir, tmp_path / "logs", noise_key=None, confirm=True, accept_demo_republication=True)
    step01 = refresh_index(LOAD, release_dir, tmp_path / "logs", noise_key=NOISE_KEY, confirm=True,
                           accept_demo_republication=True)
    assert step01.handoff == file_handoff
    assert _hm_snapshot(release) == file_index
    step02 = refresh_catalog(LOAD, release_dir, tmp_path / "logs")
    assert step02.handoff == file_handoff  # read from the database, not handed over
    assert _catalog_snapshot(release) == file_catalog
    assert refresh_catalog(LOAD, release_dir, tmp_path / "logs").handoff == file_handoff  # re-runnable

    # 3. Read-only reports.
    step03 = verify_index(LOAD, release_dir, tmp_path / "logs")
    assert [r.title for r in step03.result_sets] == ["Row counts", "Overview row", "Ages per study",
                                                     "Published participant facets"]
    assert dict(step03.result_sets[0].rows)["public_summary"] == len(file_index["public_summary"])

    # 4. The audit reads the release's Participant files: all match, until a stored age differs.
    clean = audit_index_age(LOAD, release_dir, tmp_path / "logs")
    assert clean.participant_lines == 1000 and clean.needing_investigation == 0
    assert {row[1] for row in clean.result_sets[1].rows} == {"MATCH_MISSING_AGE"}
    with ADMIN.connect(HM_INDEX_DB) as conn:
        conn.execute("UPDATE hm.participant_attribute SET age_at_index_days = 5 WHERE release = %s AND ordinal = 1",
                     (release,))
    mismatch = audit_index_age(LOAD, release_dir, tmp_path / "logs")
    assert mismatch.needing_investigation == 1 and mismatch.result_sets[2].rows[0][-1] == "AGE_MISMATCH"
    with ADMIN.connect(HM_INDEX_DB) as conn:
        conn.execute("UPDATE hm.participant_attribute SET age_at_index_days = NULL WHERE release = %s AND ordinal = 1",
                     (release,))


def test_process_steps_are_independent_but_ordered(database, tmp_path):
    release = "TEST-PROCESS"
    release_dir = tmp_path / release
    a = release_dir / "A" / "harmonized"
    a.mkdir(parents=True)
    (a / "T-Participant.jsonl").write_text("\n".join(json.dumps({"id": f"p{i}"}) for i in range(30)) + "\n")
    (a / "T-Condition.jsonl").write_text("\n".join(
        json.dumps({"id": f"c{i}", "associated_participant": f"p{i}", "condition_concept": "HP:1" if i < 20 else "HP:2",
                    "condition_status": "PRESENT", "relationship_to_participant": "ONESELF"}) for i in range(30)) + "\n")
    (a / "T-ResearchStudy.jsonl").write_text(json.dumps({"id": "A", "name": "Study A", "description": "From a file"}) + "\n")
    assert load_all(LOAD, release_dir, tmp_path / "logs").ok

    # 02 before 01: refused, nothing written.
    with pytest.raises(LoaderError, match="process-01-refresh-index first"):
        refresh_catalog(LOAD, release_dir, tmp_path / "logs")
    result = process_all(LOAD, release_dir, tmp_path / "logs", noise_key=NOISE_KEY, confirm=True,
                         accept_demo_republication=True)
    assert result.ok, result.to_dict()
    from bdc_portal_db_loader.process.process_all import FAST_STEPS, STEPS

    assert [s.command for s in result.steps] == list(STEPS)
    fast = process_all(LOAD, release_dir, tmp_path / "logs", noise_key=NOISE_KEY, confirm=True,
                       accept_demo_republication=True, fast=True)
    assert fast.ok and [s.command for s in fast.steps] == list(FAST_STEPS)
    assert fast.steps[0].result.handoff == result.steps[0].result.handoff
    with ADMIN.connect(METADATA_DB) as conn:
        assert conn.execute("SELECT title, description FROM catalog.study WHERE release = %s", (release,)).fetchall() == [
            ("Study A", "From a file")  # the ResearchStudy file's labels
        ]
    # A failing step stops process-all (2 terms, at most 1 allowed); nothing after it runs.
    failed = process_all(LOAD, release_dir, tmp_path / "logs", noise_key=NOISE_KEY, confirm=True,
                         accept_demo_republication=True, max_terms=1)
    assert [s.ok for s in failed.steps] == [False] and failed.not_run == list(STEPS[1:])
    assert "exceed synthetic.max_terms" in failed.steps[0].error
    # Events changed after 01: 02 refuses until 01 has run again.
    with ADMIN.connect(HM_INDEX_DB) as conn:
        conn.execute("DELETE FROM hm.event WHERE release = %s AND concept = 'HP:2'", (release,))
    with pytest.raises(LoaderError, match="no longer match"):
        refresh_catalog(LOAD, release_dir, tmp_path / "logs")
    refresh_index(LOAD, release_dir, tmp_path / "logs", noise_key=NOISE_KEY, confirm=True, accept_demo_republication=True)
    assert refresh_catalog(LOAD, release_dir, tmp_path / "logs").terms == 2  # catalog terms are only ever added


def _generated_release(root, name, seed, participants=150, terms=12):
    """A release built to reach every branch of 01: three studies, a consent group shared by two
    studies (a group_range warning), all demographic codes, populations that are reported, below
    the minimum, or withheld (they would expose a group under 10), and several kinds of events."""
    import random

    rng = random.Random(seed)
    release_dir = root / name
    sexes = ["OMOP:8507", "OMOP:8532", "OMOP:45877986", "OMOP:8552", None]
    ethnicities = ["OMOP:38003563", "OMOP:38003564", "OMOP:45877986", None]
    races = ["OMOP:8527", "OMOP:8516", "OMOP:8515", "OMOP:8557", "OMOP:8657", "OMOP:38003615", "OMOP:45880900",
             "OMOP:45877986", "OMOP:8552"]
    concepts = [f"HP:{i:07d}" for i in range(terms)]
    studies = ["S1", "S2", "S3"]
    ids = []
    for index in range(participants):
        study = studies[index % 3] if index < participants - 12 else "S1"
        harmonized = release_dir / study / "harmonized"
        harmonized.mkdir(parents=True, exist_ok=True)
        pid = f"{name}-p{index}"
        ids.append(pid)
        consent = "SHARED" if study in ("S2", "S3") and index % 2 else f"{study}.c1"
        with (harmonized / "G-Participant.jsonl").open("a") as f:
            f.write(json.dumps({"id": pid, "consents": [consent]}) + "\n")
        demography = {"associated_participant": pid, "sex": rng.choice(sexes), "ethnicity": rng.choice(ethnicities),
                      "race": rng.sample(races, rng.choice([0, 1, 1, 2]))}
        with (harmonized / "G-Demography.jsonl").open("a") as f:
            f.write(json.dumps({k: v for k, v in demography.items() if v is not None}) + "\n")
        with (harmonized / "G-Condition.jsonl").open("a") as f:
            # Term i is common for small i and rare for large i: big, small and in-between populations.
            for c, concept in enumerate(concepts):
                if rng.random() < 0.9 / (1 + c):
                    f.write(json.dumps({"id": f"{pid}-c{c}", "associated_participant": pid, "condition_concept": concept,
                                        "condition_status": rng.choice(["PRESENT", "PRESENT", "ABSENT", "HISTORICAL"]),
                                        "relationship_to_participant": rng.choice(["ONESELF"] * 4 + ["OMOP:4277283"])}) + "\n")
        with (harmonized / "G-MeasurementObservation.jsonl").open("a") as f:
            if rng.random() < 0.6:
                f.write(json.dumps({"id": f"{pid}-m", "associated_participant": pid, "observation_type": "LOINC:1-8",
                                    "value_quantity": {"value_decimal": rng.random()}}) + "\n")
    return release_dir


def _set_baseline_ages(release, seed):
    """Baseline ages for the age-bin facets, including 0 and the open top bin (>= 32850 days)."""
    import random

    rng = random.Random(seed)
    with ADMIN.connect(HM_INDEX_DB) as conn:
        for (ordinal,) in conn.execute("SELECT ordinal FROM hm.participant_attribute WHERE release = %s", (release,)).fetchall():
            age = rng.choice([None, 0, 3649, 3650, 20000, 32849, 32850, 40000, rng.randrange(0, 36500)])
            conn.execute("UPDATE hm.participant_attribute SET age_at_baseline_days = %s WHERE release = %s AND ordinal = %s",
                         (age, release, ordinal))


@pytest.mark.parametrize("seed", [1, 2])
def test_refresh_index_fast_matches_the_sql_file(database, tmp_path, seed):
    release = f"TEST-FAST-{seed}"
    release_dir = _generated_release(tmp_path, release, seed)
    assert load_all(LOAD, release_dir, tmp_path / "logs").ok
    _set_baseline_ages(release, seed)

    slow = refresh_index(LOAD, release_dir, tmp_path / "logs", noise_key=NOISE_KEY, confirm=True,
                         accept_demo_republication=True)
    from_file = _hm_snapshot(release)
    statuses = {row[0]["total_status"] for row in from_file["public_summary"]}
    assert statuses == {"REPORTED", "BELOW_MIN_COUNT", "WITHHELD"}  # every branch reached
    assert any(row[0]["facets"].get("participants") for row in from_file["public_summary"])  # age bins
    assert slow.warnings  # the shared consent group

    fast = refresh_index_fast(LOAD, release_dir, tmp_path / "logs", noise_key=NOISE_KEY, confirm=True,
                              accept_demo_republication=True)
    assert _hm_snapshot(release) == from_file
    assert fast.handoff == slow.handoff
    assert (fast.public_rows, fast.reported_rows, fast.warnings) == (slow.public_rows, slow.reported_rows, slow.warnings)
    # A different key gives different counts (the noise is keyed).
    refresh_index_fast(LOAD, release_dir, tmp_path / "logs", noise_key="z" * 40, confirm=True,
                       accept_demo_republication=True)
    assert _hm_snapshot(release)["public_summary"] != from_file["public_summary"]


@needs_v1
def test_refresh_index_fast_refuses_like_the_file(database, tmp_path):
    release_dir = V1
    assert load_participants(LOAD, release_dir, tmp_path / "logs").participants
    ok = {"noise_key": NOISE_KEY, "confirm": True, "accept_demo_republication": True}
    for change, message in (({"confirm": False}, "synthetic.confirm=true"),
                            ({"noise_key": "short"}, "synthetic.noise_key"),
                            ({"accept_demo_republication": False}, "accept_demo_republication=true"),
                            ({"max_terms": 0}, "max_terms must be 1..500")):
        with pytest.raises(LoaderError, match=re.escape(message)):
            refresh_index_fast(LOAD, release_dir, tmp_path / "logs", **{**ok, **change})
        with pytest.raises(psycopg.errors.RaiseException, match=re.escape(message)):
            refresh_index(LOAD, release_dir, tmp_path / "logs", **{**ok, **change})
    # Too many terms: both refuse, nothing written.
    assert load_all(LOAD, release_dir, tmp_path / "logs", include_checks=False).ok
    with pytest.raises(LoaderError, match="36 terms exceed synthetic.max_terms=10"):
        refresh_index_fast(LOAD, release_dir, tmp_path / "logs", **ok, max_terms=10)
    assert query("SELECT count(*) FROM hm.public_summary WHERE release = %s", (release_dir.name,)) == [(0,)]


@needs_v1
def test_truncate(database, tmp_path):
    # Runs last: it empties everything. Some data first, including a release check.
    release_dir = V1
    assert load_all(LOAD, release_dir, tmp_path / "logs").ok
    count_all = "SELECT count(*) FROM hm.participant_ordinal"

    # rebuild_job may not: nothing changes.
    with pytest.raises(LoaderError, match=r"rebuild_job may not truncate 22 table\(s\), so nothing was changed"):
        truncate_all(LOAD)
    assert query(count_all)[0][0] > 0

    report = truncate_all(SETUP)
    assert report.tables == 22 and report.rows[HM_INDEX_DB]["hm.release_check"] >= 11  # history is emptied too
    for db in (METADATA_DB, HM_INDEX_DB):
        with ADMIN.connect(db) as conn:
            counts = conn.execute(
                "SELECT n.nspname, c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
                "WHERE c.relkind IN ('r', 'p') AND NOT c.relispartition AND n.nspname IN ('hm', 'catalog', 'access')"
            ).fetchall()
            for schema, table in counts:
                assert conn.execute(f'SELECT count(*) FROM "{schema}"."{table}"').fetchone() == (0,), (schema, table)
    # The release partitions are still there (empty), and the release loads again.
    assert query("SELECT count(*) FROM pg_inherits WHERE inhparent = 'hm.event'::regclass")[0][0] > 0
    assert load_participants(LOAD, release_dir, tmp_path / "logs").participants == 1000




@needs_v1
def test_core_fingerprint_streams_the_same_hash(database, tmp_path):
    """common.core_fingerprint hashes the same text as 01_refresh_index.sql's snapshot query,
    without building the snapshot on the server."""
    from bdc_portal_db_loader.process.common import core_fingerprint

    release_dir = V1
    assert load_all(LOAD, release_dir, tmp_path / "logs").ok
    snapshot = """
      WITH core AS (SELECT jsonb_object_agg(name,body) AS body FROM (
        SELECT 'participant_ordinal' name,coalesce(jsonb_agg(to_jsonb(t) ORDER BY ordinal),'[]') body FROM hm.participant_ordinal t WHERE release=%(r)s
        UNION ALL SELECT 'participant_attribute',coalesce(jsonb_agg(to_jsonb(t) ORDER BY ordinal),'[]') FROM hm.participant_attribute t WHERE release=%(r)s
        UNION ALL SELECT 'event',coalesce(jsonb_agg(to_jsonb(t) ORDER BY source_record_id COLLATE "C"),'[]') FROM hm.event t WHERE release=%(r)s
        UNION ALL SELECT 'release_check',coalesce(jsonb_agg(to_jsonb(t) ORDER BY check_name COLLATE "C"),'[]') FROM hm.release_check t WHERE release=%(r)s) q)
      SELECT encode(sha256(convert_to(body::text,'UTF8')),'hex') FROM core"""
    for release in (release_dir.name, "NO-SUCH-RELEASE"):  # also all four tables empty
        with LOAD.connect(HM_INDEX_DB) as conn:
            with conn.transaction():
                streamed, counts = core_fingerprint(conn, release)
            (expected,) = conn.execute(snapshot, {"r": release}).fetchone()
        assert streamed == expected, release
    assert counts == {"event": 0, "release_check": 0, "participant_ordinal": 0, "participant_attribute": 0}


@needs_v1
def test_process_refresh_and_report(database, tmp_path):
    from bdc_portal_db_loader.process.process_all import REFRESH_STEPS, REPORT_STEPS

    release_dir = V1
    assert load_all(LOAD, release_dir, tmp_path / "logs").ok
    refreshed = process_refresh(LOAD, release_dir, tmp_path / "logs", noise_key=NOISE_KEY, confirm=True,
                                accept_demo_republication=True, fast=True)
    assert refreshed.ok and [s.command for s in refreshed.steps] == ["process-01-refresh-index-fast", REFRESH_STEPS[1]]
    assert refreshed.steps[0].result.public_rows == 667
    # The report changes nothing: the same rows before and after.
    before = _hm_snapshot(release_dir.name)
    report = process_report(LOAD, release_dir, tmp_path / "logs")
    assert report.ok and [s.command for s in report.steps] == list(REPORT_STEPS)
    assert dict(report.steps[0].result.result_sets[0].rows)["public_summary"] == 667
    assert report.steps[1].result.needing_investigation == 0
    assert _hm_snapshot(release_dir.name) == before
    # Without the noise key, the refresh stops at step 01 and step 02 doesn't run.
    failed = process_refresh(LOAD, release_dir, tmp_path / "logs", noise_key=None, confirm=True,
                             accept_demo_republication=True)
    assert not failed.ok and failed.not_run == [REFRESH_STEPS[1]]


def test_connections_limit_abandoned_sessions():
    show = "SELECT current_setting('idle_in_transaction_session_timeout'), current_setting('client_connection_check_interval')"
    with ADMIN.connect("postgres", autocommit=True) as conn:
        on_windows = "Visual C++" in conn.execute("SELECT version()").fetchone()[0]
    expected = ("10min", "0" if on_windows else "5s")
    with ADMIN.connect("postgres") as conn:
        assert not conn.autocommit
        assert conn.execute(show).fetchone() == expected
        conn.rollback()  # the settings belong to the session, not the transaction
        assert conn.execute(show).fetchone() == expected
