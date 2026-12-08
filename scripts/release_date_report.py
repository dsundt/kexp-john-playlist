#!/usr/bin/env python3
"""Compare the playlist order under Spotify album dates vs ORIGINAL release dates.

Read-only: reads the backup and playlist cache, resolves a deterministic sample
against MusicBrainz (or nothing, with --offline), and writes ONE file,
<out-dir>/release_date_comparison.md. Nothing on Spotify is changed and the
release-date cache is only saved with --save-cache.

    python scripts/release_date_report.py --out-dir /tmp/report [--sample 150] [--offline]
"""
import argparse
import json
import os
import statistics
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from kexp import ledger as ledger_mod  # noqa: E402
from kexp import ordering  # noqa: E402
from kexp import release_dates as rd  # noqa: E402

DEFAULT_BACKUP = "data/backups/playlist-20260723-controlled.json"
DEFAULT_PLAYLIST_CACHE = "data/playlist_cache.json"
DEFAULT_LEDGER = "data/ledger.jsonl"
REPORT_NAME = "release_date_comparison.md"
ANOMALY_CLASSES = ["sources_disagree", "date_missing", "after_first_air",
                   "mb_kexp_conflict", "before_artist_debut", "version_mismatch"]
TOP_MOVES = 25
EXAMPLES = 25
MIN_DISTINCT = 5
MAX_LISTED_MISSING = 50


class ReportInputError(Exception):
    pass


# ------------------------------------------------------------------ MB helpers

class NoMusicBrainz:
    """MB stand-in for --offline: answers nothing and makes no requests."""
    errored = False

    def recording(self, mbid):
        return None

    def release_group(self, mbid):
        return None

    def isrc_recordings(self, isrc):
        return []

    def artist_earliest(self, mbid):
        return None


class CountingSession:
    """Wraps a requests-like session and counts GETs."""

    def __init__(self, session):
        self.session = session
        self.requests = 0

    def get(self, *a, **kw):
        self.requests += 1
        return self.session.get(*a, **kw)


# ------------------------------------------------------------------- the core

