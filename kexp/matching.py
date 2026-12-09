"""Matching v2: record-linkage style KEXP play -> Spotify track matching.

Pure logic — no I/O and no network. `search_match` accepts an injected
`search_fn` (and an optional MusicBrainz `assist`) so it is fully unit
testable. Pipeline: parse the play (L0) -> gather candidates through layered
queries (L1 identity / L2 structured / L3 unstructured / L1b-L2b MB assist) ->
score every candidate ONCE on one scale -> three-way decision
(high = auto-add, review = needs a look, none).

`normalize_title`, `strip_version` and `is_version_variant` are used by
kexp.dedupe and must keep their exact behaviour.
"""
import difflib
import re
import unicodedata
from collections import Counter
from dataclasses import dataclass

# --------------------------------------------------------------------------
# The ONE constant block: thresholds, weights, vocabularies and budgets.
# --------------------------------------------------------------------------
HIGH = 0.90            # >= HIGH: auto-add
REVIEW = 0.70          # REVIEW <= s < HIGH: not added, "needs a look"
W_ARTIST = 0.5
W_TITLE = 0.5
ARTIST_TIER_SCORE = {"full": 1.0, "partial": 0.6, "secondary": 0.5, "token": 0.4}
TITLE_TIER_SCORE = {"exact": 1.0, "decoration": 0.95, "fuzzy": 0.9, "unclassified": 0.6}
DURATION_TOLERANCE_MS = 3000
DURATION_AGREE_BONUS = 0.05
DURATION_CONFLICT_MS = 15000
DURATION_CONFLICT_PENALTY = 0.15
TOKEN_JACCARD_MIN = 0.5
# Sanity floor for the "fuzzy" title tier. The real gate is "same word count and
# every differing word pair is a known spelling variant"; the contract's 0.97
# difflib ratio can never be met by short titles (colour/color = 0.91), so the
# floor is lower and only guards against absurd pairs.
FUZZY_MIN_RATIO = 0.80
MAX_SPOTIFY_REQUESTS = 6
MAX_MB_REQUESTS = 3
VARIANT_WORDS = ("remix", "mix", "rmx", "rework", "reedit", "edit", "extended", "dub", "live",
                 "session", "sessions", "acoustic", "unplugged", "demo", "instrumental",
                 "karaoke", "cover", "version", "reprise", "acapella", "cappella", "stripped",
                 "orchestral")
TRIBUTE_MARKERS = ("karaoke", "tribute", "in the style of", "made famous by",
                   "originally performed by", "as made famous")

_VARIANT_SET = frozenset(VARIANT_WORDS)

# --------------------------------------------------------------------------
# Legacy title helpers (kexp.dedupe depends on these, byte-for-byte).
# --------------------------------------------------------------------------
_PUNCT_RE = re.compile(r"[^\w\s]", re.UNICODE)
_WS_RE = re.compile(r"\s+")

_PAREN_RE = re.compile(r"\s*\([^)]*\)\s*$")
_BRACKET_RE = re.compile(r"\s*\[[^\]]*\]\s*$")
_FEAT_RE = re.compile(r"\s*(?:feat\.?|featuring|ft\.?)\s+.*$", re.I)
_VERSION_SUFFIX_RE = re.compile(
    r"\s*[-–—:]?\s*"
    r"(?:re-?master(?:ed)?(?:\s*\d{4})?"
    r"|live(?:\s+at\s+.*)?"
    r"|radio\s+edit"
    r"|single\s+version"
    r"|album\s+version"
    r"|edit"
    r"|mono"
    r"|stereo"
    r"|version"
    r"|remix)"
    r"\s*$",
    re.I,
)


def normalize_title(s):
    """Lowercase, strip case/punctuation ONLY — no version-keyword stripping."""
    if not s:
        return ""
    s = s.lower()
    s = _PUNCT_RE.sub(" ", s)
    s = _WS_RE.sub(" ", s).strip()
    return s


