"""Release-date resolution: the ORIGINAL date of a song, with provenance.

A track is dated by the earliest credible date of the song (never a remaster,
reissue or compilation date). The exception is a KEXP play that is a distinct
version (live, session, acoustic, demo, cover, remix, re-recording): that play
is dated by its own version's first release. Every candidate is stored with its
source, cross-checked, and oddities are surfaced as anomalies. Nothing here
ever raises or blocks an add: failures fall through to the next-best date.
"""
import json
import re
import sys
import time
from datetime import datetime, timezone

import requests

from kexp import ledger, ordering
from kexp.fileutil import atomic_write_text

MB_USER_AGENT = "kexp-john-playlist/2.0 (+https://github.com/dsundt/kexp-john-playlist)"
MB_BASE = "https://musicbrainz.org/ws/2"
CACHE_PATH = "data/release_dates.json"
OVERRIDES_PATH = "data/release_overrides.json"
ANOMALIES_PATH = "data/release_anomalies.jsonl"
CACHE_VERSION = 2

RELEASE_DATE_MODES = {"original", "spotify_album"}
MODES = RELEASE_DATE_MODES | {"best"}  # "best" is an alias for "original"
DEFAULT_MODE = "original"


def normalize_mode(mode):
    if isinstance(mode, str):
        mode = mode.strip().lower()
    if mode == "best":
        return "original"
    if mode not in RELEASE_DATE_MODES:
        raise ValueError(f"unknown release date mode: {mode!r}")
    return mode


def mode_from_env(env):
    raw = (env.get("RELEASE_DATE_SOURCE") or "").strip()
    return normalize_mode(raw or DEFAULT_MODE)


# ---------------------------------------------------------------- MusicBrainz

class MusicBrainz:
    """Tiny throttled MusicBrainz client. Never raises; failures give None."""

    def __init__(self, session, *, sleep=time.sleep, clock=time.monotonic,
                 min_interval=1.0, retries=3):
        self.session = session
        self.sleep = sleep
        self.clock = clock
        self.min_interval = min_interval
        self.retries = retries
        self.errored = False
        self._last_start = None

    def _throttle(self):
        if self._last_start is not None:
            wait = self.min_interval - (self.clock() - self._last_start)
            if wait > 0:
                self.sleep(wait)
        self._last_start = self.clock()

    @staticmethod
    def _retry_delay(r, attempt):
        raw = (r.headers or {}).get("Retry-After")
        try:
            secs = float(raw)
            if secs == secs and secs not in (float("inf"), float("-inf")):
                return min(max(secs, 1.0), 30.0)
        except (TypeError, ValueError):
            pass
        return 2 * attempt

    def _get(self, path, params=None):
        p = dict(params or {})
        p["fmt"] = "json"
        headers = {"User-Agent": MB_USER_AGENT, "Accept": "application/json"}
        gave_up = False
        for attempt in range(1, self.retries + 1):
            self._throttle()
            try:
                r = self.session.get(MB_BASE + path, params=p, headers=headers, timeout=20)
            except requests.RequestException:
                gave_up = True
                if attempt < self.retries:
                    self.sleep(2 * attempt)
                    continue
                break
            code = r.status_code
            if code == 200:
                # A 200 whose body is not a JSON object is a protocol failure,
                # not a definitive "nothing found": flag it so nobody caches it.
                try:
                    body = r.json()
                except ValueError:
                    return self._finish(None, True)
                return body if isinstance(body, dict) else self._finish(None, True)
            if code == 404:
                return None
            if code in (503, 429):
                gave_up = True
                if attempt < self.retries:
                    self.sleep(self._retry_delay(r, attempt))
                    continue
                break
            if code >= 500:
                gave_up = True
            return self._finish(None, gave_up)
        return self._finish(None, gave_up)

    def _finish(self, value, gave_up):
        if gave_up:
            self.errored = True
        return value

    # -- raw bodies
    def recording(self, mbid):
        if not mbid:
            return None
        return self._get(f"/recording/{mbid}", {"inc": "work-rels"})

    def release_group(self, mbid):
        if not mbid:
            return None
        return self._get(f"/release-group/{mbid}")

    def isrc_recordings(self, isrc):
        if not isrc:
            return []
        body = self._get(f"/isrc/{isrc}", {"inc": "releases"})
        recs = (body or {}).get("recordings")
        return [r for r in recs if isinstance(r, dict)] if isinstance(recs, list) else []

    def artist_earliest(self, mbid):
        """Earliest first-release-date over the artist's release groups (or None)."""
        if not mbid:
            return None
        body = self._get("/release-group", {"artist": mbid, "limit": 100})
        best, best_key = None, None
        for rg in (body or {}).get("release-groups") or []:
            if not isinstance(rg, dict):
                continue
            k = _date_key(rg.get("first-release-date"))
            if k is not None and (best_key is None or k < best_key):
                best_key, best = k, ordering.date_info(rg.get("first-release-date"),
                                                       source="mb")["date"]
        return best

    # -- date conveniences
    def recording_date(self, mbid):
        return ((self.recording(mbid) or {}).get("first-release-date")) or None

    def release_group_date(self, mbid):
        return ((self.release_group(mbid) or {}).get("first-release-date")) or None

    def isrc_date(self, isrc):
        """Earliest valid date across the ISRC's recordings and releases."""
        dates = []
        for rec in self.isrc_recordings(isrc):
            dates.append(rec.get("first-release-date"))
            for rel in rec.get("releases") or []:
                if isinstance(rel, dict):
                    dates.append(rel.get("date"))
        return _earliest(dates)


