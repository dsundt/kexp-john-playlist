"""Pending-output journal: local outputs owed for tracks whose Spotify insert
was attempted but whose feed/CSV/ledger/seen writes may not have completed.

Entries are written BEFORE the POST and removed after the local outputs are
committed; whatever is left over is reconciled on the next run against the
live playlist (see pipeline.reconcile_pending).
"""
from kexp.fileutil import atomic_write_json, load_json
import os

PENDING_PATH = "data/pending_outputs.json"


def load(path=PENDING_PATH) -> list:
    data = load_json(path, [])
    return data if isinstance(data, list) else []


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
