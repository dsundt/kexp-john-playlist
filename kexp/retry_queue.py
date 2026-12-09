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
ERROR_COOLDOWN = timedelta(days=1)   # a Spotify error pauses an entry this long

_SPOTIFY_ID_RE = re.compile(r"^[A-Za-z0-9]{10,32}$")
_SPOTIFY_URI_RE = re.compile(r"^spotify:track:([A-Za-z0-9]+)$")
_SPOTIFY_URL_RE = re.compile(r"open\.spotify\.com/(?:intl-[a-z]+/)?track/([A-Za-z0-9]+)")


def _fold_key(artist, song):
    from kexp.matching import fold_key  # lazy: matching may be built separately
    return fold_key(artist, song)


# --------------------------------------------------------------- not_found.csv

def _legacy_artist_song(middle):
    """(artist, song) from the unquoted middle fields of a legacy row, or None.

    KEXP artist and song values are stripped, so a field that starts with
    whitespace can only be the continuation of a ", " inside the previous value
    ("Tyler, The Creator"). Merging those leaves exactly two values when the
    artist/title boundary is recoverable; anything else is ambiguous.
    """
    merged = []
    for f in middle:
        if merged and f[:1].isspace():
            merged[-1] += "," + f
        else:
            merged.append(f)
    return tuple(merged) if len(merged) == 2 else None


def read_not_found_rows(path=None, unparsed=None):
    """Tolerant reader of data/not_found.csv -> [{timestamp, artist, song, reason}].

    Rows with exactly 4 fields (including properly quoted ones) are taken as-is.
    Legacy rows were written without quoting, so a value containing commas
    yields > 4 fields: timestamp is the first, reason the last, and the middle
    fields are re-split at the one comma NOT followed by a space. When that
    boundary is not unique the row is never guessed at: it is skipped and, if
    `unparsed` (a list) is given, its raw text is appended there for the owner
    to correct. Header, blank and malformed (< 4 fields / empty artist or song)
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
                ts, reason = row[0], row[-1]
                pair = _legacy_artist_song(row[1:-1])
                if pair is None:
                    if unparsed is not None:
                        unparsed.append(",".join(row))
                    continue
                artist, song = pair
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


def _normalize_attempts(e, key):
    """Repair a non-integer / negative `attempts` counter in place (logged)."""
    raw = e.get("attempts")
    if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 0:
        return
    try:
        fixed = int(str(raw).strip())
    except (TypeError, ValueError):
        fixed = 0
    fixed = max(fixed, 0)
    print(f"[retry_queue] entry {key!r}: invalid attempts {raw!r}; repaired to {fixed}",
          file=sys.stderr)
    e["attempts"] = fixed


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
                _normalize_attempts(e, k)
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
        unparsed = []
        q.seed_from_not_found(read_not_found_rows(not_found_path, unparsed), now=now)
        if unparsed:
            # Never seeded under a guessed artist/title: kept for the owner to fix.
            q.meta["not_found_unparsed"] = unparsed
            print(f"[retry_queue] {len(unparsed)} legacy row(s) in {not_found_path} have "
                  f"an ambiguous artist/title boundary and were not queued; see "
                  f"meta.not_found_unparsed", file=sys.stderr)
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

    def _in_error_cooldown(self, e, now, override):
        """True while `e` is cooling down after an error with this same override."""
        if e.get("error_override") != override:
            return False      # a new or changed override is eligible immediately
        until = _parse_dt(e.get("error_until"))
        return until is not None and now < until

    def due(self, now, *, limit, include_historic=True, force_keys=()):
        """Due entries, forced ones first. `force_keys` is an iterable of keys or a
        {key: override} mapping; a forced entry whose last try with the SAME
        override failed waits out its error cooldown."""
        forced = force_keys if isinstance(force_keys, dict) else dict.fromkeys(force_keys)
        out, seen = [], set()
        for k, override in forced.items():
            e = self.entries.get(k)
            if e is None or k in seen or self._in_error_cooldown(e, now, override):
                continue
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
        _normalize_attempts(e, key)
        e["attempts"] += 1
        e["last_tried"] = _iso(now)
        e.pop("error_until", None)
        e.pop("error_override", None)
        e["last_layer_reached"] = layer
        e["status"] = status
        if best_candidate is not None:
            e["best_candidate"] = best_candidate
        first_seen = _parse_dt(e.get("first_seen")) or now
        e["next_retry_at"] = _iso(next_retry_at(first_seen, e["attempts"], now))
        return e

    def record_error(self, key, *, now, override=None):
        """A Spotify error on this entry: keep it (attempts unchanged) but pause it
        for ERROR_COOLDOWN so a persistent error cannot take a retry slot every
        pass. `override` is the accept id that was tried (None for matching)."""
        e = self.entries.get(key)
        if e is None:
            return None
        until = now + ERROR_COOLDOWN
        e["error_until"] = _iso(until)
        e["error_override"] = override
        nxt = _parse_dt(e.get("next_retry_at"))
        if nxt is None or nxt < until:
            e["next_retry_at"] = _iso(until)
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
