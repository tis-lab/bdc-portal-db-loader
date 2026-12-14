"""Tests of load-term-closure that need no database (a fake connection stands in for psycopg)."""

from contextlib import contextmanager

import pytest

from bdc_portal_db_loader.errors import LoaderError
from bdc_portal_db_loader.loaders import term_closure as tc
from bdc_portal_db_loader.settings import HM_INDEX_DB, METADATA_DB

GOOD = "release,ancestor,descendant\nR1,MONDO:1,MONDO:1\nR1,MONDO:1,HP:2\nR1,HP:2,HP:2\nR1,MONDO:1,HP:2\n"
ROWS = [("HP:2", "HP:2"), ("MONDO:1", "HP:2"), ("MONDO:1", "MONDO:1")]


def write(tmp_path, text, name="term_closure.csv"):
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return path


def release_dir(tmp_path, name="R1"):
    folder = tmp_path / name
    folder.mkdir(exist_ok=True)
    return folder


def test_reads_sorted_unique_rows(tmp_path):
    assert tc.read_closure(write(tmp_path, GOOD)) == ("R1", ROWS)


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("a,b,c\nR1,X:1,X:2\n", "header"),
        ("release,ancestor,descendant\n", "no rows"),
        ("release,ancestor,descendant\nR1,X:1,X:2\nR2,X:1,X:2\n", "exactly one release"),
        ("release,ancestor,descendant\nR1,X:1,X:2'; DROP TABLE t;--\n", "invalid CURIE"),
        ("release,ancestor,descendant\nR1,nocolon,X:2\n", "invalid CURIE"),
        ("release,ancestor,descendant\nbad release,X:1,X:2\n", "invalid release"),
    ],
)
def test_refuses_a_bad_file(tmp_path, text, message):
    with pytest.raises(LoaderError, match=message):
        tc.read_closure(write(tmp_path, text))


def test_a_missing_file_is_a_loader_error(tmp_path):
    with pytest.raises(LoaderError, match="cannot read"):
        tc.read_closure(tmp_path / "nope.csv")


def test_partition_names_follow_hm_release_suffix():
    assert tc.partition_name("2026-12-11-SYNTH-V2") == "term_closure_r2026_12_11_synth_v2"
    assert tc.partition_name("2026.10") == "term_closure_r2026_10"


@pytest.mark.parametrize("value", ["2026-12-02", "kg.1_2", None])
def test_kg_version_accepts(value):
    assert tc.check_kg_version(value) == value


@pytest.mark.parametrize("value", ["", "a b", "x;y", "'", "a" * 41])
def test_kg_version_refuses(value):
    with pytest.raises(LoaderError, match="kg-version"):
        tc.check_kg_version(value)


def test_the_generated_sql_names_its_database_and_never_deletes():
    hm, catalog = tc.render_sql("hm", "R1", ROWS), tc.render_sql("catalog", "R1", ROWS)
    assert "INSERT INTO hm.term_closure" in hm and "current_database() <> 'bdc_dp_hm_index'" in hm
    assert "to_regclass('hm.term_closure_rr1')" in hm
    assert "INSERT INTO catalog.term_closure" in catalog and "current_database() <> 'bdc_dp_metadata'" in catalog
    assert "catalog.release" in catalog
    for sql in (hm, catalog):
        assert "ON CONFLICT DO NOTHING" in sql and "synthetic.confirm" in sql
        assert "DELETE" not in sql and "TRUNCATE" not in sql
        assert "('MONDO:1','HP:2')" in sql


def test_large_closures_are_split_into_batches():
    rows = [(f"X:{i}", f"X:{i}") for i in range(tc.SQL_BATCH * 2 + 1)]
    sql = tc.render_sql("hm", "R1", rows)
    assert sql.count("-- batch ") == 3 and f"expected constant integer := {len(rows)}" in sql


def test_sql_out_writes_both_files_and_checks_the_release(tmp_path):
    csv_path = write(tmp_path, GOOD)
    paths = tc.write_sql_files(release_dir(tmp_path), csv_path, tmp_path / "out")
    assert [p.name for p in paths] == ["load_term_closure_hm.sql", "load_term_closure_catalog.sql"]
    assert all(p.exists() for p in paths)
    with pytest.raises(LoaderError, match="is for release 'R1'"):
        tc.write_sql_files(release_dir(tmp_path, "OTHER"), csv_path, tmp_path / "out2")


# ---------------------------------------------------------------------------------------
# The load, against a fake connection
# ---------------------------------------------------------------------------------------