def strip_version(s):
    """normalize_title(s) plus removal of trailing remaster/live/edit/radio/
    mono/version/remix suffixes and trailing parenthetical/bracket/feat tags.
    """
    if not s:
        return ""
    cur = s
    prev = None
    while cur != prev:
        prev = cur
        cur = _PAREN_RE.sub("", cur)
        cur = _BRACKET_RE.sub("", cur)
        cur = _FEAT_RE.sub("", cur)
        cur = _VERSION_SUFFIX_RE.sub("", cur)
        cur = cur.strip()
    return normalize_title(cur)


def is_version_variant(a, b):
    """True when a and b differ only by punctuation/case beyond a version tag —
    i.e. not identical after normalize_title, but identical after strip_version.
    """
    return normalize_title(a) != normalize_title(b) and strip_version(a) == strip_version(b)


# --------------------------------------------------------------------------
# Folding
# --------------------------------------------------------------------------
_FOLD_TRANS = str.maketrans({
    **{c: "'" for c in "‘’‚‛′ʼ`"},
    **{c: '"' for c in "“”„″"},
    **{chr(c): "-" for c in range(0x2010, 0x2016)},
    "−": "-",
})


def _drop_cf(s):
    return "".join(ch for ch in s if unicodedata.category(ch) != "Cf")


def fold(s):
    """Accent/quote/case/punctuation-insensitive form: '&' and '+' become 'and',
    apostrophes vanish (can't -> cant), everything else non-alphanumeric is a
    single space."""
    if not s:
        return ""
    s = str(s).translate(_FOLD_TRANS)
    s = _drop_cf(s)
    s = unicodedata.normalize("NFKD", s)
    s = "".join(ch for ch in s if not unicodedata.combining(ch))
    s = s.lower().replace("&", " and ").replace("+", " and ").replace("'", "")
    s = "".join(ch if ch.isalnum() else " " for ch in s)
    return " ".join(s.split())


def fold_nospace(s):
    return fold(s).replace(" ", "")


def fold_key(artist, song):
    """The retry-queue key for a play."""
    return fold(artist) + "|" + fold(song)


def _drop_the(f):
    return f[4:] if f.startswith("the ") else f


def _akey(s):
    """Artist comparison key: fold minus a leading 'the '."""
    return _drop_the(fold(s)) or (s or "").strip().lower()


def _tkey(s):
    """Title comparison key for an already-folded title."""
    return _drop_the(s)


def _nospace(s):
    return s.replace(" ", "")


# --------------------------------------------------------------------------
# Title decorations
# --------------------------------------------------------------------------
_TRAIL_BR = re.compile(r"\s*[\(\[]([^()\[\]]*)[\)\]]\s*$")
_TRAIL_DASH = re.compile(r"^(.*\S)\s+[-–—]\s+(\S.*)$", re.S)
_TRAIL_FEAT = re.compile(r"^(.*?\S)\s+((?:featuring|feat\.?|ft\.?)\s+[^()\[\]]+)$", re.I | re.S)

_STD_SET = frozenset({
    "radio edit", "single version", "album version", "original version", "original mix",
    "single edit", "lp version", "mono", "stereo", "mono version", "stereo version",
    "explicit", "explicit version", "clean", "bonus track", "single",
})
_STD_RES = [re.compile(p) for p in (
    r"(?:feat|ft|featuring|with) .+",
    r"(?:\d{4} )?(?:digital )?re ?master(?:ed)?(?: (?:\d{4}|version|edition))?",
    r"\d{4}",
    r"from (?:the )?.*(?:soundtrack|motion picture|film|series|musical|movie|show|game|score|ost)",
)]
_FROM_QUOTED_RE = re.compile(r"from\s+[\"“]")


def _is_standard(inner):
    f = fold(inner)
    if not f:
        return False
    if f in _STD_SET:
        return True
    if any(r.fullmatch(f) for r in _STD_RES):
        return True
    return bool(_FROM_QUOTED_RE.match(inner.strip().lower()))


