"""Tests that need no database."""

from pathlib import Path

import pytest

from bdc_portal_db_loader.cli import command_name
from bdc_portal_db_loader.errors import LoaderError
from bdc_portal_db_loader.schema_setup import make_rerunnable
from bdc_portal_db_loader.sources import (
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
    assert resolve_release(tmp_path, None) == "R1"
    files = find_class_files(tmp_path, "R1", "Participant")
    assert [(f.study, f.path.name) for f in files] == [("A", "P-Participant.jsonl"), ("B", "P-Participant.jsonl")]


def test_release_must_be_chosen_when_several(tmp_path):
    (tmp_path / "R1").mkdir()
    (tmp_path / "R2").mkdir()
    with pytest.raises(LoaderError, match="--release"):
        resolve_release(tmp_path, None)
    assert resolve_release(tmp_path, "R2") == "R2"
    with pytest.raises(LoaderError, match="not found"):
        resolve_release(tmp_path, "R3")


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
