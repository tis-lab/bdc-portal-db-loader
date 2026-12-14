"""Finding and reading the release files.

A release is given as the path of its folder, absolute or relative to the current
directory; the folder's name (the path's last segment) is the release name:

    <release folder>/<study>/harmonized/<prefix><Class><suffix>.jsonl (or .json)

The prefix is optional and ends in a non-alphanumeric character, and the suffix is optional
and starts with "--". Both release formats so far match: "SYNTH-Participant.jsonl" (V2) and
"SYNTH1-Participant--data.jsonl" (V1). Other files, such as the .tsv copies, are ignored.
Files are JSON Lines and are streamed: memory use does not grow with file size.

All of this module is Python logic (there is no SQL here): the release name, which files
belong to a class, the order studies and files are read in (by name), and splitting files
into lines.
"""

from __future__ import annotations

import logging
import os
import re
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


# hm.release_suffix's rule for release names (hm_index.sql): partitions are named after them.
RELEASE_NAME = re.compile(r"[0-9A-Za-z][0-9A-Za-z._-]{0,30}")


@dataclass(frozen=True)
class Release:
    name: str     # the folder's name: the release in the database
    path: Path    # the folder, absolute


def resolve_release(release_dir: str | Path) -> Release:
    """The release in a folder: an absolute or relative path (relative to the current
    directory; "~" is expanded). The name is the path's last segment as given: a symbolic
    link is not followed, so a link named after the release works."""
    given = str(release_dir).strip()
    if not given:
        raise LoaderError("no release folder given (set --release or BDC_RELEASE)")
    path = Path(os.path.abspath(Path(given).expanduser()))
    if not path.is_dir():
        raise LoaderError(f"release folder not found: {path} (from {given!r})")
    name = path.name
    if not RELEASE_NAME.fullmatch(name):
        raise LoaderError(
            f"release folder name {name!r} (from {path}) can't be a release name: it must be 1-31 letters, "
            "digits, '.', '_' or '-', starting with a letter or digit"
        )
    return Release(name, path)


def list_studies(release: Release) -> list[str]:
    return sorted(p.name for p in release.path.iterdir() if p.is_dir())


def is_class_file(path: Path, class_name: str) -> bool:
    """True for [<prefix><sep>]<class>[--<tag>].json(l): "SYNTH-Observation" and
    "SYNTH1-Observation--data" match Observation, "SYNTH-MeasurementObservation" does not."""
    if path.suffix.lower() not in JSON_SUFFIXES or not path.is_file():
        return False
    pattern = rf"(?:.*[^A-Za-z0-9])?{re.escape(class_name)}(?:--.*)?"
    return re.fullmatch(pattern, path.stem) is not None


def find_class_files(release: Release, class_name: str, *, warn_missing: bool = True) -> list[SourceFile]:
    """The class's files in every study of the release, by study name, then file name.
    warn_missing=False is for optional classes: a study without a file isn't worth a warning."""
    files = []
    for study in list_studies(release):
        harmonized = release.path / study / HARMONIZED_DIR
        if not harmonized.is_dir():
            if warn_missing:
                log.warning("study %s/%s has no %s folder; skipped", release.name, study, HARMONIZED_DIR)
            continue
        matches = sorted(p for p in harmonized.iterdir() if is_class_file(p, class_name))
        if not matches and warn_missing:
            log.warning("study %s/%s has no %s file; skipped", release.name, study, class_name)
        files.extend(SourceFile(release.name, study, class_name, p) for p in matches)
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