def _strip_decor(raw, standard_only=True):
    """Strip trailing '(...)' / '[...]' / ' - ...' / bare ' feat. X' segments
    (only classified STANDARD ones unless standard_only is False). Returns
    (remaining text, [removed inner texts])."""
    cur = (raw or "").strip()
    removed = []
    while True:
        rest = inner = None
        m = _TRAIL_BR.search(cur)
        if m:
            rest, inner = cur[:m.start()], m.group(1)
        else:
            m = _TRAIL_DASH.match(cur)
            if m:
                rest, inner = m.group(1), m.group(2)
            else:
                m = _TRAIL_FEAT.match(cur)
                if m:
                    rest, inner = m.group(1), m.group(2)
        if inner is None or not rest.strip():
            break
        if standard_only and not _is_standard(inner):
            break
        removed.append(inner)
        cur = rest.strip()
    return cur, removed


def title_core(s):
    """fold() of the title after stripping STANDARD trailing decorations."""
    return fold(_strip_decor(s)[0])


def title_loose(s):
    """fold() of the title after stripping ANY trailing bracket/' - ' segments."""
    return fold(_strip_decor(s, standard_only=False)[0])


def _variant_counter(text):
    return Counter(w for w in fold(text).split() if w in _VARIANT_SET)


def _core_display(song):
    """Play title minus standard decorations, quotes straightened, for queries."""
    s = _strip_decor(song)[0].translate(_FOLD_TRANS)
    return _drop_cf(s).replace('"', "").strip()


# --------------------------------------------------------------------------
# L0: parse the play
# --------------------------------------------------------------------------
_SEP_RE = re.compile(
    r"(?P<feat>\s+(?:featuring|feat\.?|ft\.?)\s+)"
    r"|(?P<co>\s+(?:with|w/|&|and|\+|x|vs\.?|v\.)\s+|\s*[,;]\s*|\s+/\s+)",
    re.I,
)
_NICK_RE = re.compile(r'\s*["“„][^"“”„]*["”“]\s*')
_ASIDE_RE = re.compile(r"\s*\([^)]*\)\s*")
_TITLE_FEAT_RES = (
    re.compile(r"[\(\[]\s*(?:featuring|feat\.?|ft\.?|with)\s+([^()\[\]]+?)\s*[\)\]]", re.I),
    re.compile(r"\s[-–—]\s+(?:featuring|feat\.?|ft\.?)\s+(.+?)\s*$", re.I),
    re.compile(r"\s(?:featuring|feat\.?|ft\.?)\s+([^()\[\]]+?)\s*$", re.I),
)


@dataclass
class ParsedPlay:
    primary: str
    parts: list              # [(name, role, start, end)]; start/end -1 for title-derived parts
    cleaned_artist: str
    title_raw: str
    title_core: str
    title_loose: str
    flags: tuple             # variant words in the title outside standard decorations
    recording_id: object = None
    artist_raw: str = ""
    core_display: str = ""


def _clean_artist(artist):
    s = artist or ""
    t = _NICK_RE.sub(" ", s)
    t = _ASIDE_RE.sub(" ", t)
    t = " ".join(t.split())
    return t or " ".join(s.split())


def _split_artist(cleaned):
    parts = []
    state = "co"

    def add(start, end):
        seg = cleaned[start:end]
        s2 = start + (len(seg) - len(seg.lstrip()))
        e2 = end - (len(seg) - len(seg.rstrip()))
        if e2 > s2:
            parts.append((cleaned[s2:e2], "primary" if not parts else state, s2, e2))

    pos = 0
    for m in _SEP_RE.finditer(cleaned):
        add(pos, m.start())
        if m.group("feat"):
            state = "featured"
        pos = m.end()
    add(pos, len(cleaned))
    return parts


def _split_names(text):
    return [p[0] for p in _split_artist(" ".join((text or "").split()))]


