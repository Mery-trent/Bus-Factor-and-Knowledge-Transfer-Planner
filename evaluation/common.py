"""File and replay helpers shared across evaluation studies."""

from collections import Counter
from contextlib import contextmanager
import csv
import hashlib
from pathlib import Path

from evaluation.reference_sources import read

REFERENCE_WEIGHT_KEYS = (
    "commit_weight", "pr_weight_open", "pr_weight_close",
    "review_weight", "comment_weight", "issue_weight",
)
REFERENCE_WEIGHT_CONFIGURATIONS = {
    "default": (5, 4, 4, 3, 2, 1),
    "commit-emphasis": (10, 4, 4, 3, 2, 1),
    "commit-only": (1, 0, 0, 0, 0, 0),
    "sample-017": (3, 0, 5, 6, 4, 1),
}


def checksum(path):
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def tree_hashes(directory):
    directory = Path(directory)
    return {
        str(path.relative_to(directory)): checksum(path)
        for path in sorted(directory.rglob("*"))
        if path.is_file()
    }


@contextmanager
def bindings(*changes):
    """Temporarily bind frozen study modules to the replay inputs and outputs."""
    originals = [
        (module, name, getattr(module, name))
        for module, values in changes
        for name in values
    ]
    try:
        for module, values in changes:
            for name, value in values.items():
                setattr(module, name, value)
        yield
    finally:
        for module, name, value in reversed(originals):
            setattr(module, name, value)


def compare_exports(saved, generated, names):
    for name in names:
        original, replayed = saved / name, generated / name
        if original.suffix == ".json":
            matches = read(original) == read(replayed)
        else:
            matches = checksum(original) == checksum(replayed)
        if not matches:
            raise ValueError(f"Regenerated export differs from the saved result: {name}")


def compare_csv_projection(saved, generated):
    """Check publication tables whose display columns or row order were edited."""
    with saved.open(newline="") as original, generated.open(newline="") as replayed:
        original_rows, replayed_rows = csv.DictReader(original), csv.DictReader(replayed)
        fields = original_rows.fieldnames
        if not fields or not set(fields) <= set(replayed_rows.fieldnames or []):
            raise ValueError(f"Missing published columns in {generated.name}")
        expected = Counter(tuple(row[field] for field in fields) for row in original_rows)
        actual = Counter(tuple(row[field] for field in fields) for row in replayed_rows)
        if actual != expected:
            raise ValueError(f"Regenerated rows differ from the saved result: {generated.name}")
