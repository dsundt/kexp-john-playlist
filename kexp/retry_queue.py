"""Standing retry queue + owner overrides (storage and policy only, no network).

Every play the matcher could not (confidently) place is kept in
data/retry_queue.json and retried on a backoff schedule. An entry is NEVER
dropped; the only way out is resolve() (confirmed insert, already in the
playlist, or an owner reject).
"""
import csv
import os
import re
import sys
from datetime import datetime, timedelta

from kexp.fileutil import atomic_write_json, load_json
from kexp.plays import PT

RETRY_QUEUE_PATH = "data/retry_queue.json"
MATCH_OVERRIDES_PATH = "data/match_overrides.json"
NOT_FOUND_PATH = "data/not_found.csv"

BACKOFF_DAYS = (1, 3, 7, 14, 30)
MONTHLY_DAYS = 30
MONTHLY_PHASE_DAYS = 365
YEARLY_DAYS = 365
DEFAULT_RETRY_MAX = 40

_SPOTIFY_ID_RE = re.compile(r"^[A-Za-z0-9]{10,32}$")
_SPOTIFY_URI_RE = re.compile(r"^spotify:track:([A-Za-z0-9]+)$")
_SPOTIFY_URL_RE = re.compile(r"open\.spotify\.com/(?:intl-[a-z]+/)?track/([A-Za-z0-9]+)")


def _fold_key(artist, song):
    from kexp.matching import fold_key  # lazy: matching may be built separately
    return fold_key(artist, song)


# --------------------------------------------------------------- not_found.csv

def read_not_found_rows(path=None):
    """Tolerant reader of data/not_found.csv -> [{timestamp, artist, song, reason}].

    Rows with exactly 4 fields are taken as-is. Legacy rows were written without
    quoting, so a song containing commas yields > 4 fields: timestamp is the first,
    artist the second, reason the last and the song the middle fields re-joined
    with ",". Header, blank and malformed (< 4 fields / empty artist or song)
    rows are skipped.
    """
    path = path or NOT_FOUND_PATH
    if not os.path.exists(path):
        return []
    out = []
    with open(path, "r", encoding="utf-8", newline="") as f:
        for row in csv.reader(f):
            if len(row) < 4:
                continue
            if len(row) == 4:
                ts, artist, song, reason = row
            else:
                ts, artist, reason = row[0], row[1], row[-1]
                song = ",".join(row[2:-1])
            if ts.strip() == "timestamp_pt":
                continue
            artist, song = artist.strip(), song.strip()
            if not artist or not song:
                continue
            out.append({"timestamp": ts.strip(), "artist": artist, "song": song,
                        "reason": reason.strip()})
    return out


# ------------------------------------------------------------------- helpers

def _parse_dt(value):
    """ISO string / datetime -> tz-aware datetime (naive = Pacific); None if unparseable."""
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, str) and value.strip():
        try:
            dt = datetime.fromisoformat(value.strip())
        except ValueError:
            return None
    else:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=PT)
    return dt


def _iso(dt):
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=PT)
    return dt.isoformat()


def next_retry_at(first_seen, attempts, now):
    """When to try again. attempts = completed unsuccessful tries. Never None."""
    if first_seen.tzinfo is None:
        first_seen = first_seen.replace(tzinfo=PT)
    if now.tzinfo is None:
        now = now.replace(tzinfo=PT)
    n = max(int(attempts), 1)
    if n <= len(BACKOFF_DAYS):
        return now + timedelta(days=BACKOFF_DAYS[n - 1])
    if now < first_seen + timedelta(days=MONTHLY_PHASE_DAYS):
        return now + timedelta(days=MONTHLY_DAYS)
    return now + timedelta(days=YEARLY_DAYS)


def _new_entry(key, artist, song, *, now, first_seen, airdate, recording_id,
               status, best_candidate, source, next_at):
    return {
        "key": key,
        "artist": artist,
        "song": song,
        "first_seen": _iso(first_seen),
        "last_tried": None,
        "attempts": 0,
        "last_layer_reached": None,
        "status": status,
        "best_candidate": best_candidate,
        "next_retry_at": _iso(next_at),
        "airdate": _iso(airdate) if isinstance(airdate, datetime) else airdate,
        "recording_id": recording_id,
        "source": source,
    }


def _valid_shape(data):
    if not isinstance(data, dict) or not isinstance(data.get("entries"), dict):
        return False
    meta = data.get("meta", {})
    if not isinstance(meta, dict):
        return False
    for k, e in data["entries"].items():
        if not isinstance(e, dict):
            return False
        if not isinstance(e.get("artist"), str) or not isinstance(e.get("song"), str):
            return False
    return True