def _title_credit_names(title):
    """Names credited inside title decorations: '(feat. X)', '[Feat. X]',
    '(with X)', ' - feat. X', bare ' feat. X'."""
    names, seen = [], set()
    for rx in _TITLE_FEAT_RES:
        for m in rx.finditer(title or ""):
            for n in _split_names(m.group(1)):
                k = _akey(n)
                if k and k not in seen:
                    seen.add(k)
                    names.append(n)
    return names


def parse_play(artist, song, *, recording_id=None):
    artist = artist or ""
    song = song or ""
    cleaned = _clean_artist(artist)
    parts = _split_artist(cleaned)
    primary = parts[0][0] if parts else cleaned
    for n in _title_credit_names(song):
        parts.append((n, "featured", -1, -1))
    core_text, _ = _strip_decor(song)
    return ParsedPlay(
        primary=primary,
        parts=parts,
        cleaned_artist=cleaned,
        title_raw=song,
        title_core=fold(core_text),
        title_loose=title_loose(song),
        flags=tuple(sorted(_variant_counter(core_text).elements())),
        recording_id=recording_id,
        artist_raw=artist,
        core_display=_core_display(song),
    )


# --------------------------------------------------------------------------
# Candidate access
# --------------------------------------------------------------------------
def _item_names(item):
    names = []
    arts = item.get("artists")
    if arts:
        for a in arts:
            n = a.get("name") if isinstance(a, dict) else a
            if n:
                names.append(str(n))
    else:
        flat = item.get("artist") or ""
        if flat:
            names.append(flat)
            names.extend(p.strip() for p in flat.split(", ") if p.strip() and p.strip() != flat)
    return names


def _item_key(item):
    k = item.get("id") or item.get("uri")
    if k:
        return k
    return (item.get("name"), tuple(_item_names(item)))


def _norm_isrc(code):
    return re.sub(r"[^A-Za-z0-9]", "", str(code or "")).upper()


def _year(s):
    m = re.match(r"\s*(\d{4})", str(s or ""))
    return int(m.group(1)) if m else None


# --------------------------------------------------------------------------
# Artist comparison
# --------------------------------------------------------------------------
def _tokens(s):
    return {t for t in fold(s).split() if t != "the"}


def _jaccard(a, b):
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def _artist_compare(item, play, mb):
    parts = play.parts
    cleaned = play.cleaned_artist
    real = _item_names(item)
    title_names = _title_credit_names(item.get("name") or "")
    aliases = [a for a in (mb.get("aliases") or []) if a]
    out = {"tier": None, "covered": 0, "reason": "", "detail": ""}
    if not parts:
        out["detail"] = "play has no artist"
        return out

    # contiguous runs over the artist-field parts, plus single title-derived parts
    art_idx = [k for k, p in enumerate(parts) if p[2] >= 0]
    runs = []
    for a in art_idx:
        for b in art_idx:
            if b >= a:
                runs.append((a, b, cleaned[parts[a][2]:parts[b][3]]))
    for k, p in enumerate(parts):
        if p[2] < 0:
            runs.append((k, k, p[0]))
    # MusicBrainz aliases are alternate spellings of the PRIMARY: extra runs for part 0
    for al in aliases:
        runs.append((0, 0, al))
    run_keys = []
    for a, b, text in runs:
        k = _akey(text)
        run_keys.append((a, b, k, _nospace(k)))

    names = [(n, "real") for n in real] + [(n, "title") for n in title_names]
    covered, covered_real = set(), set()
    for n, kind in names:
        nk = _akey(n)
        if not nk:
            continue
        nn = _nospace(nk)
        for a, b, rk, rn in run_keys:
            if rk != nk and rn != nn:
                continue
            if kind == "title" and a == 0:
                continue          # title-credited names never cover the primary
            idxs = range(a, b + 1)
            covered.update(idxs)
            if kind == "real":
                covered_real.update(idxs)
    out["covered"] = len(covered)
    credited = ", ".join(real)
    co_idx = [k for k, p in enumerate(parts) if p[1] == "co"]
    if 0 in covered:
        missing = [parts[k][0] for k in co_idx if k not in covered]
        if not missing:
            out["tier"] = "full"
        else:
            out["tier"] = "partial"
            out["reason"] = "missing_co_artist"
            out["detail"] = f"only {credited} credited; query also names {', '.join(missing)}"
        return out
    if covered_real:
        out["tier"] = "secondary"
        out["reason"] = "secondary_artist_only"
        out["detail"] = f"only {credited} credited; primary artist {play.primary} not credited"
        return out
    cand_tokens = [(n, _tokens(n)) for n in real]
    query_names = [parts[k][0] for k in art_idx] + aliases
    for qn in query_names:
        pt = _tokens(qn)
        for n, ct in cand_tokens:
            if _jaccard(pt, ct) >= TOKEN_JACCARD_MIN:
                out["tier"] = "token"
                out["reason"] = "artist_token_overlap"
                out["detail"] = f"artist names only overlap partially ({qn} vs {n})"
                return out
    out["detail"] = f"artist mismatch: {credited or 'no credits'} vs {play.cleaned_artist}"
    return out


