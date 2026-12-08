"""Pending-output journal: local outputs owed for tracks whose Spotify insert
was attempted but whose feed/CSV/ledger/seen writes may not have completed.

Entries are written BEFORE the POST and removed after the local outputs are
committed; whatever is left over is reconciled on the next run against the
live playlist (see pipeline.reconcile_pending).
"""
from kexp.fileutil import atomic_write_json
import json
import os

PENDING_PATH = "data/pending_outputs.json"


class PendingJournalError(RuntimeError):
    """The pending-output journal exists but cannot be trusted. It is never
    overwritten: treating it as empty would permanently lose owed outputs."""


def load(path=PENDING_PATH) -> list:
    """Return the journal entries; [] only if the file does not exist."""
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return []
    except (OSError, ValueError) as e:  # ValueError covers JSONDecodeError/UnicodeDecodeError
        raise PendingJournalError(
            f"pending-output journal {path} is unreadable or corrupt ({e}); "
            "refusing to continue so owed outputs are not lost. "
            "Repair or restore the file manually.") from e
    if not isinstance(data, list):
        raise PendingJournalError(
            f"pending-output journal {path} is malformed: top level is "
            f"{type(data).__name__}, expected a list")
    for i, e in enumerate(data):
        uri = e.get("uri") if isinstance(e, dict) else None
        if not isinstance(uri, str) or not uri:
            raise PendingJournalError(
                f"pending-output journal {path} is malformed: entry {i} is not an "
                "object with a non-empty string 'uri'")
    return data


def save(path, entries) -> None:
    if not entries:
        if os.path.exists(path):
            os.remove(path)
        return
    atomic_write_json(path, entries)


def add(path, entries) -> None:
    save(path, load(path) + list(entries))


def remove_uris(path, uris) -> None:
    drop = set(uris)
    save(path, [e for e in load(path) if e.get("uri") not in drop])
