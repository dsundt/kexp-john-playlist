"""MusicBrainz assist for matching: ISRCs and artist-name aliases for one play.

Fallback only. Given a KEXP play it resolves the MusicBrainz recording (by the
KEXP recording id, else by an artist+title search) and returns the recording's
ISRCs plus alternative spellings of the primary artist, its length and first
release date, so the matcher can retry Spotify with `isrc:<code>` and with the
alias spellings, and sanity-check duration / release year.

It never raises and never blocks: any failure returns None, and after
`max_failures` consecutive failures the assist disables itself for the rest of
the run. Definitive answers (including "nothing found") are cached; failures are
not. `mb` is a `kexp.release_dates.MusicBrainz` (throttled, never raises) or a
zero-arg callable returning one, resolved on the first real MB call.

lookup() returns a fresh dict:
    {"isrcs": [...], "aliases": [...], "length_ms": int|None,
     "first_release_date": str|None, "recording_id": str|None,
     "requests": int}   # MB calls this lookup made (0 on cache hit, max 2); not cached
"""
import re
import unicodedata

from kexp import matching
from kexp.fileutil import atomic_write_json, load_json
from kexp.matching import fold

MB_MATCH_CACHE_PATH = "data/mb_match_cache.json"
MAX_ALIASES = 3
SEARCH_LIMIT = 5

_ASIDE_RE = re.compile(r"\([^)]*\)|\[[^\]]*\]|[\"“”„][^\"“”„]*[\"“”„]")
_SEP_RE = re.compile(
    r"\s+(?:feat\.?|ft\.?|featuring|with|w/|&|and|x|vs\.?|v\.)\s+|\s*[,;/]\s*|\s+/\s+",
    re.I)


def _empty():
    return {"isrcs": [], "aliases": [], "length_ms": None,
            "first_release_date": None, "recording_id": None}


def _norm(entry):
    """A cache entry as a fresh dict with every current key (old entries get None)."""
    out = _empty()
    for k in out:
        if k in entry:
            out[k] = entry[k]
    out["isrcs"] = list(out["isrcs"] or [])
    out["aliases"] = list(out["aliases"] or [])
    return out


def _primary(artist):
    """First credited name of a KEXP artist string (asides removed)."""
    s = _ASIDE_RE.sub(" ", artist or "")
    s = re.sub(r"\s+", " ", s).strip()
    first = _SEP_RE.split(s, maxsplit=1)[0].strip()
    return first or s


def _song_core(song):
    fn = getattr(matching, "title_core", None)
    return fold(fn(song)) if callable(fn) else fold(song)


def _akey(name):
    """Artist compare key: fold minus a leading "the " (same as matching)."""
    f = fold(name or "")
    return f[4:] if f.startswith("the ") else f


def _reverse_sort_name(sort_name):
    if not isinstance(sort_name, str) or "," not in sort_name:
        return None
    last, _, first = sort_name.partition(",")
    full = f"{first.strip()} {last.strip()}".strip()
    return full or None


def _is_latin(text):
    letters = [c for c in text if c.isalpha()]
    return bool(letters) and all("LATIN" in unicodedata.name(c, "") for c in letters)


def _credit_names(credit):
    """All names one artist-credit entry is known by (credit name first)."""
    if not isinstance(credit, dict):
        return []
    art = credit.get("artist") if isinstance(credit.get("artist"), dict) else {}
    names = [credit.get("name"), art.get("name"), _reverse_sort_name(art.get("sort-name"))]
    for al in art.get("aliases") or []:
        if isinstance(al, dict):
            names.append(al.get("name"))
    return [n for n in names if isinstance(n, str) and n.strip()]


def _credits(body):
    ac = body.get("artist-credit") if isinstance(body, dict) else None
    return [c for c in ac or [] if isinstance(c, dict)]