# --------------------------------------------------------------------------
# Title comparison
# --------------------------------------------------------------------------
def _spelling_variant(x, y):
    if x == y:
        return False
    if "our" in x and x.replace("our", "or", 1) == y:
        return True
    for s1, s2 in (("ise", "ize"), ("ised", "ized"), ("ising", "izing"), ("isation", "ization"),
                   ("yse", "yze"), ("ysed", "yzed"), ("ysing", "yzing")):
        if x.endswith(s1) and y == x[:-len(s1)] + s2:
            return True
    if x.endswith("re") and y == x[:-2] + "er":
        return True
    if x.endswith("ing") and y == x[:-1]:
        return True
    return (x, y) == ("n", "and")


def _fuzzy_equal(a, b):
    wa, wb = a.split(), b.split()
    if not wa or len(wa) != len(wb):
        return False
    if difflib.SequenceMatcher(None, a, b).ratio() < FUZZY_MIN_RATIO:
        return False
    diff = [(x, y) for x, y in zip(wa, wb) if x != y]
    return bool(diff) and all(_spelling_variant(x, y) or _spelling_variant(y, x) for x, y in diff)


def _title_tier(cand_raw, play):
    a = _tkey(fold(cand_raw))
    b = _tkey(fold(play.title_raw))
    if a and (a == b or _nospace(a) == _nospace(b)):
        return "exact"
    ca = _tkey(title_core(cand_raw))
    cb = _tkey(play.title_core)
    if ca and (ca == cb or _nospace(ca) == _nospace(cb)):
        return "decoration"
    if ca and _fuzzy_equal(ca, cb):
        return "fuzzy"
    la = _tkey(title_loose(cand_raw))
    lb = _tkey(play.title_loose)
    if la and la == lb:
        return "unclassified"
    return None


def _version_veto(cand_raw, play):
    cand = _variant_counter(_strip_decor(cand_raw)[0])
    want = Counter(play.flags)
    if cand == want:
        return None
    extra = sorted((cand - want).elements())
    lacking = sorted((want - cand).elements())
    bits = []
    if extra:
        bits.append("candidate adds " + "/".join(extra))
    if lacking:
        bits.append("candidate lacks " + "/".join(lacking))
    return "; ".join(bits)


def _tribute_veto(item, play):
    cand_text = " ".join(
        [fold(n) for n in _item_names(item)]
        + [fold((item.get("album") or {}).get("name")), fold(item.get("name"))])
    cand_text = f" {cand_text} "
    play_text = f" {fold(play.artist_raw)} {fold(play.title_raw)} "
    for marker in TRIBUTE_MARKERS:
        m = f" {fold(marker)} "
        if m in cand_text and m not in play_text:
            return marker
    return None


# --------------------------------------------------------------------------
# Scoring and decision
# --------------------------------------------------------------------------
_TITLE_RANK = {"isrc": 0, "exact": 0, "decoration": 1, "fuzzy": 2, "unclassified": 3}
_TITLE_REASON = {"exact": "exact_title", "decoration": "decorated_title", "fuzzy": "fuzzy_title"}


