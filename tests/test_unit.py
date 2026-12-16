"""Tests that need no database."""

from pathlib import Path

import pytest

from bdc_portal_db_loader.cli import command_name
from bdc_portal_db_loader.errors import LoaderError
from bdc_portal_db_loader.schema_setup import make_rerunnable
from bdc_portal_db_loader.sources import (
    Release,
    find_class_files,
    is_class_file,
    read_lines,
    resolve_release,
)

SQL_DIR = Path(__file__).parents[1] / "db" / "sql" / "setup"


@pytest.mark.parametrize(
    ("name", "class_name", "expected"),
    [
        ("SYNTH-Participant.jsonl", "Participant", True),
        ("Participant.jsonl", "Participant", True),
        ("x_Participant.json", "Participant", True),
        ("SYNTH-Participant.tsv", "Participant", False),
        ("SYNTH-MeasurementObservation.jsonl", "Observation", False),
        ("SYNTH-Observation.jsonl", "Observation", True),
        ("SYNTH-NotParticipant.jsonl", "Participant", False),
        ("SYNTH1-Participant--data.jsonl", "Participant", True),
        ("SYNTHETIC.Participant.jsonl", "Participant", True),
        ("SYNTHETIC.MeasurementObservation.jsonl", "Observation", False),
        ("SYNTH1-Participant--data.yaml", "Participant", False),
        ("SYNTH1-MeasurementObservation--data.jsonl", "Observation", False),
        ("SYNTH1-MeasurementObservationSet--data.jsonl", "MeasurementObservation", False),
        ("SYNTH-ParticipantX.jsonl", "Participant", False),
    ],
)
def test_is_class_file(tmp_path, name, class_name, expected):
    path = tmp_path / name
    path.write_text("")
    assert is_class_file(path, class_name) is expected


def test_discovery(tmp_path):
    for study in ("B", "A"):
        harmonized = tmp_path / "R1" / study / "harmonized"
        harmonized.mkdir(parents=True)
        (harmonized / "P-Participant.jsonl").write_text("{}\n")
        (harmonized / "P-Participant.tsv").write_text("")
    (tmp_path / "R1" / "C").mkdir()  # no harmonized folder: skipped
    release = resolve_release(tmp_path / "R1")
    assert release == Release("R1", tmp_path / "R1")
    files = find_class_files(release, "Participant")
    assert [(f.release, f.study, f.path.name) for f in files] == [
        ("R1", "A", "P-Participant.jsonl"), ("R1", "B", "P-Participant.jsonl")
    ]


def test_release_from_path(tmp_path, monkeypatch):
    (tmp_path / "data" / "2026.10").mkdir(parents=True)
    expected = Release("2026.10", tmp_path / "data" / "2026.10")
    # Absolute, relative to the current directory, with a trailing separator or "..".
    assert resolve_release(tmp_path / "data" / "2026.10") == expected
    monkeypatch.chdir(tmp_path)
    assert resolve_release("data/2026.10") == expected
    assert resolve_release(Path("data") / "2026.10") == expected
    assert resolve_release("data/2026.10/") == expected
    assert resolve_release("data/other/../2026.10") == expected
    monkeypatch.chdir(tmp_path / "data" / "2026.10")
    assert resolve_release(".") == expected
    assert resolve_release(" . ") == expected  # surrounding spaces (e.g. from an environment variable)


def test_release_path_errors(tmp_path):
    with pytest.raises(LoaderError, match="not found"):
        resolve_release(tmp_path / "missing")
    (tmp_path / "x.jsonl").write_text("")
    with pytest.raises(LoaderError, match="not found"):
        resolve_release(tmp_path / "x.jsonl")  # a file, not a folder
    with pytest.raises(LoaderError, match="no release folder"):
        resolve_release("")
    for bad in ("-starts-with-dash", "has space", "x" * 32):
        (tmp_path / bad).mkdir()
        with pytest.raises(LoaderError, match="can't be a release name"):
            resolve_release(tmp_path / bad)
    (tmp_path / ("x" * 31)).mkdir()
    assert resolve_release(tmp_path / ("x" * 31)).name == "x" * 31