def _date_key(s):
    """(year, 1 if year-only else 0, month, day) or None; smaller is earlier."""
    y, m, d, prec = ordering.parse_date(s)
    if y is None:
        return None
    return (y, 1 if prec == "year" else 0, m or 0, d or 0)


def _earliest(dates):
    best, best_key = None, None
    for c in dates:
        k = _date_key(c)
        if k is not None and (best_key is None or k < best_key):
            best_key, best = k, ordering.date_info(c, source="mb")["date"]
    return best


# ------------------------------------------------------------ classification

_KW = (r"live|acoustic|demos?|sessions?|remix(?:ed|es)?|rmx|rework(?:ed)?|cover|"
       r"unplugged|re-?recorded|re-?recording|taylor['’]s version|kexp")
_KW_RE = re.compile(r"\b(?:" + _KW + r")\b", re.I)
_BRACKET_RE = re.compile(r"\(([^)]*)\)|\[([^\]]*)\]")
_SUFFIX_RE = re.compile(r"\s[-–—]\s(.*)$")
_ALBUM_PATTERNS = [re.compile(p, re.I) for p in (
    r"\blive (?:at|on|from|in)\b(?:\s+\S+)?", r"^\s*live\s*$", r"\bkexp\b", r"\bunplugged\b",
    r"\b(?:peel|bbc|maida vale|tiny desk|daytrotter)\b.*\bsessions?\b",
    r"\bdemos?\b", r"\bacoustic\b", r"\bremix(?:es)?\b",
)]
_DISTINCT_REL_ATTRS = {"live", "cover"}


def _segments(text):
    segs = []
    for m in _BRACKET_RE.finditer(text):
        segs.append(m.group(1) if m.group(1) is not None else m.group(2))
    # the suffix is looked at after removing the bracketed parts' own " - "
    stripped = _BRACKET_RE.sub(" ", text)
    m = _SUFFIX_RE.search(stripped)
    if m:
        segs.append(m.group(1))
    return segs


def _text_hit(text, *, album=False):
    """Keyword matched inside brackets/suffix (or album-wide patterns), else None."""
    if not isinstance(text, str) or not text.strip():
        return None
    for seg in _segments(text):
        m = _KW_RE.search(seg)
        if m:
            return m.group(0).lower()
    if album:
        for pat in _ALBUM_PATTERNS:
            m = pat.search(text)
            if m:
                return m.group(0).strip().lower()
    return None


def _truthy_flag(v):
    if isinstance(v, str):
        return v.strip().lower() not in ("", "0", "false", "no", "none", "null")
    return bool(v)


