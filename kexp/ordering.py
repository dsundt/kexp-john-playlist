"""Pure ordering helpers: release-date parsing, sort keys, insertion and move planning.

No I/O. Everything here works on plain strings / lists so it is easy to test.
"""
import re
from bisect import bisect_left, bisect_right

MAX_URIS_PER_OP = 100

_DATE_RE = re.compile(r"^\s*(\d{4})(?:-(\d{2})(?:-(\d{2}))?)?(?:[T ].*)?\s*$")
_PRECISION_RANK = {"year": 1, "month": 2, "day": 3}
_RANK_PRECISION = {1: "year", 2: "month", 3: "day"}


def parse_date(s):
    """Parse "YYYY", "YYYY-MM", "YYYY-MM-DD" (optionally followed by a time part).

    Returns (year, month, day, precision); unusable input gives four Nones.
    Years outside 1000..2100 and impossible months/days are rejected.
    """
    none = (None, None, None, None)
    if not isinstance(s, str):
        return none
    m = _DATE_RE.match(s)
    if not m:
        return none
    year = int(m.group(1))
    if year < 1000 or year > 2100:
        return none
    month = int(m.group(2)) if m.group(2) else None
    day = int(m.group(3)) if m.group(3) else None
    if month is not None and not 1 <= month <= 12:
        return none
    if day is not None and not 1 <= day <= 31:
        return none
    if month is None:
        return (year, None, None, "year")
    if day is None:
        return (year, month, None, "month")
    return (year, month, day, "day")


def date_info(date_str, *, precision=None, source):
    """Normalise a date string into {"date", "precision", "source"}.

    The given precision is honoured when it is not finer than the string
    actually contains (Spotify "1985-01-01" with precision "year" -> "1985");
    otherwise the precision is derived from the string.
    """
    year, month, day, derived = parse_date(date_str)
    if year is None:
        return {"date": None, "precision": None, "source": source}
    rank = _PRECISION_RANK[derived]
    given = _PRECISION_RANK.get(precision) if isinstance(precision, str) else None
    if given is not None and given <= rank:
        rank = given
    if rank == 1:
        text = f"{year:04d}"
    elif rank == 2:
        text = f"{year:04d}-{month:02d}"
    else:
        text = f"{year:04d}-{month:02d}-{day:02d}"
    return {"date": text, "precision": _RANK_PRECISION[rank], "source": source}


def sort_key(item, info):
    """Playlist sort key; unknown dates sort last (year 9999)."""
    year, month, day, _ = parse_date((info or {}).get("date"))
    return (
        year or 9999,
        month or 0,
        day or 0,
        (item.get("artist") or "").lower(),
        (item.get("name") or "").lower(),
    )


def plan_insertions(current_keys, new):
    """Plan inserts of `new` [(key, uri), ...] into a list with `current_keys`.

    Each new track targets the index of the first existing item whose key is
    strictly greater (ties land after equal existing keys), else the end.
    Returns [{"position", "uris"}] in application order: descending position,
    and for chunks sharing a position the LAST chunk first, so that applying
    them in order leaves the chunks reading in order. Positions refer to the
    original list (valid because ops are applied from the end to the start).
    """
    if not new:
        return []
    n = len(current_keys)
    is_sorted = all(current_keys[i] <= current_keys[i + 1] for i in range(n - 1))

    def target(key):
        if is_sorted:
            return bisect_right(current_keys, key)
        for i, k in enumerate(current_keys):
            if k > key:
                return i
        return n

    placed = sorted(((target(k), k, u) for k, u in new), key=lambda t: (t[0], t[1]))
    groups = []  # (position, [uris])
    for pos, _key, uri in placed:
        if groups and groups[-1][0] == pos:
            groups[-1][1].append(uri)
        else:
            groups.append((pos, [uri]))
    ops = []
    for pos, uris in groups:
        chunks = [uris[i:i + MAX_URIS_PER_OP] for i in range(0, len(uris), MAX_URIS_PER_OP)]
        for chunk in reversed(chunks):
            ops.append({"position": pos, "uris": chunk})
    # Stable sort by descending position keeps the reversed chunk order intact.
    ops.sort(key=lambda op: -op["position"])
    return ops


def apply_insertions(current_uris, ops):
    """Simulate Spotify insert-at-position, applying ops in the given order."""
    out = list(current_uris)
    for op in ops:
        p = op["position"]
        out[p:p] = list(op["uris"])
    return out


def _lis_indices(seq):
    """Indices (into seq) of a longest strictly increasing subsequence."""
    tails = []      # tails[k] = smallest tail value of an increasing run of length k+1
    tail_idx = []   # index in seq of tails[k]
    prev = [-1] * len(seq)
    for i, v in enumerate(seq):
        k = bisect_left(tails, v)
        if k == len(tails):
            tails.append(v)
            tail_idx.append(i)
        else:
            tails[k] = v
            tail_idx[k] = i
        prev[i] = tail_idx[k - 1] if k > 0 else -1
    out = []
    i = tail_idx[-1] if tail_idx else -1
    while i != -1:
        out.append(i)
        i = prev[i]
    out.reverse()
    return out


def plan_moves(current_uris, desired_uris):
    """Plan Spotify reorder operations turning current into desired.

    Both must be permutations of each other (duplicates allowed; occurrences
    are matched in order). A longest increasing subsequence stays in place;
    every other element is moved right after its predecessor in desired order
    (or to the front). Consecutive elements adjacent in both the simulated list
    and desired order are coalesced into one move with range_length > 1.

    Each move uses Spotify semantics relative to the list BEFORE that move:
    range_start = index of the range's first item, insert_before = index
    before which the range is inserted.
    """
    if len(current_uris) != len(desired_uris):
        raise ValueError("current and desired differ in length")
    slots = {}
    for d, u in enumerate(desired_uris):
        slots.setdefault(u, []).append(d)
    used = {u: 0 for u in slots}
    sim = []
    for u in current_uris:
        if u not in slots or used[u] >= len(slots[u]):
            raise ValueError("current and desired are not permutations")
        sim.append(slots[u][used[u]])
        used[u] += 1
    # lengths are equal and nothing over-used, so every slot is used exactly once.

    in_place = {sim[i] for i in _lis_indices(sim)}
    n = len(sim)
    moves = []
    d = 0
    while d < n:
        if d in in_place:
            d += 1
            continue
        i = sim.index(d)
        length = 1
        while (d + length < n and (d + length) not in in_place
               and i + length < n and sim[i + length] == d + length):
            length += 1
        ib = sim.index(d - 1) + 1 if d > 0 else 0
        if ib != i:
            moves.append({"range_start": i, "insert_before": ib, "range_length": length})
            seg = sim[i:i + length]
            del sim[i:i + length]
            at = ib if ib <= i else ib - length
            sim[at:at] = seg
        d += length
    return moves


def apply_moves(uris, moves):
    """Simulate Spotify reorder semantics exactly.

    For each move, the range [range_start, range_start + range_length) of the
    list as it is before the move is removed and inserted before the item that
    was at index insert_before (also before the move).
    """
    out = list(uris)
    for m in moves:
        s, ib, length = m["range_start"], m["insert_before"], m["range_length"]
        seg = out[s:s + length]
        del out[s:s + length]
        at = ib if ib <= s else ib - length
        out[at:at] = seg
    return out