def score_candidate(item, play, *, mb=None):
    mb = mb or {}
    name = item.get("name") or ""
    a = _artist_compare(item, play, mb)
    out = {"score": 0.0, "veto": None, "artist_tier": a["tier"], "title_tier": None,
           "covered": a["covered"], "reason": "", "detail": ""}

    def veto(code, detail):
        out.update(veto=code, reason=code, detail=detail, score=0.0)
        return out

    if a["tier"] is None:
        return veto("artist_mismatch", a["detail"])
    vd = _version_veto(name, play)
    if vd:
        return veto("version_mismatch", vd)
    tm = _tribute_veto(item, play)
    if tm:
        return veto("karaoke_or_tribute", f"candidate mentions '{tm}'")
    first = _year(mb.get("first_release_date"))
    cand_year = _year((item.get("album") or {}).get("release_date"))
    if first is not None and cand_year is not None and cand_year < first - 1:
        return veto("predates_original", f"album year {cand_year} precedes first release {first}")

    cand_isrc = _norm_isrc((item.get("external_ids") or {}).get("isrc"))
    mb_isrcs = {_norm_isrc(c) for c in (mb.get("isrcs") or [])}
    if cand_isrc and cand_isrc in mb_isrcs and a["tier"] in ("full", "partial"):
        out.update(score=1.0, title_tier="isrc", reason="isrc", detail=f"ISRC {cand_isrc} matches MusicBrainz")
        return out

    tt = _title_tier(name, play)
    out["title_tier"] = tt
    if tt is None:
        return veto("title_mismatch", f"title '{name}' differs from '{play.title_raw}'")

    base = round(W_ARTIST * ARTIST_TIER_SCORE[a["tier"]] + W_TITLE * TITLE_TIER_SCORE[tt], 6)
    adj = 0.0
    length, dur = mb.get("length_ms"), item.get("duration_ms")
    if isinstance(length, (int, float)) and isinstance(dur, (int, float)):
        d = abs(dur - length)
        if d <= DURATION_TOLERANCE_MS:
            adj = DURATION_AGREE_BONUS
        elif d > DURATION_CONFLICT_MS:
            adj = -DURATION_CONFLICT_PENALTY
    score = min(1.0, max(0.0, round(base + adj, 6)))
    out["score"] = score
    if a["tier"] != "full":
        out["reason"], out["detail"] = a["reason"], a["detail"]
    elif tt == "unclassified":
        out["reason"] = "unclassified_decoration"
        out["detail"] = f"title '{name}' has an unclassified decoration vs '{play.title_raw}'"
    elif adj < 0 and base >= HIGH and score < HIGH:
        out["reason"] = "duration_mismatch"
        out["detail"] = "candidate duration differs from MusicBrainz length"
    else:
        out["reason"] = _TITLE_REASON[tt]
        out["detail"] = f"{a['tier']} artists, {tt} title"
    return out


def decide(score):
    s = round(score, 6)
    if s >= HIGH:
        return "high"
    if s >= REVIEW:
        return "review"
    return "none"


def _result(track=None, confidence="none", score=0.0, reason="", detail=""):
    return {"track": track, "confidence": confidence, "score": score, "reason": reason,
            "detail": detail, "layer": None, "layers_tried": [],
            "requests": {"spotify": 0, "mb": 0}}