def _mb_hit(rec):
    if not isinstance(rec, dict):
        return None
    disamb = rec.get("disambiguation")
    if isinstance(disamb, str):
        m = _KW_RE.search(disamb)
        if m:
            return f"mb:disambiguation:{m.group(0).lower()}"
    hit = _text_hit(rec.get("title"))
    if hit:
        return f"mb:title:{hit}"
    for rel in rec.get("relations") or []:
        if not isinstance(rel, dict) or rel.get("type") != "performance":
            continue
        attrs = {str(a).lower() for a in (rel.get("attributes") or [])}
        both = attrs & _DISTINCT_REL_ATTRS
        if both:
            return f"mb:rel:{sorted(both)[0]}"
    return None


def classify_version(*, kexp=None, spotify_name=None, spotify_album=None, mb_recording=None):
    """Return (kind, reason); kind is "original" or "distinct_version"."""
    kexp = kexp if isinstance(kexp, dict) else {}
    if _truthy_flag(kexp.get("is_live")):
        return "distinct_version", "kexp:is_live"
    hit = _text_hit(kexp.get("song"))
    if hit:
        return "distinct_version", f"title:{hit}"
    hit = _text_hit(kexp.get("album"), album=True)
    if hit:
        return "distinct_version", f"album:{hit}"
    hit = _mb_hit(mb_recording)
    if hit:
        return "distinct_version", hit
    hit = _text_hit(spotify_name)
    if hit:
        return "distinct_version", f"spotify:title:{hit}"
    hit = _text_hit(spotify_album, album=True)
    if hit:
        return "distinct_version", f"spotify:album:{hit}"
    return "original", ""


# ------------------------------------------------------------------- helpers

def _utcnow():
    return datetime.now(timezone.utc).isoformat()


def record_anomalies(path, entries):
    """Append anomaly entries (one per spotify_id) atomically; returns count added."""
    entries = list(entries or [])
    if not entries:
        return 0
    return ledger.append(path, entries)


_SOURCE_ORDER = ("mb_recording", "mb_release_group", "mb_isrc", "kexp", "spotify_album")


def _cand(info, source, credible=True, why=None, **extra):
    c = {"date": info["date"], "precision": info["precision"], "source": source,
         "credible": credible, "why": why}
    c.update(extra)
    return c


def _year(c):
    return ordering.parse_date(c.get("date"))[0]


def _is_mb(source):
    return isinstance(source, str) and source.startswith("mb_")


def _trunc(parsed, precision):
    y, m, d, _ = parsed
    n = {"year": 1, "month": 2, "day": 3}.get(precision, 1)
    return (y, m or 0, d or 0)[:n]


