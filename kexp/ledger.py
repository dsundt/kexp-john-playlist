"""Append-only (atomically rewritten) JSONL ledger of every song we added.

Tolerant reader: blank / unparseable lines (e.g. a truncated final line from a
crashed write) are skipped with a warning, and entries are de-duplicated by
`spotify_id`, keeping the FIRST occurrence.
"""
import json
import sys

from kexp.fileutil import atomic_write_text

LEDGER_PATH = "data/ledger.jsonl"


def _valid_lines(path):
    """Return [(raw_json_text, entry_dict)] for valid lines, deduped by spotify_id."""
    try:
        with open(path, "r", encoding="utf-8") as f:
            lines = f.read().splitlines()
    except FileNotFoundError:
        return []
    out = []
    seen_ids = set()
    for n, line in enumerate(lines, 1):
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
            if not isinstance(obj, dict):
                raise ValueError("not an object")
        except Exception as e:  # noqa: BLE001
            print(f"[ledger] skipping unparseable line {n} of {path}: {e}", file=sys.stderr)
            continue
        sid = obj.get("spotify_id")
        if sid:
            if sid in seen_ids:
                continue
            seen_ids.add(sid)
        out.append((line, obj))
    return out


def read(path=LEDGER_PATH) -> list:
    return [obj for _raw, obj in _valid_lines(path)]


def append(path, entries) -> int:
    """Atomically add `entries` (skipping spotify_ids already present)."""
    existing = _valid_lines(path)
    present = {obj.get("spotify_id") for _raw, obj in existing if obj.get("spotify_id")}
    raws = [raw for raw, _obj in existing]
    added = 0
    for e in entries:
        sid = e.get("spotify_id")
        if sid and sid in present:
            continue
        if sid:
            present.add(sid)
        raws.append(json.dumps(e, ensure_ascii=False))
        added += 1
    if added == 0:
        return 0
    atomic_write_text(path, "\n".join(raws) + "\n")
    return added


def _precision(date_str):
    n = len(date_str or "")
    return {4: "year", 7: "month", 10: "day"}.get(n)


def entry_from_candidate(c, now_pt) -> dict:
    rel = c.get("release") or {}
    if rel.get("date"):
        rd, src, prec = rel["date"], rel.get("source"), rel.get("precision") or _precision(rel["date"])
    else:   # no resolution: fall back to the Spotify album date
        rd = c.get("album_release_date") or None
        prec = (c.get("album_release_date_precision") or _precision(rd)) if rd else None
        src = "spotify_album" if rd else None
    kexp = c.get("kexp") or {}
    return {
        "spotify_id": c.get("id"),
        "isrc": c.get("isrc"),
        "kexp_track_id": (c.get("kexp") or {}).get("track_id"),
        "artist": c.get("display_artist"),
        "song": c.get("display_song"),
        "first_aired_at": c.get("first_aired_at"),
        "added_via": c.get("added_via", "live"),
        "release_date": rd,
        "release_date_source": src,
        "release_date_precision": prec,
        "release_version": rel.get("version"),
        "kexp_recording_id": kexp.get("recording_id"),
        "kexp_release_group_id": kexp.get("release_group_id"),
        "kexp_artist_ids": kexp.get("artist_ids"),
        "ledger_at": now_pt.isoformat(),
    }