def test_read_lines_streams_raw_lines(tmp_path):
    path = tmp_path / "x.jsonl"
    path.write_text('{"id": "a"}\n\n  not json  \n{"id": "b"}\n')
    assert [(r.line, r.text) for r in read_lines(path)] == [(1, '{"id": "a"}'), (3, "not json"), (4, '{"id": "b"}')]


@pytest.mark.parametrize("script", ["metadata.sql", "hm_index.sql"])
def test_setup_scripts_can_be_made_rerunnable(script):
    text = make_rerunnable((SQL_DIR / script).read_text(encoding="utf-8"), script)
    assert "CREATE TABLE IF NOT EXISTS" in text
    # The CREATE TABLE inside create_release_partitions' body is left as it is.
    if script == "hm_index.sql":
        assert "EXECUTE format('CREATE TABLE hm.%I PARTITION OF" in text


def test_unknown_create_statement_is_refused():
    with pytest.raises(LoaderError, match="CREATE TYPE"):
        make_rerunnable("CREATE TYPE t AS ENUM ('a');\n")


def test_command_names():
    assert command_name("DrugExposure") == "load-drug-exposure"
    assert command_name("SdohObservation") == "load-sdoh-observation"
    assert command_name("Visit") == "load-visit"


def test_event_command_names():
    from bdc_portal_db_loader.loaders.condition import CONDITION
    from bdc_portal_db_loader.loaders.drug_exposure import DRUG_EXPOSURE
    from bdc_portal_db_loader.loaders.measurement_observation import (
        MEASUREMENT_OBSERVATION,
    )
    from bdc_portal_db_loader.loaders.procedure import PROCEDURE

    classes = (CONDITION, DRUG_EXPOSURE, MEASUREMENT_OBSERVATION, PROCEDURE)
    assert [c.command for c in classes] == [
        "load-condition", "load-drug-exposure", "load-measurement-observation", "load-procedure"
    ]
    assert all(c.command == command_name(c.class_name) for c in classes)


SYNTHETIC_DIR = Path(__file__).parents[1] / "db" / "sql" / "synthetic"


def _normalized(sql):
    return " ".join(sql.split())


def test_process_sql_matches_the_files():
    import re

    from bdc_portal_db_loader.process import (
        audit_index_age,
        refresh_catalog,
        refresh_index,
        verify_index,
    )
    from bdc_portal_db_loader.process.common import sql_file_statements

    # 01: the file's DO block without its raw-table study-label lookup (and the variable for it).
    file01 = (SYNTHETIC_DIR / "01_refresh_index.sql").read_text()
    do01 = file01[file01.index("DO $refresh$"):file01.index("$refresh$;") + len("$refresh$;")]
    lookup = do01[do01.index("  -- Optional raw study labels."):do01.index("  SELECT coalesce(jsonb_agg(jsonb_build_object('id',s,'title'")]
    assert "json_object" in lookup
    expected01 = do01.replace(lookup, "  -- Study labels: none here (source_meta stays empty); "
                                      "process-02-refresh-catalog reads ResearchStudy files.\n")
    expected01 = expected01.replace("  source_oid oid;\n", "")
    assert refresh_index.REFRESH_INDEX.strip() == expected01
    # 02: the DO block and the closing SELECT, character for character.
    file02 = (SYNTHETIC_DIR / "02_refresh_catalog.sql").read_text()
    assert refresh_catalog.REFRESH_CATALOG.strip() in file02
    assert refresh_catalog.REFRESH_CATALOG_RESULT.strip() in file02
    # 03: the file's statements, in order.
    statements03 = sql_file_statements((SYNTHETIC_DIR / "03_verify_index.sql").read_text())
    assert [_normalized(q) for _, q in verify_index.QUERIES] == [
        s for s in statements03 if s not in ("BEGIN READ ONLY", "COMMIT")
    ]
    # 04: the file's statements, with the raw-records CTE replaced by the one reading %(lines)s.
    cte = re.compile(r"source_records AS \(.*?\), parsed AS", re.S)
    ours = cte.search(audit_index_age.QUERIES[1][1]).group(0)
    assert "%(lines)s" in ours and "json_object" not in ours
    statements04 = sql_file_statements((SYNTHETIC_DIR / "04_audit_index_age.sql").read_text())[2:-1]
    assert [_normalized(q) for _, q in audit_index_age.QUERIES] == [
        _normalized(cte.sub(lambda m: ours, s)) for s in statements04
    ]