class RetryQueue:
    def __init__(self, entries=None, meta=None):
        self.entries = entries if entries is not None else {}
        self.meta = {"version": 1, "seeded": False, "historic_released": False}
        if meta:
            self.meta.update(meta)
        self.healed = False
        self.seeded_now = False

    # ---------------------------------------------------------------- load
    @classmethod
    def load(cls, path=RETRY_QUEUE_PATH, *, not_found_path=NOT_FOUND_PATH, now):
        existed = os.path.exists(path)
        data = None
        if existed:
            data = load_json(path, None)  # warns on unparseable
        if existed and _valid_shape(data):
            entries = {}
            for k, e in data["entries"].items():
                e = dict(e)
                e.setdefault("key", k)
                e.setdefault("attempts", 0)
                e.setdefault("status", "pending")
                e.setdefault("last_tried", None)
                e.setdefault("last_layer_reached", None)
                e.setdefault("best_candidate", None)
                e.setdefault("airdate", None)
                e.setdefault("recording_id", None)
                e.setdefault("source", "live")
                if not e.get("first_seen"):
                    e["first_seen"] = _iso(now)
                if not e.get("next_retry_at"):
                    e["next_retry_at"] = _iso(now)
                entries[k] = e
            return cls(entries, data.get("meta"))
        q = cls()
        if existed:
            print(f"[retry_queue] {path} is corrupt or has the wrong shape; "
                  f"rebuilding from {not_found_path}", file=sys.stderr)
            q.healed = True
        q.seed_from_not_found(read_not_found_rows(not_found_path), now=now)
        q.seeded_now = True
        return q

    # ---------------------------------------------------------------- seed
    def seed_from_not_found(self, rows, *, now):
        added = 0
        for row in rows:
            artist = (row.get("artist") or "").strip()
            song = (row.get("song") or "").strip()
            if not artist or not song:
                continue
            key = _fold_key(artist, song)
            ts = _parse_dt(row.get("timestamp"))
            if ts is None:
                ts = now
            existing = self.entries.get(key)
            if existing is None:
                self.entries[key] = _new_entry(
                    key, artist, song, now=now, first_seen=ts, airdate=ts,
                    recording_id=None, status="pending", best_candidate=None,
                    source="not_found_csv", next_at=now)
                added += 1
            elif existing.get("source") == "not_found_csv":
                cur = _parse_dt(existing.get("first_seen"))
                if cur is None or ts < cur:
                    existing["first_seen"] = _iso(ts)
                    existing["airdate"] = _iso(ts)
        self.meta["seeded"] = True
        return added

    # ------------------------------------------------------------- enqueue
    def enqueue(self, artist, song, *, now, airdate=None, recording_id=None,
                status="pending", best_candidate=None, source="live"):
        key = _fold_key(artist, song)
        e = self.entries.get(key)
        if e is None:
            self.entries[key] = _new_entry(
                key, artist, song, now=now, first_seen=now, airdate=airdate,
                recording_id=recording_id, status=status,
                best_candidate=best_candidate, source=source,
                next_at=now + timedelta(days=1))
            return True
        if recording_id and not e.get("recording_id"):
            e["recording_id"] = recording_id
        if airdate is not None and not e.get("airdate"):
            e["airdate"] = _iso(airdate) if isinstance(airdate, datetime) else airdate
        if status:
            e["status"] = status
        if best_candidate is not None:
            e["best_candidate"] = best_candidate
        return False

    # ----------------------------------------------------------------- due
    def _is_due(self, e, now):
        nxt = _parse_dt(e.get("next_retry_at"))
        return nxt is None or nxt <= now

    def due(self, now, *, limit, include_historic=True, force_keys=()):
        out, seen = [], set()
        for k in force_keys:
            e = self.entries.get(k)
            if e is not None and k not in seen:
                out.append(e)
                seen.add(k)
        rest = []
        for k, e in self.entries.items():
            if k in seen:
                continue
            if not include_historic and e.get("source") == "not_found_csv":
                continue
            if not self._is_due(e, now):
                continue
            rest.append(e)

        def sort_key(e):
            nxt = _parse_dt(e.get("next_retry_at")) or now
            fs = _parse_dt(e.get("first_seen")) or now
            return (nxt, fs, e.get("key", ""))

        rest.sort(key=sort_key)
        out.extend(rest)
        return out[:max(int(limit), 0)]

    # -------------------------------------------------------------- update
    def record_attempt(self, key, *, now, status, layer=None, best_candidate=None):
        e = self.entries.get(key)
        if e is None:
            return None
        e["attempts"] = int(e.get("attempts") or 0) + 1
        e["last_tried"] = _iso(now)
        e["last_layer_reached"] = layer
        e["status"] = status
        if best_candidate is not None:
            e["best_candidate"] = best_candidate
        first_seen = _parse_dt(e.get("first_seen")) or now
        e["next_retry_at"] = _iso(next_retry_at(first_seen, e["attempts"], now))
        return e

    def resolve(self, key):
        return self.entries.pop(key, None)

    def stats(self, now):
        total = len(self.entries)
        review = sum(1 for e in self.entries.values() if e.get("status") == "review")
        return {
            "total": total,
            "pending": total - review,
            "review": review,
            "due": sum(1 for e in self.entries.values() if self._is_due(e, now)),
            "historic": sum(1 for e in self.entries.values()
                            if e.get("source") == "not_found_csv"),
        }

    # ---------------------------------------------------------------- save
    def save(self, path=RETRY_QUEUE_PATH):
        data = {
            "meta": dict(self.meta),
            "entries": {k: self.entries[k] for k in sorted(self.entries)},
        }
        atomic_write_json(path, data, indent=1)


# ------------------------------------------------------------------ overrides

def _spotify_id(value):
    if not isinstance(value, str):
        return None
    v = value.strip()
    m = _SPOTIFY_URI_RE.match(v) or _SPOTIFY_URL_RE.search(v)
    if m:
        return m.group(1)
    if _SPOTIFY_ID_RE.match(v):
        return v
    return None


def load_overrides(path=MATCH_OVERRIDES_PATH):
    data = load_json(path, {})
    if not isinstance(data, dict):
        return {}
    out = {}
    for raw_key, val in data.items():
        if not isinstance(raw_key, str) or "|" not in raw_key or not isinstance(val, dict):
            continue
        artist, song = raw_key.split("|", 1)
        if not artist.strip() or not song.strip():
            continue
        key = _fold_key(artist, song)
        if "accept" in val:
            sid = _spotify_id(val["accept"])
            if sid:
                out[key] = {"accept": sid}
        elif val.get("reject") is True:
            out[key] = {"reject": True}
    return out