class MatchAssist:
    def __init__(self, mb, *, cache_path=MB_MATCH_CACHE_PATH, persist=True, max_failures=2):
        self._mb_src = mb
        self._mb_obj = None
        self._n = 0  # MB calls made by the lookup in progress
        self.cache_path = cache_path
        self.persist = persist
        self.max_failures = max_failures
        self.failures = 0  # consecutive
        self.disabled = False
        self._cache = None

    # ------------------------------------------------------------- cache
    def _load(self):
        if self._cache is None:
            data = load_json(self.cache_path, {})
            self._cache = data if isinstance(data, dict) else {}
        return self._cache

    def _store(self, key, value):
        cache = self._load()
        cache[key] = value
        if self.persist:
            try:
                atomic_write_json(self.cache_path, cache, indent=1)
            except OSError:
                pass  # an unwritable cache must never break matching

    # ---------------------------------------------------------------- MB
    @property
    def mb(self):
        """The MusicBrainz client; a factory is resolved on first use only."""
        if self._mb_obj is None:
            src = self._mb_src
            if callable(src) and not hasattr(src, "_get"):
                src = src()
            self._mb_obj = src
        return self._mb_obj

    def _call(self, path, params):
        """(body, failed). `failed` = exception, or None with mb.errored set."""
        try:
            mb = self.mb
        except Exception:  # noqa: BLE001 - a broken factory is just a failure
            mb = None
        self._n += 1
        if mb is None:
            return None, True
        prev = bool(getattr(mb, "errored", False))
        try:
            mb.errored = False
        except Exception:  # noqa: BLE001
            pass
        try:
            body = mb._get(path, params)
            failed = body is None and bool(getattr(mb, "errored", False))
        except Exception:  # noqa: BLE001 - never propagate
            body, failed = None, True
        finally:
            try:
                mb.errored = prev or bool(getattr(mb, "errored", False))
            except Exception:  # noqa: BLE001
                pass
        return body, failed

    def _record_failure(self):
        self.failures += 1
        if self.failures >= self.max_failures:
            self.disabled = True

    # ------------------------------------------------------------ public
    def lookup(self, artist, song, recording_id=None):
        """Result dict (a fresh copy, with a non-cached "requests"), or None on failure."""
        if self.disabled:
            return None
        self._n = 0
        result = self._lookup(artist, song, recording_id)
        if result is None:
            return None
        out = _norm(result)
        out["requests"] = self._n
        return out

    def _lookup(self, artist, song, recording_id):
        primary = _primary(artist)
        if recording_id:
            return self._by_id(recording_id, primary)
        key = f"q:{fold(artist)}|{fold(song)}"
        cache = self._load()
        if isinstance(cache.get(key), dict):
            return cache[key]
        body, failed = self._call(
            "/recording",
            {"query": f'recording:"{song}" AND artist:"{primary}"', "limit": SEARCH_LIMIT})
        if failed:
            self._record_failure()
            return None
        self.failures = 0
        mbid = self._accept(body, primary, song)
        if mbid is None:
            result = _empty()
        else:
            result = self._by_id(mbid, primary)
            if result is None:
                return None
        result = _norm(result)
        self._store(key, result)
        return result

    def _accept(self, body, primary, song):
        want = _song_core(song)
        for rec in (body or {}).get("recordings") or []:
            if not isinstance(rec, dict) or not rec.get("id"):
                continue
            if _song_core(rec.get("title") or "") != want:
                continue
            for credit in _credits(rec):
                if any(_akey(n) == _akey(primary) for n in _credit_names(credit)):
                    return rec["id"]
        return None

    def _by_id(self, mbid, primary):
        key = f"rec:{mbid}"
        cache = self._load()
        if isinstance(cache.get(key), dict):
            return cache[key]
        if self.disabled:
            return None
        body, failed = self._call(f"/recording/{mbid}",
                                  {"inc": "isrcs+artist-credits+aliases"})
        if failed:
            self._record_failure()
            return None
        self.failures = 0
        result = self._extract(body, primary, mbid) if isinstance(body, dict) else _empty()
        self._store(key, result)
        return result

    def _extract(self, body, primary, mbid=None):
        isrcs = []
        for code in body.get("isrcs") or []:
            if isinstance(code, str) and code and code not in isrcs:
                isrcs.append(code)
        credits = _credits(body)
        # the primary credited artist: the one matching the play, else the first
        chosen = next((c for c in credits
                       if any(_akey(n) == _akey(primary) for n in _credit_names(c))),
                      credits[0] if credits else None)
        own = _akey(primary)
        seen, names = {own}, []
        for n in _credit_names(chosen):
            k = _akey(n)
            if k and k not in seen:
                seen.add(k)
                names.append(n.strip())
        names = ([n for n in names if _is_latin(n)] + [n for n in names if not _is_latin(n)])
        length = body.get("length")
        first = body.get("first-release-date")
        rid = body.get("id")
        return {
            "isrcs": isrcs,
            "aliases": names[:MAX_ALIASES],
            "length_ms": (length if isinstance(length, int) and not isinstance(length, bool)
                          and length > 0 else None),
            "first_release_date": first if isinstance(first, str) and first.strip() else None,
            "recording_id": rid if isinstance(rid, str) and rid else mbid,
        }