class ReleaseDateResolver:
    def __init__(self, mode=DEFAULT_MODE, mb=None, cache_path=CACHE_PATH,
                 overrides_path=OVERRIDES_PATH, max_lookups=None):
        self.mode = normalize_mode(mode)
        self.mb = mb
        self.cache_path = cache_path
        self.overrides_path = overrides_path
        self.max_lookups = max_lookups
        self.lookups = 0
        self.new_anomalies = []
        self._dirty = False
        self._seen_ids = set()  # ids resolved (or retried) in this lifetime
        self._err = False
        self.cache = self._load()
        self.overrides = self._load_overrides()

    # -- persistence
    def _load(self):
        empty = {"version": CACHE_VERSION, "tracks": {}, "artists": {}}
        try:
            with open(self.cache_path, encoding="utf-8") as f:
                data = json.load(f)
        except FileNotFoundError:
            return empty
        except (OSError, ValueError) as e:
            print(f"warning: unreadable release date cache {self.cache_path}: {e}",
                  file=sys.stderr)
            self._dirty = True
            return empty
        if (not isinstance(data, dict) or data.get("version") != CACHE_VERSION
                or not isinstance(data.get("tracks"), dict)
                or not isinstance(data.get("artists", {}), dict)):
            print(f"warning: release date cache {self.cache_path} has an unexpected "
                  "format; starting empty", file=sys.stderr)
            self._dirty = True
            return empty
        return {"version": CACHE_VERSION, "tracks": data["tracks"],
                "artists": data.get("artists") or {}}

    def _load_overrides(self):
        try:
            with open(self.overrides_path, encoding="utf-8") as f:
                data = json.load(f)
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as e:
            print(f"warning: unreadable release overrides {self.overrides_path}: {e}",
                  file=sys.stderr)
            return {}
        if not isinstance(data, dict):
            print(f"warning: release overrides {self.overrides_path} is not an object",
                  file=sys.stderr)
            return {}
        out = {}
        for sid, val in data.items():
            raw = val.get("date") if isinstance(val, dict) else val
            info = ordering.date_info(raw, source="override")
            if info["date"]:
                out[sid] = info
            else:
                print(f"warning: ignoring bad release override for {sid}: {val!r}",
                      file=sys.stderr)
        return out

    def save(self):
        if not self._dirty:
            return
        atomic_write_text(self.cache_path,
                          json.dumps(self.cache, sort_keys=True, separators=(",", ":")))
        self._dirty = False

    # -- MusicBrainz access (lazy client; tracks errors per resolve)
    def _mb(self):
        if self.mb is None:
            from kexp.http import make_session
            self.mb = MusicBrainz(make_session())
        return self.mb

    def _call(self, name, arg):
        mb = self._mb()
        prev = mb.errored
        mb.errored = False
        try:
            return getattr(mb, name)(arg)
        finally:
            if mb.errored:
                self._err = True
            mb.errored = prev or mb.errored

    # -- public shapes
    def spotify_info(self, item):
        return ordering.date_info(item.get("album_release_date"),
                                  precision=item.get("album_release_date_precision"),
                                  source="spotify_album")

    @staticmethod
    def _public(rec):
        return {
            "date": rec.get("date"), "precision": rec.get("precision"),
            "source": rec.get("source"), "version": rec.get("version"),
            "agreement": rec.get("agreement"), "reason": rec.get("reason"),
            "anomalies": list(rec.get("anomalies") or []),
        }

    @classmethod
    def _plain(cls, info, version=None):
        return cls._public(dict(info, version=version))

    def info_for(self, item):
        """date/precision/source without any network; for existing playlist items."""
        sid = item.get("id")
        if sid in self.overrides:
            return dict(self.overrides[sid])
        if self.mode == "original":
            rec = self.cache["tracks"].get(sid)
            if isinstance(rec, dict) and rec.get("date"):
                return {"date": rec.get("date"), "precision": rec.get("precision"),
                        "source": rec.get("source")}
        return self.spotify_info(item)

    # -- resolution
    def resolve(self, item, kexp=None, first_aired_at=None):
        sid = item.get("id")
        if sid in self.overrides:
            return self._plain(self.overrides[sid])
        if self.mode == "spotify_album":
            return self._plain(self.spotify_info(item))
        kexp = kexp if isinstance(kexp, dict) else {}
        over = self.max_lookups is not None and self.lookups >= self.max_lookups
        rec = self.cache["tracks"].get(sid) if sid else None
        if isinstance(rec, dict):
            if not (rec.get("retry") and sid not in self._seen_ids) or over:
                return self._public(rec)
        elif over:
            kind, _ = classify_version(kexp=kexp)
            return self._plain(self.spotify_info(item), kind)
        if sid:
            self._seen_ids.add(sid)
        self.lookups += 1

        first_aired_at = first_aired_at or kexp.get("first_aired_at")
        self._err = False
        rec = self._compute(item, kexp, first_aired_at)
        if self._err:
            rec["retry"] = True
        if sid:
            if self.cache["tracks"].get(sid) != rec:
                self.cache["tracks"][sid] = rec
                self._dirty = True
            if rec["anomalies"]:
                self.new_anomalies.append({
                    "spotify_id": sid,
                    "artist": item.get("artist"),
                    "song": kexp.get("song") or item.get("name"),
                    "first_aired_at": first_aired_at,
                    "anomalies": list(rec["anomalies"]),
                    "date": rec["date"], "source": rec["source"],
                    "candidates": rec["candidates"],
                    "logged_at": _utcnow(),
                })
        return self._public(rec)

    def _compute(self, item, kexp, first_aired_at):
        # 1. the played recording decides the play's kind together with KEXP text
        rec_body = self._call("recording", kexp.get("recording_id")) \
            if kexp.get("recording_id") else None
        kind, vreason = classify_version(kexp=kexp, mb_recording=rec_body)
        distinct = kind == "distinct_version"

        rg_body = self._call("release_group", kexp.get("release_group_id")) \
            if kexp.get("release_group_id") else None
        isrc_recs = self._call("isrc_recordings", item.get("isrc")) \
            if item.get("isrc") else []

        cands = []
        rg_distinct = False
        # identity can be checked only when the played recording is confirmed
        played_id = kexp.get("recording_id")
        confirmed = (distinct and bool(played_id) and isinstance(rec_body, dict)
                     and bool(ordering.date_info(rec_body.get("first-release-date"),
                                               source="mb_recording")["date"]))
        # mb_recording: it IS the played recording
        if isinstance(rec_body, dict):
            info = ordering.date_info(rec_body.get("first-release-date"), source="mb_recording")
            if info["date"]:
                cands.append(_cand(info, "mb_recording"))
        # mb_release_group
        if isinstance(rg_body, dict):
            info = ordering.date_info(rg_body.get("first-release-date"), source="mb_release_group")
            if info["date"]:
                sec = [str(t) for t in (rg_body.get("secondary-types") or [])]
                bad = {"live", "remix", "dj-mix", "demo"} & {t.lower() for t in sec}
                title_kind, _ = classify_version(kexp={"album": rg_body.get("title")})
                rg_distinct = bool(bad) or title_kind == "distinct_version"
                credible, why = True, None
                if distinct and not rg_distinct:
                    credible, why = False, "original_edition"
                elif not distinct and rg_distinct:
                    credible, why = False, "distinct_version"
                cands.append(_cand(info, "mb_release_group", credible, why,
                                   primary_type=rg_body.get("primary-type"),
                                   secondary_types=sec))
        # mb_isrc: one per recording
        for r in isrc_recs:
            dates = [r.get("first-release-date")] + [
                rel.get("date") for rel in (r.get("releases") or []) if isinstance(rel, dict)]
            d = (r.get("first-release-date") if _date_key(r.get("first-release-date"))
                 else _earliest(dates[1:]))
            info = ordering.date_info(d, source="mb_isrc")
            if not info["date"]:
                continue
            rkind, _ = classify_version(mb_recording=r)
            if confirmed:
                ok = r.get("id") == played_id
                why = None if ok else "different_recording"
            else:
                ok = rkind == kind
                why = None if ok else "distinct_version"
            cands.append(_cand(info, "mb_isrc", ok, why, mbid=r.get("id")))
        # kexp
        info = ordering.date_info(kexp.get("release_date"), source="kexp")
        if info["date"]:
            k_ok, k_why = True, None
            if distinct:
                album_kind, _ = classify_version(kexp={"album": kexp.get("album")})
                if album_kind != "distinct_version" and not rg_distinct:
                    k_ok, k_why = False, "original_edition"
            cands.append(_cand(info, "kexp", k_ok, k_why))
        # spotify
        sp_kind, _ = classify_version(spotify_name=item.get("name"),
                                      spotify_album=item.get("album_name"))
        sp = self.spotify_info(item)
        if sp["date"]:
            if confirmed:
                ok = any(isinstance(r, dict) and r.get("id") == played_id for r in isrc_recs)
                why = None if ok else "different_recording"
            else:
                ok = sp_kind == kind
                why = None if ok else "distinct_version"
            cands.append(_cand(sp, "spotify_album", ok, why))

        # artist-debut guard, only when credible candidates disagree by > 1 year
        def credible():
            return [c for c in cands if c["credible"]]

        def spread():
            ys = [_year(c) for c in credible()]
            return (max(ys) - min(ys)) if len(ys) >= 2 else 0

        def song_disagree():
            """Song-level span > 2y, or an edition > 2y earlier than the earliest song date."""
            song = [_year(c) for c in credible() if c["source"] in ("mb_recording", "mb_isrc")]
            if not song:
                return False
            if max(song) - min(song) > 2:
                return True
            return any(min(song) - _year(c) > 2 for c in credible()
                       if c["source"] not in ("mb_recording", "mb_isrc"))

        anomalies = []
        if song_disagree():
            debut = self._artist_debut(kexp.get("artist_ids"))
            if debut is not None:
                for c in credible():
                    if _year(c) < debut:
                        c["credible"], c["why"] = False, "before_artist_debut"
                        if "before_artist_debut" not in anomalies:
                            anomalies.append("before_artist_debut")

        # choose
        aired = ordering.parse_date(first_aired_at)
        aired_date = None
        if aired[0] is not None:
            aired_date = ordering.date_info(first_aired_at, source="kexp_first_air")
        cred = credible()
        chosen = None
        if cred:
            chosen = min(enumerate(cred), key=lambda t: (_date_key(t[1]["date"]),
                         _SOURCE_ORDER.index(t[1]["source"]) if t[1]["source"] in _SOURCE_ORDER else 9,
                         t[0]))[1]
            chosen = {"date": chosen["date"], "precision": chosen["precision"],
                      "source": chosen["source"]}
        else:
            anomalies.append("date_missing")
            noncred = [c for c in cands if c["date"]]
            fallback_nc = None
            if noncred:
                best = min(noncred, key=lambda c: _date_key(c["date"]))
                fallback_nc = {"date": best["date"], "precision": best["precision"],
                               "source": best["source"]}
            air = None
            if aired_date and aired_date["date"]:
                dpart = ordering.date_info(first_aired_at[:10], source="kexp_first_air")
                air = dpart if dpart["date"] else None
            order = (air, fallback_nc) if distinct else (fallback_nc, air)
            chosen = next((x for x in order if x), None) or \
                {"date": None, "precision": None, "source": "unknown"}

        # cross-verification
        n_cred = len(cred)
        if n_cred == 0:
            agreement = "none"
        elif n_cred == 1:
            agreement = "single_source"
        else:
            agreement = "agree" if spread() <= 1 else "disagree"
        if song_disagree():
            anomalies.append("sources_disagree")

        reason = None
        cy = ordering.parse_date(chosen["date"])[0]
        sy = ordering.parse_date(sp["date"])[0]
        if cy is not None and sy is not None and abs(cy - sy) > 1:
            comp = (item.get("album_type") == "compilation" or any(
                "compilation" in [t.lower() for t in c.get("secondary_types") or []]
                for c in cands))
            reason = "compilation" if comp else ("reissue" if cy < sy else "spotify_earlier")

        if cy is not None and aired[0] is not None and chosen["source"] != "kexp_first_air":
            if _trunc(ordering.parse_date(chosen["date"]), chosen["precision"]) > \
                    _trunc(aired, chosen["precision"]):
                anomalies.append("after_first_air")
        # KEXP date and the release group describe the same edition
        kc = [c for c in cred if c["source"] == "kexp"]
        rgc = [c for c in cred if c["source"] == "mb_release_group"]
        songc = [c for c in cred if c["source"] in ("mb_recording", "mb_isrc")]
        if kc and ((rgc and abs(_year(rgc[0]) - _year(kc[0])) > 1)
                   or (songc and min(_year(c) for c in songc) - _year(kc[0]) > 1)):
            anomalies.append("mb_kexp_conflict")
        if sp["date"] and sp_kind != kind:
            anomalies.append("version_mismatch")

        # stable, de-duplicated anomaly order
        seen, ordered = set(), []
        for a in anomalies:
            if a not in seen:
                seen.add(a)
                ordered.append(a)
        return {
            "date": chosen["date"], "precision": chosen["precision"],
            "source": chosen["source"], "version": kind, "version_reason": vreason,
            "agreement": agreement, "reason": reason, "anomalies": ordered,
            "candidates": cands,
        }

    def _artist_debut(self, artist_ids):
        """Earliest debut year over the play's artists (cached permanently), or None."""
        if isinstance(artist_ids, str):
            artist_ids = [artist_ids]
        years = []
        for mbid in artist_ids or []:
            if not isinstance(mbid, str) or not mbid:
                continue
            artists = self.cache["artists"]
            if mbid not in artists:
                before = self._err
                self._err = False
                earliest = self._call("artist_earliest", mbid)
                failed = self._err
                self._err = before or failed
                if failed:
                    continue  # do not cache an outage as "unknown"
                artists[mbid] = earliest
                self._dirty = True
            y = ordering.parse_date(artists[mbid])[0]
            if y is not None:
                years.append(y)
        return min(years) if years else None