def sample_indices(n_items, n_sample):
    """Deterministic, evenly spaced indices into a list of n_items."""
    if n_sample <= 0 or n_items <= 0:
        return []
    if n_sample >= n_items:
        return list(range(n_items))
    return sorted({(i * n_items) // n_sample for i in range(n_sample)})


def _kexp_context(entry):
    if not entry:
        return None, None
    kexp = {"song": entry.get("song")}
    # Production ledger entries store the MusicBrainz ids with a "kexp_" prefix;
    # the resolver expects the bare names. Prefer prefixed, fall back to bare.
    for k in ("recording_id", "release_group_id", "artist_ids"):
        for src in ("kexp_" + k, k):
            if entry.get(src) not in (None, "", []):
                kexp[k] = entry[src]
                break
    for k in ("album", "is_live", "artist"):
        if entry.get(k) not in (None, "", []):
            kexp[k] = entry[k]
    return kexp, entry.get("first_aired_at")


def _before_info(resolver_before, item):
    # Spotify album key only (not overrides): the playlist today is ordered by it.
    fn = getattr(resolver_before, "spotify_info", None)
    if fn:
        return fn(item)
    return ordering.date_info(item.get("album_release_date"),
                              precision=item.get("album_release_date_precision"),
                              source="spotify_album")


def _year(info):
    return ordering.parse_date((info or {}).get("date"))[0]


def _fmt_date(info):
    d = (info or {}).get("date")
    return d if d else "unknown"


def _cell(text):
    return str(text if text is not None else "").replace("|", "\\|").replace("\n", " ")


def _ranks(entries, key):
    order = sorted(range(len(entries)), key=lambda i: ordering.sort_key(entries[i]["item"],
                                                                        entries[i][key]))
    pos = [0] * len(entries)
    for rank, i in enumerate(order):
        pos[i] = rank
    return pos


def analyze(uris, items_by_uri, ledger_by_id, resolver_before, resolver_after, sample_ids):
    """Resolve every track and compute before/after order. Returns a dict."""
    entries, missing = [], []
    resolved_by_id = {}
    for uri in uris:
        item = items_by_uri.get(uri)
        if not item:
            missing.append(uri)
            continue
        sid = item.get("id")
        before = _before_info(resolver_before, item)
        detail = None
        if sid in sample_ids:
            if sid in resolved_by_id:
                detail = resolved_by_id[sid]
            else:
                kexp, aired = _kexp_context(ledger_by_id.get(sid))
                detail = resolver_after.resolve(item, kexp, aired)
                resolved_by_id[sid] = detail
            after = {"date": detail["date"], "precision": detail["precision"],
                     "source": detail["source"]}
        else:
            after = resolver_after.info_for(item)
        entries.append({"uri": uri, "item": item, "before": before, "after": after,
                        "detail": detail})
    pb, pa = _ranks(entries, "before"), _ranks(entries, "after")
    for i, e in enumerate(entries):
        e["pos_before"], e["pos_after"] = pb[i], pa[i]
        e["shift"] = abs(pa[i] - pb[i])
        e["date_changed"] = (e["before"].get("date") != e["after"].get("date"))
        yb, ya = _year(e["before"]), _year(e["after"])
        e["year_delta"] = (ya - yb) if (yb is not None and ya is not None) else 0
        e["year_changed"] = yb != ya
    return {"entries": entries, "missing": missing, "resolved": resolved_by_id}


def _move_sort(e):
    return (-abs(e["year_delta"]), -e["shift"], (e["item"].get("artist") or "").lower(),
            (e["item"].get("name") or "").lower())


def _row(e):
    d = e["detail"]
    reason = (d or {}).get("reason") or ""
    it = e["item"]
    return (f"| {_cell(it.get('artist'))} | {_cell(it.get('name'))} | "
            f"{_fmt_date(e['before'])} \u2192 {_fmt_date(e['after'])} | "
            f"{_cell(e['after'].get('source'))} | {_cell(reason)} | "
            f"{e['year_delta']:+d} | {e['shift']} |")


_TABLE_HEAD = ["| Artist | Title | Spotify \u2192 original | Source | Reason | Year \u0394 | Position shift |",
               "|---|---|---|---|---|---|---|"]


def pick_examples(details, n=EXAMPLES):
    """details: sampled entries with a resolution. Returns (chosen, distinct_all)."""
    ranked = sorted(details, key=_move_sort)
    distinct = [e for e in ranked if e["detail"].get("version") == "distinct_version"]
    chosen, seen = [], set()

    def take(group, limit):
        c = 0
        for e in group:
            if c >= limit or len(chosen) >= n:
                break
            if id(e) in seen:
                continue
            seen.add(id(e))
            chosen.append(e)
            c += 1

    take(distinct, MIN_DISTINCT)
    take([e for e in ranked if e["detail"].get("reason") == "reissue"], 5)
    take([e for e in ranked if e["detail"].get("reason") == "compilation"], 5)
    take(ranked, n)
    return chosen, distinct


def build_report(uris, items_by_uri, ledger_by_id, resolver_before, resolver_after,
                 sample_ids, run_info=None):
    run_info = run_info or {}
    sample_ids = set(sample_ids)
    a = analyze(uris, items_by_uri, ledger_by_id, resolver_before, resolver_after, sample_ids)
    entries, missing = a["entries"], a["missing"]
    sampled = [e for e in entries if e["detail"] is not None]
    shifts = [e["shift"] for e in entries]
    changed = [e for e in entries if e["date_changed"]]
    year_changed = [e for e in entries if e["year_changed"]]
    moved = [e for e in entries if e["shift"] > 0]

    out = ["# Release date comparison: Spotify album date vs original date", ""]

    # 1. summary
    out += ["## 1. Summary", ""]
    out.append(f"- Total URIs in backup: {len(uris)}")
    out.append(f"- With metadata: {len(entries)}")
    out.append(f"- No metadata: {len(missing)}")
    out.append(f"- Sampled and resolved against all sources: {len(sampled)} "
               f"(sample size requested: {run_info.get('sample', len(sample_ids))})")
    by_source = {}
    for e in entries:
        s = e["after"].get("source") or "unknown"
        by_source[s] = by_source.get(s, 0) + 1
    out.append("- Tracks by resolved source (whole playlist): " + (
        ", ".join(f"{k}: {v}" for k, v in sorted(by_source.items())) or "none"))
    out.append(f"- Tracks whose date changes: {len(changed)}")
    out.append(f"- Tracks whose YEAR changes: {len(year_changed)}")
    out.append(f"- Tracks whose position changes: {len(moved)}")
    med = statistics.median(shifts) if shifts else 0
    out.append(f"- Position shift: median {med:g}, max {max(shifts) if shifts else 0}")
    out.append("")
    out.append("Impact is computed over the whole playlist (positions are ranks among tracks with "
               "metadata, ordered by year, month, day, artist, title). Only the sampled tracks "
               "can differ from Spotify unless the release-date cache or overrides cover more "
               "tracks, so these counts are a lower bound for the full effect.")
    if missing:
        out += ["", f"URIs with no metadata ({len(missing)}):"]
        out += [f"- `{u}`" for u in missing[:MAX_LISTED_MISSING]]
        if len(missing) > MAX_LISTED_MISSING:
            out.append(f"- ... and {len(missing) - MAX_LISTED_MISSING} more")
    out.append("")

    # 2. largest moves
    out += [f"## 2. Largest moves (top {TOP_MOVES} by year change, then position shift)", ""]
    top = sorted(changed, key=_move_sort)[:TOP_MOVES]
    if top:
        out += _TABLE_HEAD + [_row(e) for e in top]
    else:
        out.append("No track changes date.")
    out.append("")

    # 3. anomalies
    counts = {}
    for e in sampled:
        for cls in e["detail"].get("anomalies") or []:
            counts[cls] = counts.get(cls, 0) + 1
    out += ["## 3. Anomaly classes (sampled tracks)", ""]
    for cls in ANOMALY_CLASSES + sorted(set(counts) - set(ANOMALY_CLASSES)):
        out.append(f"- {cls}: {counts.get(cls, 0)}")
    out.append("")

    # 4. examples
    chosen, distinct = pick_examples(sampled)
    out += [f"## 4. Examples ({len(chosen)})", ""]
    out.append(f"Distinct-version tracks in the sample: {len(distinct)}.")
    if len(distinct) < MIN_DISTINCT:
        out.append(f"Only {len(distinct)} distinct version(s) found in the sample "
                   f"(fewer than {MIN_DISTINCT}); every one found:")
        out += [f"- {_cell(e['item'].get('artist'))} - {_cell(e['item'].get('name'))}: "
                f"{_fmt_date(e['before'])} \u2192 {_fmt_date(e['after'])} "
                f"({_cell(e['after'].get('source'))})" for e in distinct]
    out.append("")
    if chosen:
        out += ["| Artist | Title | Spotify \u2192 original | Source | Reason | Year \u0394 | "
                "Position shift | Version |", "|---|---|---|---|---|---|---|---|"]
        for e in chosen:
            out.append(_row(e) + f" {e['detail'].get('version') or ''} |")
    else:
        out.append("No sampled tracks.")
    out.append("")

    # 5. footer
    out += ["## How this was produced", ""]
    out.append(f"- Arguments: `{run_info.get('args', '')}`")
    out.append(f"- Network: {'off (--offline; MusicBrainz not contacted)' if run_info.get('offline') else 'on (MusicBrainz, throttled to 1 request/second)'}")
    n_req = run_info.get("mb_requests", 0)
    out.append(f"- MusicBrainz requests made: {n_req() if callable(n_req) else n_req}")
    out.append(f"- Resolver lookups: {getattr(resolver_after, 'lookups', 0)}")
    for note in run_info.get("notes") or []:
        out.append(f"- {note}")
    out.append("- Nothing on Spotify was changed; the playlist and backup were only read.")
    out.append("")
    return "\n".join(out)


# ----------------------------------------------------------------------- I/O

def load_backup(path):
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError) as e:
        raise ReportInputError(f"cannot read backup {path}: {e}")
    uris = data.get("uris") if isinstance(data, dict) else None
    if not isinstance(uris, list):
        raise ReportInputError(f"backup {path} has no 'uris' list")
    return data.get("snapshot_id"), [u for u in uris if isinstance(u, str)]


def load_playlist_cache(path):
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as e:
        raise ReportInputError(f"cannot read playlist cache {path}: {e}")
    items = data.get("items") if isinstance(data, dict) else None
    if not isinstance(items, list):
        raise ReportInputError(f"playlist cache {path} has no 'items' list")
    return data.get("snapshot_id"), [i for i in items if isinstance(i, dict)]


def fetch_playlist_readonly(env, session_factory=None, client_factory=None):
    from kexp.config import Config
    cfg = Config.from_env(env)
    need = [n for n, v in (("SPOTIFY_CLIENT_ID", cfg.client_id),
                           ("SPOTIFY_CLIENT_SECRET", cfg.client_secret),
                           ("SPOTIFY_REFRESH_TOKEN", cfg.refresh_token),
                           ("SPOTIFY_PLAYLIST_ID", cfg.playlist_id)) if not v]
    if need:
        return None
    if client_factory is None:
        from kexp.http import make_session
        from kexp.spotify_client import SpotifyClient
        client = SpotifyClient(make_session(), cfg)
    else:
        client = client_factory(cfg)
    token = client.refresh_token()
    return client.fetch_playlist(token)


def pick_sample(uris, items_by_uri, n):
    cand = []
    seen = set()
    for u in uris:
        it = items_by_uri.get(u)
        if it and it.get("id") and it["id"] not in seen:
            seen.add(it["id"])
            cand.append(it["id"])
    return {cand[i] for i in sample_indices(len(cand), n)}


def main(argv=None, env=None, mb_session=None, client_factory=None):
    env = os.environ if env is None else env
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--out-dir", required=True)
    p.add_argument("--backup", default=DEFAULT_BACKUP)
    p.add_argument("--playlist-cache", default=DEFAULT_PLAYLIST_CACHE)
    p.add_argument("--ledger", default=DEFAULT_LEDGER)
    p.add_argument("--cache", default=rd.CACHE_PATH, help="release-date cache (read-only unless --save-cache)")
    p.add_argument("--overrides", default=rd.OVERRIDES_PATH)
    p.add_argument("--sample", type=int, default=150)
    p.add_argument("--offline", action="store_true", help="never contact MusicBrainz")
    p.add_argument("--save-cache", action="store_true")
    args = p.parse_args(argv)
    if args.offline and args.save_cache:
        p.error("--save-cache cannot be combined with --offline "
                "(offline results are fallbacks, not resolutions)")
    arg_text = " ".join(argv if argv is not None else sys.argv[1:])

    try:
        backup_snap, uris = load_backup(args.backup)
        loaded = load_playlist_cache(args.playlist_cache)
        notes = []
        if loaded is None:
            loaded = fetch_playlist_readonly(env, client_factory=client_factory)
            if loaded is None:
                raise ReportInputError(
                    f"{args.playlist_cache} is missing and the backup has URIs only, so track "
                    "metadata is unavailable. Either provide --playlist-cache (written by the "
                    "pipeline at run time) or set SPOTIFY_CLIENT_ID, SPOTIFY_CLIENT_SECRET, "
                    "SPOTIFY_REFRESH_TOKEN and SPOTIFY_PLAYLIST_ID to read the playlist read-only.")
            notes.append("Track metadata was read from the live playlist (read-only GETs).")
        else:
            notes.append(f"Track metadata from {args.playlist_cache}.")
        pl_snap, items = loaded
        if backup_snap and pl_snap and backup_snap != pl_snap:
            notes.append("Playlist metadata snapshot differs from the backup snapshot; "
                         "tracks added or removed since the backup may be missing metadata.")
    except ReportInputError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2

    items_by_uri = {i["uri"]: i for i in items if i.get("uri")}
    ledger_by_id = {e["spotify_id"]: e for e in ledger_mod.read(args.ledger)
                    if e.get("spotify_id")}
    sample_ids = pick_sample(uris, items_by_uri, args.sample)

    counter = None
    if args.offline:
        mb = NoMusicBrainz()
    else:
        if mb_session is None:
            from kexp.http import make_session
            mb_session = make_session()
        counter = CountingSession(mb_session)
        mb = rd.MusicBrainz(counter)
    before = rd.ReleaseDateResolver("spotify_album", cache_path=args.cache,
                                    overrides_path=args.overrides)
    after = rd.ReleaseDateResolver(rd.DEFAULT_MODE, mb=mb, cache_path=args.cache,
                                   overrides_path=args.overrides,
                                   max_lookups=args.sample)

    # mb_requests is a callable: it is read when the footer is written, after resolution.
    info = {"args": arg_text, "offline": args.offline, "sample": args.sample, "notes": notes,
            "mb_requests": lambda: counter.requests if counter else 0}
    md = build_report(uris, items_by_uri, ledger_by_id, before, after, sample_ids, info)
    if args.save_cache:
        after.save()
        md += "\nThe release-date cache was saved (--save-cache).\n"

    os.makedirs(args.out_dir, exist_ok=True)
    out_path = os.path.join(args.out_dir, REPORT_NAME)
    with open(out_path, "w", encoding="utf-8") as f:
        f.write(md)
    print(out_path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
