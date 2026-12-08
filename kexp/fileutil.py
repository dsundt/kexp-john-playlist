"""Small file helpers: atomic writes and tolerant JSON loading (stdlib only)."""
import copy
import json
import os
import sys


def atomic_write_text(path, text) -> None:
    """Write `text` to `path` via a same-directory temp file + os.replace.

    A crash mid-write leaves the previous file intact (never a truncated one).
    """
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def atomic_write_json(path, obj, *, indent=2) -> None:
    atomic_write_text(path, json.dumps(obj, ensure_ascii=False, indent=indent))


def load_json(path, default):
    """Return the parsed JSON at `path`, or a fresh copy of `default`.

    Missing file -> default silently; unreadable/unparseable file -> default
    plus a warning on stderr.
    """
    if not os.path.exists(path):
        return copy.deepcopy(default)
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:  # noqa: BLE001 - self-heal on any corruption
        print(f"[fileutil] could not parse {path}: {e}; using default", file=sys.stderr)
        return copy.deepcopy(default)