class FakeCursor:
    def __init__(self, row=None, rowcount=-1):
        self._row, self.rowcount = row, rowcount

    def fetchone(self):
        return self._row


class FakeDatabase:
    def __init__(self, name, *, has_partition=True, has_release=True, rows=()):
        self.name, self.has_partition, self.has_release = name, has_partition, has_release
        self.rows, self.kg_version, self.statements = set(rows), None, []


class FakeConn:
    def __init__(self, db):
        self.db = db

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    @contextmanager
    def transaction(self):
        yield

    def execute(self, sql, params=None):
        db, params = self.db, params or {}
        db.statements.append(sql.strip().split("\n")[0][:40])
        if "pg_try_advisory_xact_lock" in sql:
            return FakeCursor((True,))
        if "set_config" in sql:
            return FakeCursor()
        if "to_regclass" in sql:
            return FakeCursor((params["name"] if db.has_partition else None,))
        if "SELECT 1 FROM catalog.release" in sql:
            return FakeCursor((1,) if db.has_release else None)
        if sql.lstrip().startswith("INSERT INTO"):
            new = set(zip(params["ancestors"], params["descendants"], strict=True)) - db.rows
            db.rows |= new
            return FakeCursor(rowcount=len(new))
        if "SELECT count(*)" in sql:
            return FakeCursor((len(db.rows),))
        if sql.lstrip().startswith("UPDATE catalog.release"):
            db.kg_version = params["kg"]
            return FakeCursor()
        raise AssertionError(f"unexpected SQL: {sql}")


class FakeSettings:
    def __init__(self, **databases):
        self.databases = {HM_INDEX_DB: databases["hm"], METADATA_DB: databases["catalog"]}

    def connect(self, dbname, *, autocommit=False):
        return FakeConn(self.databases[dbname])

    def describe(self):
        return "rebuild_job@fake"


def load(tmp_path, settings, **kwargs):
    return tc.load_term_closure(settings, release_dir(tmp_path), tmp_path / "logs",
                                closure=write(tmp_path, GOOD), **kwargs)


def test_loads_both_databases_and_records_the_kg_version(tmp_path):
    hm, catalog = FakeDatabase("hm"), FakeDatabase("catalog")
    result = load(tmp_path, FakeSettings(hm=hm, catalog=catalog), kg_version="2026-12-02")
    assert hm.rows == set(ROWS) and catalog.rows == set(ROWS)
    assert (result.hm_added, result.hm_total, result.catalog_added, result.catalog_total) == (3, 3, 3, 3)
    assert catalog.kg_version == "2026-12-02" and hm.kg_version is None
    assert "3 closure rows in the file" in result.summary()


def test_existing_rows_are_kept_and_not_counted_as_added(tmp_path):
    hm = FakeDatabase("hm", rows=[("HP:2", "HP:2"), ("OTHER:1", "OTHER:1")])
    catalog = FakeDatabase("catalog")
    result = load(tmp_path, FakeSettings(hm=hm, catalog=catalog))
    assert result.hm_added == 2 and result.hm_total == 4        # the extra row is left alone
    assert ("OTHER:1", "OTHER:1") in hm.rows


def test_running_it_again_adds_nothing(tmp_path):
    settings = FakeSettings(hm=FakeDatabase("hm"), catalog=FakeDatabase("catalog"))
    load(tmp_path, settings)
    again = load(tmp_path, settings)
    assert (again.hm_added, again.catalog_added) == (0, 0)


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [({"has_partition": False}, "has no hm partitions"), ({"has_release": False}, "not in catalog.release")],
)
def test_refuses_before_writing_anything_when_a_precondition_is_missing(tmp_path, kwargs, message):
    hm = FakeDatabase("hm", **({"has_partition": kwargs["has_partition"]} if "has_partition" in kwargs else {}))
    catalog = FakeDatabase("catalog", **({"has_release": kwargs["has_release"]} if "has_release" in kwargs else {}))
    with pytest.raises(LoaderError, match=message):
        load(tmp_path, FakeSettings(hm=hm, catalog=catalog))
    assert hm.rows == set() and catalog.rows == set()           # neither database was written


def test_refuses_a_file_for_another_release(tmp_path):
    with pytest.raises(LoaderError, match="is for release 'R1'"):
        tc.load_term_closure(FakeSettings(hm=FakeDatabase("hm"), catalog=FakeDatabase("catalog")),
                             release_dir(tmp_path, "OTHER"), tmp_path / "logs", closure=write(tmp_path, GOOD))