def pick(items, play, *, mb=None):
    items = list(items or [])
    if not items:
        return _result(reason="no_candidates", detail="no candidates returned")
    scored, vetoes = [], Counter()
    for idx, it in enumerate(items):
        r = score_candidate(it, play, mb=mb)
        if r["veto"]:
            vetoes[r["veto"]] += 1
            continue
        standard = 0 if fold(it.get("name")) == fold(play.title_raw) else 1
        pop = it.get("popularity") or 0
        key = (-r["score"], -r["covered"], _TITLE_RANK.get(r["title_tier"], 9), standard, -pop, idx)
        scored.append((key, it, r))
    if not scored:
        top = vetoes.most_common(1)[0][0]
        return _result(reason="no_acceptable_candidate",
                       detail=f"all {len(items)} candidates vetoed; most common: {top}")
    scored.sort(key=lambda t: t[0])
    _, it, r = scored[0]
    conf = decide(r["score"])
    if conf == "none":
        return _result(score=r["score"], reason="no_acceptable_candidate",
                       detail=f"best score {r['score']:.2f} below review threshold ({r['reason']})")
    return _result(track=it, confidence=conf, score=r["score"], reason=r["reason"], detail=r["detail"])


# --------------------------------------------------------------------------
# Layered search
# --------------------------------------------------------------------------
def search_match(search_fn, artist, song, *, assist=None, recording_id=None,
                 max_spotify=MAX_SPOTIFY_REQUESTS, max_mb=MAX_MB_REQUESTS):
    play = parse_play(artist, song, recording_id=recording_id)
    items, layer_of, done = [], {}, set()
    layers = []
    st = {"sp": 0, "mb": 0, "info": {}, "res": pick([], play)}

    def touch(layer):
        if layer not in layers:
            layers.append(layer)

    def finished():
        return st["res"]["confidence"] == "high" and st["res"]["score"] >= 1.0

    def query(q, layer):
        if finished() or q in done or st["sp"] >= max_spotify:
            return
        done.add(q)
        st["sp"] += 1
        touch(layer)
        found = search_fn(q, {"type": "track", "limit": 10}) or []
        for it in found:
            k = _item_key(it)
            if k not in layer_of:
                layer_of[k] = layer
                items.append(it)
        st["res"] = pick(items, play, mb=st["info"] or None)

    def lookup(layer, **kw):
        if assist is None or st["mb"] >= max_mb:
            return
        touch(layer)
        try:
            info = assist.lookup(artist, song, **kw)
        except Exception:
            info = None
        if not isinstance(info, dict):
            return
        st["mb"] += int(info.get("requests", 0) or 0)
        st["info"] = info
        st["res"] = pick(items, play, mb=info)   # rescore everything on the one scale

    def isrc_queries(layer):
        for code in list(st["info"].get("isrcs") or [])[:2]:
            query(f"isrc:{code}", layer)

    l1_ran = False
    if assist is not None and recording_id:
        l1_ran = True
        lookup("L1", recording_id=recording_id)
        isrc_queries("L1")

    # L2 structured
    q2a = f"artist:{artist} track:{song}"
    query(q2a, "L2")
    if not (play.core_display == song and play.primary == artist):
        query(f'track:"{play.core_display}" artist:"{play.primary}"', "L2")

    # L3 unstructured
    q3a = f"{artist} {song}"
    query(q3a, "L3")
    q3b = f"{fold(play.primary)} {title_core(song)}"
    if q3b != fold(q3a):
        query(q3b, "L3")

    # L1b / L2b: MusicBrainz search + aliases, only when nothing is HIGH yet
    # (aliases from an L1 lookup are queried too: same budget, same scale)
    if assist is not None and st["res"]["confidence"] != "high":
        if not l1_ran:
            lookup("L1b")
            isrc_queries("L1b")
        for alias in list(st["info"].get("aliases") or [])[:2]:
            if st["res"]["confidence"] == "high":
                break
            query(f'track:"{play.core_display}" artist:"{alias}"', "L2b")

    res = st["res"]
    if res["track"] is not None:
        res["layer"] = layer_of.get(_item_key(res["track"]))
    res["layers_tried"] = list(layers)
    res["requests"] = {"spotify": st["sp"], "mb": st["mb"]}
    return res


def search_best(search_fn, artist, song):
    """Compat wrapper: the track when matching is confident (high), else None."""
    res = search_match(search_fn, artist, song)
    return res["track"] if res["confidence"] == "high" else None