def test_the_package_reads_no_raw_records_table():
    package = Path(__file__).parents[1] / "src" / "bdc_portal_db_loader"
    for path in package.rglob("*.py"):
        text = path.read_text(encoding="utf-8").lower()
        assert "dp_data" not in text and "json_object" not in text, path


def test_process_command_names_follow_the_files():
    from bdc_portal_db_loader.process.process_all import STEPS

    files = sorted(p.stem for p in SYNTHETIC_DIR.glob("*.sql"))
    assert list(STEPS) == ["process-" + f.replace("_", "-") for f in files]


def _kg(path, closure):
    """A DuckDB file with the Monarch KG's closure table (subject_id under object_id)."""
    import duckdb

    con = duckdb.connect(str(path))
    con.execute("CREATE TABLE closure (subject_id VARCHAR, predicate_id VARCHAR, object_id VARCHAR)")
    if closure:
        con.executemany("INSERT INTO closure VALUES (?, 'rdfs:subClassOf', ?)", closure)
    con.close()
    return str(path)


def test_kg_pairs_keep_concept_pairs_only(tmp_path):
    from bdc_portal_db_loader.loaders.term_closure import kg_pairs

    kg = _kg(tmp_path / "kg.duckdb", [
        ("MONDO:0005148", "MONDO:0005015"),  # type 2 diabetes under diabetes mellitus
        ("MONDO:0005015", "MONDO:0000001"),  # diabetes under disease: disease isn't a concept
        ("MONDO:0005148", "MONDO:0000001"),
        ("MONDO:0005015", "MONDO:0005015"),  # the KG's own self rows aren't repeated
        ("HP:0000822", "HP:0000118"),
    ])
    # Prefixes match case-insensitively; the concept's spelling is kept.
    assert kg_pairs(kg, ["MONDO:0005015", "mondo:0005148", "HP:0000822", "OMOP:1"]) == [
        ("MONDO:0005015", "mondo:0005148"),
    ]
    assert kg_pairs(kg, []) == []


def test_kg_pairs_errors(tmp_path):
    from bdc_portal_db_loader.loaders.term_closure import kg_pairs

    kg = _kg(tmp_path / "kg.duckdb", [])
    with pytest.raises(LoaderError, match="differ only in prefix case"):
        kg_pairs(kg, ["MONDO:1", "mondo:1"])
    with pytest.raises(LoaderError, match="can't open the Monarch KG"):
        kg_pairs(str(tmp_path / "missing" / "kg.duckdb"), ["MONDO:1"])


def test_pairs_across_classes_are_left_out():
    from bdc_portal_db_loader.loaders.term_closure import same_class_pairs

    classes = {"A": ["Condition"], "B": ["Condition"], "C": ["MeasurementObservation"],
               "D": ["Condition", "MeasurementObservation"]}
    kept, dropped = same_class_pairs([("A", "B"), ("A", "C"), ("D", "A"), ("A", "D")], classes)
    assert kept == [("A", "B")]
    assert dropped == [("A", "C"), ("D", "A"), ("A", "D")]


def test_load_all_runs_the_term_closure_before_the_checks():
    from bdc_portal_db_loader.loaders.load_all import STEPS

    assert STEPS[-2:] == ("load-term-closure", "load-checks")
