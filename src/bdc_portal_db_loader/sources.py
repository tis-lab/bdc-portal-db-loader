"""Finding and reading the release files.

Layout: <data dir>/<release>/<study>/harmonized/<prefix><Class>.jsonl (or .json), where the
prefix is optional and ends in a non-alphanumeric character (e.g. "SYNTH-Participant.jsonl").
Other files, such as the .tsv copies, are ignored. Files are JSON Lines and are streamed:
memory use does not grow with file size.

All of this module is Python logic (there is no SQL here): which files belong to a class,
the order studies and files are read in (by name), and splitting files into lines.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from bdc_portal_db_loader.errors import LoaderError

log = logging.getLogger(__name__)

HARMONIZED_DIR = "harmonized"
JSON_SUFFIXES = (".jsonl", ".json")


@dataclass(frozen=True)
class SourceFile:
    release: str
    study: str
    class_name: str
    path: Path


@dataclass(frozen=True)
class SourceLine:
    """One non-blank line of a source file, as text: the loaders' SQL parses it."""

    line: int
    text: str


def list_releases(data_dir: str | Path) -> list[str]:
    data_dir = Path(data_dir)
    if not data_dir.is_dir():
        raise LoaderError(f"data directory not found: {data_dir} (set --data-dir or BDC_DATA_DIR)")
    return sorted(p.name for p in data_dir.iterdir() if p.is_dir())


def resolve_release(data_dir: str | Path, release: str | None) -> str:
    """The release to load: the one named, or the only one there is."""
    releases = list_releases(data_dir)
    if release:
        if release not in releases:
            raise LoaderError(f"release {release!r} not found in {data_dir}; found: {releases or 'none'}")
        return release
    if len(releases) == 1:
        return releases[0]
    if not releases:
        raise LoaderError(f"no release folders in {data_dir}")
    raise LoaderError(f"{len(releases)} releases in {data_dir}; choose one with --release: {', '.join(releases)}")


def list_studies(data_dir: str | Path, release: str) -> list[str]:
    release_dir = Path(data_dir) / release
    return sorted(p.name for p in release_dir.iterdir() if p.is_dir())


def is_class_file(path: Path, class_name: str) -> bool:
    """True for <class>.json(l) or <prefix><sep><class>.json(l): "SYNTH-Observation" matches
    Observation, "SYNTH-MeasurementObservation" does not."""
    if path.suffix.lower() not in JSON_SUFFIXES or not path.is_file():
        return False
    stem = path.stem
    if stem == class_name:
        return True
    return stem.endswith(class_name) and not stem[-len(class_name) - 1].isalnum()


def find_class_files(data_dir: str | Path, release: str, class_name: str) -> list[SourceFile]:
    """The class's files in every study of the release, by study name, then file name."""
    files = []
    for study in list_studies(data_dir, release):
        harmonized = Path(data_dir) / release / study / HARMONIZED_DIR
        if not harmonized.is_dir():
            log.warning("study %s/%s has no %s folder; skipped", release, study, HARMONIZED_DIR)
            continue
        matches = sorted(p for p in harmonized.iterdir() if is_class_file(p, class_name))
        if not matches:
            log.warning("study %s/%s has no %s file; skipped", release, study, class_name)
        files.extend(SourceFile(release, study, class_name, p) for p in matches)
    return files


def read_lines(path: Path) -> Iterator[SourceLine]:
    """Stream the non-blank lines of a JSON Lines file, never holding the whole file. The
    lines are not parsed here: the SQL casts them to jsonb, and a line that isn't JSON is
    rejected (and logged) like any other bad record. A .json file is read the same way."""
    with path.open(encoding="utf-8") as f:
        for number, line in enumerate(f, start=1):
            text = line.strip()
            if text:
                yield SourceLine(number, text)
