"""Pipeline orchestration: wire the kexp.* modules into the daily run.

Preserves the behavior of the original single-file scripts/run.py — weekday +
PT time gates (email after 10:10, reorder after 10:20, dedupe after 10:25),
once-per-day seen.json flags, one-time 2025->today backfill, the KEXP
morning-show (7-10am PT, weekdays, John Richards) window logic, and audit-feed
writes — but routes all HTTP through the tested kexp.* clients and adds the new
safety behaviors:

  * dedupe via snapshot-guarded uri-based DELETE + kept-copy re-add (never
    full-replace/truncate; only removed uris are touched);
  * reorder is a report-only-by-default repair (REORDER_APPLY=1): backup ->
    in-place moves -> verify -> auto-restore on failure;
  * add-time dedupe (skip candidates already in the playlist by id/ISRC/safe key);
  * a failure-alert email wrapped around the whole run (then re-raise so the
    GitHub Action still shows red).

`dry_run` (== not config.do_spotify_adds) short-circuits every mutating client
call: no add/PUT/POST/DELETE is issued, but the run still reads, logs what it
WOULD do, and writes the heartbeat.

Dependency injection: `main(session=..., env=..., now=...)` lets tests drive the
whole flow with a fake session / env / clock; production calls `main()` bare.
"""
import csv
import json
import os
import re
import smtplib
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone, date
from email.message import EmailMessage

import requests

from kexp import alerting
from kexp import audit as audit_mod
from kexp import backup as backup_mod
from kexp import ledger as ledger_mod
from kexp import pending as pending_mod
from kexp.fileutil import atomic_write_json
from kexp import emailer
from kexp import feed as feed_mod
from kexp.config import Config
from kexp.dedupe import classify
from kexp.http import make_session, request_json
from kexp.kexp_client import KexpClient
from kexp import ordering
from kexp import release_dates
from kexp.release_dates import ReleaseDateResolver, mode_from_env
from kexp.matching import fold_key, normalize_title, search_match
# RETRY_QUEUE_PATH / MATCH_OVERRIDES_PATH are module constants here (tests
# monkeypatch them); read_not_found_rows moved to kexp.retry_queue but stays
# importable from this module.
from kexp.retry_queue import (DEFAULT_RETRY_MAX, MATCH_OVERRIDES_PATH,
                              RETRY_QUEUE_PATH, RetryQueue, load_overrides,
                              read_not_found_rows)
from kexp.plays import (PT, clean_title, is_morning_show_airdate,  # noqa: F401 (re-exported)
                        john_trackplays, play_key, previous_weekday, show_window)
from kexp.spotify_client import SpotifyClient, PlaylistVerifyError

# ---- Paths (repo-relative; the GitHub Action runs from the repo root) ----
FEED_PATH = "docs/feed.xml"
SEEN_PATH = "data/seen.json"
LOG_NOT_FOUND = "data/not_found.csv"
DAILY_DIR = "data/daily"
BACKUP_DIR = "data/backups"
HEARTBEAT_PATH = "data/heartbeat.json"
LEDGER_PATH = ledger_mod.LEDGER_PATH
PENDING_PATH = pending_mod.PENDING_PATH
RECOVERY_PLAN_PATH = "data/recovery_plan.json"
RETRY_PLAN_PATH = "data/retry_plan.json"
NEAR_MISSES_PATH = audit_mod.NEAR_MISSES_PATH
ANOMALIES_PATH = release_dates.ANOMALIES_PATH

FEED_TITLE = "KEXP — John Richards — Spotify Matches"
FEED_LINK = "https://www.kexp.org/schedule/"
FEED_DESC = ("Tracks played during The Morning Show (KEXP) matched on Spotify; "
             "also auto-added to the target playlist.")

SPOTIFY_SEARCH_URL = "https://api.spotify.com/v1/search"
SPOTIFY_TRACK_URL_TPL = "https://api.spotify.com/v1/tracks/{track_id}"
PLAYLIST_ITEMS_TPL = "https://api.spotify.com/v1/playlists/{playlist_id}/tracks"

ROLLING_WINDOW_MINUTES = 30


# --------------------------------------------------------------------------- #
# Runtime options that are NOT part of Config (kept on the env contract).
# --------------------------------------------------------------------------- #
@dataclass
class Options:
    backfill_start: str
    backfill_end: str
    force_backfill: bool
    email_test_mode: bool
    debug: bool
    skip_host_check: bool
    reorder_hour: int
    reorder_min: int
    dedupe_hour: int
    dedupe_min: int
    run_mode: str = "live"
    sweep_hour: int = 10
    sweep_min: int = 5
    sweep_catchup_force: bool = False
    recover_from: str = ""
    recover_to: str = ""
    recover_max_days: int = 30
    recover_canary: bool = False
    reorder_apply: bool = False
    allow_full_replace: bool = False
    reorder_max_moves: int = 200
    retry_max: int = DEFAULT_RETRY_MAX
    mb_assist: bool = True


def options_from_env(env) -> Options:
    return Options(
        backfill_start=env.get("BACKFILL_START_DATE", "2025-01-01") or "2025-01-01",
        backfill_end=env.get("BACKFILL_END_DATE", "") or "",
        force_backfill=env.get("FORCE_BACKFILL_ONCE") == "1",
        email_test_mode=env.get("EMAIL_TEST_MODE", "0") == "1",
        debug=env.get("JR_DEBUG") == "1",
        skip_host_check=env.get("JR_SKIP_HOST_CHECK") == "1",
        reorder_hour=int(env.get("REORDER_AFTER_HOUR_PT", "10") or "10"),
        reorder_min=int(env.get("REORDER_AFTER_MIN_PT", "20") or "20"),
        dedupe_hour=int(env.get("DEDUPE_AFTER_HOUR_PT", "10") or "10"),
        dedupe_min=int(env.get("DEDUPE_AFTER_MIN_PT", "25") or "25"),
        run_mode=(env.get("RUN_MODE", "live") or "live").strip().lower(),
        sweep_hour=int(env.get("SWEEP_AFTER_HOUR_PT", "10") or "10"),
        sweep_min=int(env.get("SWEEP_AFTER_MIN_PT", "5") or "5"),
        sweep_catchup_force=env.get("SWEEP_CATCHUP") == "1",
        recover_from=(env.get("RECOVER_FROM", "") or "").strip(),
        recover_to=(env.get("RECOVER_TO", "") or "").strip(),
        recover_max_days=int(env.get("RECOVER_MAX_DAYS", "30") or "30"),
        recover_canary=env.get("RECOVER_CANARY") == "1",
        reorder_apply=(env.get("REORDER_APPLY", "0") or "0") == "1",
        allow_full_replace=(env.get("ALLOW_FULL_REPLACE", "0") or "0") == "1",
        reorder_max_moves=int(env.get("REORDER_MAX_MOVES", "200") or "200"),
        retry_max=int(env.get("RETRY_MAX", str(DEFAULT_RETRY_MAX)) or DEFAULT_RETRY_MAX),
        mb_assist=(env.get("MB_ASSIST", "1") or "1") != "0",
    )


# --------------------------------------------------------------------------- #
# Small local ports of the original single-file helpers.
# --------------------------------------------------------------------------- #
def ensure_dirs():
    for p in [FEED_PATH, SEEN_PATH, LOG_NOT_FOUND]:
        parent = os.path.dirname(p)
        if parent:
            os.makedirs(parent, exist_ok=True)
    os.makedirs(DAILY_DIR, exist_ok=True)


def load_seen():
    if os.path.exists(SEEN_PATH):
        try:
            with open(SEEN_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                data.setdefault("keys", [])
                data.setdefault("flags", {})
                return data
        except Exception:
            pass
    return {"keys": [], "flags": {}}


def save_seen(seen):
    atomic_write_json(SEEN_PATH, seen, indent=2)


def log_not_found(artist, song, reason, *, now_pt=None):
    new = not os.path.exists(LOG_NOT_FOUND)
    with open(LOG_NOT_FOUND, "a", encoding="utf-8", newline="") as f:
        w = csv.writer(f, lineterminator="\n")
        if new:
            w.writerow(["timestamp_pt", "artist", "song", "reason"])
        ts = (now_pt or datetime.now(PT)).isoformat()
        w.writerow([ts, artist, song, reason])


NEAR_MISS_HEADER = ["timestamp", "artist", "song", "candidate", "spotify_id", "reason"]


def log_near_miss(artist, song, candidate, spotify_id, reason, *, now_pt=None):
    path = NEAR_MISSES_PATH
    new = not os.path.exists(path)
    with open(path, "a", encoding="utf-8", newline="") as f:
        w = csv.writer(f, lineterminator="\n")
        if new:
            w.writerow(NEAR_MISS_HEADER)
        ts = (now_pt or datetime.now(PT)).isoformat()
        w.writerow([ts, artist, song, candidate, spotify_id or "", reason])


def daily_csv_path(day_pt: date) -> str:
    return os.path.join(DAILY_DIR, f"{day_pt.isoformat()}.csv")


def daily_log_append(day_pt, artist, song, track_url, track_id, *, now_pt=None):
    path = daily_csv_path(day_pt)
    new_file = not os.path.exists(path)
    with open(path, "a", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        if new_file:
            w.writerow(["time_pt", "artist", "song", "spotify_url", "spotify_id"])
        stamp = (now_pt or datetime.now(PT)).strftime("%H:%M:%S")
        w.writerow([stamp, artist, song, track_url, track_id])


def read_daily_rows(day_pt: date):
    path = daily_csv_path(day_pt)
    if not os.path.exists(path):
        return []
    with open(path, "r", encoding="utf-8") as f:
        return list(csv.DictReader(f))


# --------------------------------------------------------------------------- #
# Add-time dedupe membership.
# --------------------------------------------------------------------------- #
def build_membership(items):
    """Return (ids, isrcs, safe_keys) sets for add-time dedupe.

    safe_keys = (normalize_title(artist), normalize_title(name)) — the same
    "safe near-dupe" key kexp.dedupe uses, so an add that would create a safe
    duplicate is skipped before it is ever written.
    """
    ids = set()
    isrcs = set()
    safe_keys = set()
    for it in items:
        tid = it.get("id")
        isrc = it.get("isrc")
        if tid:
            ids.add(tid)
        if isrc:
            isrcs.add(isrc)
        safe_keys.add((normalize_title(it.get("artist", "")),
                       normalize_title(it.get("name", ""))))
    return ids, isrcs, safe_keys


# --------------------------------------------------------------------------- #
# Dedupe (uri-based DELETE + kept-copy re-add, snapshot-guarded, backup-first).
# --------------------------------------------------------------------------- #
def _positions_to_uri_removals(items, positions):
    """Convert flat playlist positions into per-uri removal descriptors.

    Spotify's DELETE removes ALL occurrences of a supplied uri (per-uri
    `positions` are no longer honored), so we describe each removed uri by how
    many copies it has (`total_count`) and how many to drop (`remove_count`).
    `SpotifyClient.remove_duplicate_uris` deletes the uri then re-adds
    `total_count - remove_count` kept copies. Returns
    ``[{"uri", "remove_count", "total_count"}, ...]``.
    """
    pos_to_uri = {it["position"]: it["uri"] for it in items}
    total_by_uri = {}
    for it in items:
        total_by_uri[it["uri"]] = total_by_uri.get(it["uri"], 0) + 1
    remove_by_uri = {}
    order = []
    for pos in positions:
        uri = pos_to_uri.get(pos)
        if uri is None:
            continue
        if uri not in remove_by_uri:
            remove_by_uri[uri] = 0
            order.append(uri)
        remove_by_uri[uri] += 1
    return [
        {"uri": uri, "remove_count": remove_by_uri[uri],
         "total_count": total_by_uri.get(uri, remove_by_uri[uri])}
        for uri in order
    ]


def run_dedupe(client, token, playlist_id, backup_dir, *, now_str, dry_run):
    """Fetch -> classify -> (live) backup + snapshot-guarded uri-based DELETE.

    Returns (removed_count, report). In dry_run performs NO mutating client call
    and writes NO backup, but still returns what WOULD be removed + the
    version-distinct near-dupe report for operator review.
    """
    fetch = getattr(client, "fetch_playlist_cached", None) or client.fetch_playlist
    snapshot_id, items = fetch(token)
    plan = classify(items)
    removed = len(plan.remove_positions)

    if plan.remove_positions and not dry_run:
        # Back up the exact snapshot we are about to mutate BEFORE deleting.
        backup_mod.write_backup(
            backup_dir, snapshot_id, [it["uri"] for it in items], now_str=now_str
        )
        removals = _positions_to_uri_removals(items, plan.remove_positions)
        client.remove_duplicate_uris(token, snapshot_id, removals)

    return removed, plan.report


# --------------------------------------------------------------------------- #
# Reorder: a REPAIR, not a daily rewrite. Report-only unless explicitly applied.
# Applied via in-place moves (range_start/insert_before/range_length); the old
# full PUT-replace is only reachable with ALLOW_FULL_REPLACE=1.
# --------------------------------------------------------------------------- #
def _has_position_gaps(items):
    """True if skipped (null) rows make physical positions differ from indices."""
    return any(it.get("position") not in (None, i) for i, it in enumerate(items))


def _restore_via_moves(client, token, backup_uris):
    """Put the playlist back to `backup_uris` using in-place moves.

    Raises if the live playlist is not a permutation of the backup, has skipped
    (null) rows, or on any API error; the caller turns that into the critical alert.
    """
    snap, actual_items = client.fetch_playlist(token)
    if _has_position_gaps(actual_items):
        raise RuntimeError("playlist has skipped (null) rows: logical move indices "
                           "do not match physical positions; cannot restore by moves")
    actual = [it["uri"] for it in actual_items]
    if sorted(actual) != sorted(backup_uris):
        raise RuntimeError(
            f"playlist ({len(actual)} items) is not a permutation of the backup "
            f"({len(backup_uris)} items); cannot restore by moves")
    for m in ordering.plan_moves(actual, backup_uris):
        snap = client.move_items(token, m["range_start"], m["insert_before"],
                                 m["range_length"], snap)


def run_reorder(client, config, token, backup_dir, *, now_str, dry_run, resolver,
                apply=False, allow_full_replace=False, max_moves=200):
    """Detect drift from release-date order; optionally repair it in place.

    Returns (changed, reason). Report-only (changed=False, "[report-only] ...")
    when dry_run, when `apply` is False (the default), or when the plan needs
    more than `max_moves` moves. When applied: backup, move_items chain,
    verify the exact uri order, and auto-restore (via moves) on any failure.
    """
    snapshot_id, items = client.fetch_playlist_cached(token)
    if not items:
        return False, "No items"

    # Stable sort: duplicates are kept (removing them is dedupe's job).
    infos = {id(it): resolver.info_for(it) for it in items}
    desired_items = sorted(items, key=lambda it: ordering.sort_key(it, infos[id(it)]))
    current_uris = [it["uri"] for it in items]
    desired_uris = [it["uri"] for it in desired_items]

    # Report (never fix) items ordered only by their Spotify edition date.
    note = ""
    if getattr(resolver, "mode", None) == "original":
        prov = [it for it in items if infos[id(it)].get("source") == "spotify_album"]
        if prov:
            for it in prov[:20]:
                print(f"[reorder] provisional date: {it.get('artist')} — {it.get('name')} "
                      f"({it.get('album_release_date')})", file=sys.stderr)
            note = (f"; {len(prov)} item(s) provisionally ordered by Spotify album date "
                    "(no original-date record)")

    if desired_uris == current_uris:
        return False, "In order" + note

    moves = ordering.plan_moves(current_uris, desired_uris)
    out_of_place = sum(1 for a, b in zip(current_uris, desired_uris) if a != b)
    drift = f"{out_of_place} item(s) out of place, {len(moves)} move(s) needed"

    if dry_run:
        return False, f"[report-only] dry-run; {drift}" + note
    if not apply:
        return False, f"[report-only] {drift}; set REORDER_APPLY=1 to repair" + note
    # Full replace rewrites added_at: only a last resort when moves exceed the cap.
    full_replace = bool(allow_full_replace) and len(moves) > max_moves
    if len(moves) > max_moves and not full_replace:
        return False, (f"[report-only] {drift}; exceeds REORDER_MAX_MOVES={max_moves}, "
                       "not applied (raise REORDER_MAX_MOVES or set ALLOW_FULL_REPLACE=1)"
                       + note)
    if not full_replace and _has_position_gaps(items):
        # plan_moves indexes visible rows; Spotify moves by physical position.
        return False, (f"[report-only] {drift}; playlist has skipped (null) rows, "
                       "so move positions would be wrong; not applied" + note)

    backup_path =backup_mod.write_backup(backup_dir, snapshot_id, current_uris, now_str=now_str)
    if full_replace:
        print("[reorder] ALLOW_FULL_REPLACE=1: using full replace (last resort)",
              file=sys.stderr)

    try:
        if full_replace:
            client.replace_with_verify(token, desired_uris, set(desired_uris))
        else:
            snap = snapshot_id
            for m in moves:
                snap = client.move_items(token, m["range_start"], m["insert_before"],
                                         m["range_length"], snap)
        _s, after = client.fetch_playlist(token)
        actual_uris = [it["uri"] for it in after]
        if actual_uris != desired_uris:
            raise PlaylistVerifyError(
                f"post-reorder verify failed: order differs from desired "
                f"({len(actual_uris)} items vs {len(desired_uris)})")
    except Exception as e:  # noqa: BLE001 - any failure mid-way must trigger restore
        try:
            if full_replace:
                client.reorder(token, current_uris)
            else:
                _restore_via_moves(client, token, current_uris)
            _s2, restored = client.fetch_playlist(token)
            if [it["uri"] for it in restored] != current_uris:
                raise RuntimeError("restore verify failed: order differs from backup")
        except Exception as restore_err:  # noqa: BLE001
            # CRITICAL: the write failed AND we couldn't put the playlist back. Do
            # NOT claim a restore happened -- the playlist may now be inconsistent.
            print(f"[reorder] restore FAILED after verify error: {restore_err}",
                  file=sys.stderr)
            alerting.send_failure_email(
                config,
                subject=f"{config.mail_subject_prefix} — REORDER VERIFY FAILED AND RESTORE FAILED",
                body=(f"CRITICAL: playlist reorder verification failed AND the "
                      f"restore-from-backup ALSO failed — the playlist may be "
                      f"inconsistent. Restore it manually from the backup at "
                      f"{backup_path}.\n\nVerify error: {e}\n"
                      f"Restore error: {restore_err}"),
            )
            backup_mod.prune(backup_dir, keep=30)
            return False, f"Verify failed AND restore FAILED; backup at {backup_path} ({e})" + note
        alerting.send_failure_email(
            config,
            subject=f"{config.mail_subject_prefix} — REORDER VERIFY FAILED (restored)",
            body=(f"Playlist reorder verification failed and the playlist was "
                  f"restored from backup.\n\n{e}"),
        )
        backup_mod.prune(backup_dir, keep=30)
        return False, f"Verify failed; restored ({e})" + note

    backup_mod.prune(backup_dir, keep=30)
    how = "full replace" if full_replace else f"{len(moves)} move(s)"
    return True, f"Reordered {out_of_place} out-of-place item(s) via {how} ({drift})" + note


# --------------------------------------------------------------------------- #
# Add path (live + backfill) with add-time dedupe.
# --------------------------------------------------------------------------- #
def _make_search_fn(session, token, sleep=time.sleep):
    headers = {"Authorization": f"Bearer {token}"}

    def search_fn(query, params):
        p = {"q": query, **params}
        r = request_json(session, "get", SPOTIFY_SEARCH_URL, expect=200,
                         sleep=sleep, headers=headers, params=p, timeout=20)
        return ((r.json().get("tracks") or {}).get("items")) or []

    return search_fn


@dataclass(frozen=True)
class Sinks:
    feed: bool
    daily_csv: bool
    not_found_log: bool
    persist: bool   # may write seen.json / ledger / flags


LIVE_SINKS = Sinks(True, True, True, True)
CATCHUP_SINKS = Sinks(False, False, True, True)
RECOVERY_SINKS = Sinks(False, False, True, True)
RECOVERY_DRY_SINKS = Sinks(False, False, False, False)
RETRY_SINKS = Sinks(False, False, False, True)


@dataclass
class WindowResult:
    examined: int = 0
    errors: int = 0
    not_found: int = 0
    skipped_present: int = 0
    near_misses: int = 0
    candidates: list = field(default_factory=list)


class PlaylistState:
    """In-memory view of the target playlist (one prefetch per run)."""

    def __init__(self, snapshot_id=None, items=None):
        self.snapshot_id = snapshot_id
        self.items = list(items or [])
        self.resolver = None


def _log_nf(sinks, artist, song, reason, now_pt):
    if sinks.not_found_log:
        log_not_found(artist, song, reason, now_pt=now_pt)


def _match_play(search_fn, assist, artist, song, recording_id):
    """Run matching v2 for one play -> MatchResult (search errors propagate)."""
    return search_match(search_fn, artist, song, assist=assist,
                        recording_id=recording_id)


def _track_view(tr, artist, song):
    """(id, isrc, name, artist-string, safe_key) of a Spotify track object."""
    tid = tr.get("id")
    isrc = (tr.get("external_ids") or {}).get("isrc")
    tname = tr.get("name") or song
    tartist = ", ".join(a.get("name", "") for a in (tr.get("artists") or [])) or artist
    safe_key = (normalize_title(tartist), normalize_title(tname))
    return tid, isrc, tname, tartist, safe_key


def _already_present(tr, artist, song, membership):
    ids, isrcs, safe_keys = membership
    tid, isrc, _tname, _tartist, safe_key = _track_view(tr, artist, song)
    return bool((tid and tid in ids) or (isrc and isrc in isrcs)
                or (safe_key in safe_keys))


def _remember_in_membership(tr, artist, song, membership):
    ids, isrcs, safe_keys = membership
    tid, isrc, _tname, _tartist, safe_key = _track_view(tr, artist, song)
    if tid:
        ids.add(tid)
    if isrc:
        isrcs.add(isrc)
    safe_keys.add(safe_key)


def _candidate_from_track(tr, p_like, artist, song, added_via, seen_key, now_pt):
    """Build the commit_adds candidate dict for Spotify track `tr`.

    `p_like` is a KEXP play (or any dict with `airdate` and the optional KEXP
    ids): its airdate is the first-aired time, the rest feeds `kexp`.
    """
    tid, isrc, tname, tartist, _safe = _track_view(tr, artist, song)
    track_url = (tr.get("external_urls") or {}).get("spotify", "")
    try:
        pub_iso = datetime.fromisoformat(p_like["airdate"]).isoformat()
    except Exception:
        pub_iso = now_pt.isoformat()

    album = tr.get("album") or {}
    return {
        "uri": tr.get("uri"),
        "id": tid,
        "isrc": isrc,
        "name": tname,
        "artist": tartist,
        "album_release_date": album.get("release_date") or "",
        "album_release_date_precision": album.get("release_date_precision"),
        "album_name": album.get("name") or "",
        "album_type": album.get("album_type") or "",
        "seen_key": seen_key,
        "display_artist": artist,
        "display_song": song,
        "track_url": track_url,
        "first_aired_at": pub_iso,
        "kexp": {
            "track_id": p_like.get("track_id"),
            "recording_id": p_like.get("recording_id"),
            "release_group_id": p_like.get("release_group_id"),
            "release_date": p_like.get("release_date"),
            "song": p_like.get("song"),
            "album": p_like.get("album"),
            "is_live": p_like.get("is_live"),
            "artist_ids": p_like.get("artist_ids"),
        },
        "added_via": added_via,
    }


def _near_miss_candidate_str(tr, artist, song):
    _tid, _isrc, tname, tartist, _safe = _track_view(tr, artist, song)
    return f"{tartist} — {tname}"


def process_window(kx, session, token, config, start_pt, end_pt, seen_keys,
                   membership, *, dry_run, opts, now_pt, sinks=LIVE_SINKS,
                   added_via="live", assist=None):
    """Process one KEXP window: match -> add-time-dedupe -> candidates.

    Nothing is POSTed and no feed/CSV is written here; the returned
    `WindowResult.candidates` are committed by `commit_adds`. Keys for
    not-found / already-present plays are added to `seen_keys` immediately;
    candidate keys are committed only after the add succeeds.

    `membership` is the (ids, isrcs, safe_keys) tuple; it is mutated in place so
    later plays/windows in the same run also skip just-produced candidates.
    If the window raises (e.g. the retry-queue save fails) those speculative
    additions are rolled back: its candidates will never be committed, so a
    later window must not treat their tracks as already in the playlist.
    """
    before = tuple(set(x) for x in membership)
    try:
        return _process_window(kx, session, token, config, start_pt, end_pt, seen_keys,
                               membership, dry_run=dry_run, opts=opts, now_pt=now_pt,
                               sinks=sinks, added_via=added_via, assist=assist)
    except BaseException:
        for live, saved in zip(membership, before):
            live.clear()
            live.update(saved)
        raise


def _process_window(kx, session, token, config, start_pt, end_pt, seen_keys,
                    membership, *, dry_run, opts, now_pt, sinks, added_via, assist):
    plays = kx.fetch_plays(start_pt.isoformat(), end_pt.isoformat())

    search_fn = _make_search_fn(session, token)
    res = WindowResult()

    # Unmatched / doubtful plays join the standing retry queue (one load + one
    # save per window). Loaded BEFORE anything is logged so a first-run seed
    # from not_found.csv cannot swallow this window's own rows as "historic".
    track_queue = bool(sinks.not_found_log and not dry_run)
    queue = (RetryQueue.load(RETRY_QUEUE_PATH, not_found_path=LOG_NOT_FOUND,
                             now=now_pt) if track_queue else None)
    to_enqueue = []

    # A failed host lookup drops its play without a definitive answer: count it
    # as an error so the recovery/sweep checkpoint for this window stays open.
    failed_before = getattr(kx, "lookup_failures", 0)
    jplays = john_trackplays(kx, plays, skip_host_check=opts.skip_host_check)
    res.errors += getattr(kx, "lookup_failures", 0) - failed_before

    for p in jplays:
        artist = (p.get("artist") or "").strip()
        # The matcher, the logs and the retry queue get KEXP's ORIGINAL title:
        # "Song (Live)" must reach the version-aware matcher (and a later retry)
        # intact. The cleaned title is display-only (feed / daily CSV).
        raw_song = (p.get("song") or "").strip()
        song = clean_title(raw_song)

        key = play_key(p)
        if key in seen_keys:
            continue

        res.examined += 1
        try:
            m = _match_play(search_fn, assist, artist, raw_song, p.get("recording_id"))
        except requests.HTTPError as e:
            code = getattr(e.response, "status_code", "?")
            _log_nf(sinks, artist, raw_song, f"spotify_http_{code}", now_pt)
            res.errors += 1
            continue
        except Exception:
            _log_nf(sinks, artist, raw_song, "spotify_search_error", now_pt)
            res.errors += 1
            continue

        tr = m.get("track")
        confidence = m.get("confidence")

        if confidence == "review" and tr:
            # Possible match, NOT added: surface it for a human; the retry queue
            # re-checks it on its backoff schedule (or an owner override decides).
            # Logged and queued under the original title, so an owner override
            # written from near_misses.csv has the queue entry's key.
            if sinks.not_found_log:
                log_near_miss(artist, raw_song,
                              _near_miss_candidate_str(tr, artist, raw_song),
                              tr.get("id"), m.get("reason") or "", now_pt=now_pt)
            _log_nf(sinks, artist, raw_song, "near_miss", now_pt)
            seen_keys.add(key)
            res.near_misses += 1
            if track_queue:
                to_enqueue.append((p, artist, raw_song, "review",
                                   _best_candidate(tr, m, artist, raw_song)))
            continue

        if confidence != "high" or not tr:
            _log_nf(sinks, artist, raw_song, "not_found", now_pt)
            seen_keys.add(key)
            res.not_found += 1
            if track_queue:
                to_enqueue.append((p, artist, raw_song, "pending", None))
            continue

        # Add-time dedupe: skip anything already in the playlist.
        if _already_present(tr, artist, song, membership):
            _tid, _isrc, tname, tartist, _sk = _track_view(tr, artist, song)
            print(f"[add-dedupe] skip already-present: {tartist} — {tname}", file=sys.stderr)
            seen_keys.add(key)
            res.skipped_present += 1
            continue

        res.candidates.append(
            _candidate_from_track(tr, p, artist, song, added_via, key, now_pt))
        # Update membership so later plays in this run don't re-add.
        _remember_in_membership(tr, artist, song, membership)

    if track_queue and (to_enqueue or queue.seeded_now or queue.healed):
        rejected = {k for k, v in load_overrides(MATCH_OVERRIDES_PATH).items()
                    if isinstance(v, dict) and v.get("reject")} if to_enqueue else set()
        for p, artist, song, status, best in to_enqueue:
            if fold_key(artist, song) in rejected:
                continue
            queue.enqueue(artist, song, now=now_pt, airdate=p.get("airdate"),
                          recording_id=p.get("recording_id"), status=status,
                          best_candidate=best, source=added_via)
        queue.save(RETRY_QUEUE_PATH)

    return res


def _item_view(c):
    """The Spotify-side fields of a candidate, shaped like a playlist item."""
    return {
        "id": c.get("id"), "isrc": c.get("isrc"), "name": c.get("name"),
        "artist": c.get("artist"),
        "album_release_date": c.get("album_release_date"),
        "album_release_date_precision": c.get("album_release_date_precision"),
        "album_name": c.get("album_name"), "album_type": c.get("album_type"),
    }


def _resolve_candidate(resolver, c):
    c["release"] = resolver.resolve(_item_view(c), kexp=c.get("kexp"),
                                    first_aired_at=c.get("first_aired_at"))
    return c["release"]


def _state_keys(state, resolver):
    items = state.items if state is not None else []
    return [ordering.sort_key(it, resolver.info_for(it)) for it in items]


def _plan_for(state, resolver, cands):
    """Insertion ops for resolved `cands` against state.items (computed once)."""
    new = [(ordering.sort_key(c, c["release"]), c["uri"]) for c in cands]
    return ordering.plan_insertions(_state_keys(state, resolver), new)


def _physical_position(items, i):
    """Map logical index `i` (into state.items) to a physical playlist position.

    Null/empty rows are skipped when the playlist is read, but each item keeps
    its PHYSICAL `position`; Spotify's insert position is physical.
    """
    if i < len(items):
        pos = items[i].get("position")
        return i if pos is None else pos
    if not items:
        return 0
    last = items[-1].get("position")
    return (len(items) - 1 if last is None else last) + 1


def _insert_physical(items, i, new_items):
    """Insert `new_items` at logical `i`, keeping physical `position` fields right."""
    p = _physical_position(items, i)
    k = len(new_items)
    out = list(items)
    for j, it in enumerate(new_items):
        it["position"] = p + j
    out[i:i] = new_items
    for it in out[i + k:]:
        it["position"] = (it.get("position") if it.get("position") is not None else 0) + k
    return out


def _state_item(c):
    d = _item_view(c)
    d["uri"] = c["uri"]
    return d


def reconcile_pending(state_uris, seen_keys, *, config, now_pt, ledger_path=None,
                      allow_feed=True, allow_daily_csv=True):
    """Redo local outputs for journaled inserts that actually landed.

    Entries whose uri is in the live playlist get their ledger row, feed item,
    daily CSV row and seen key (each idempotently). Entries whose uri is absent
    never landed: dropped without outputs, so the play stays eligible for retry.
    Clears the journal; returns the number reconciled. With `allow_feed` /
    `allow_daily_csv` False (recovery), those outputs are not written and any
    entry still owing one is KEPT in the journal (flags intact) for the next
    live run.
    """
    entries = pending_mod.load(PENDING_PATH)
    if not entries:
        return 0
    ledger_path = ledger_path or ledger_mod.LEDGER_PATH
    present = set(state_uris)
    n = 0
    retained = []
    for c in entries:
        # `confirmed`: an earlier (recovery) reconcile saw it land, so its owed
        # outputs are completed even if the track was removed since.
        if c.get("uri") not in present and not c.get("confirmed"):
            continue
        sinks_d = c.get("sinks") or {}
        if ((sinks_d.get("feed") and not allow_feed)
                or (sinks_d.get("daily_csv") and not allow_daily_csv)):
            retained.append(dict(c, confirmed=True))
        e_now = datetime.fromisoformat(c["now"]) if c.get("now") else now_pt
        day = _parse_ymd(c["day"]) if c.get("day") else e_now.date()
        title = f'{c["display_artist"]} — {c["display_song"]}'
        ledger_mod.append(ledger_path, [ledger_mod.entry_from_candidate(c, e_now)])
        if allow_feed and sinks_d.get("feed") and not feed_mod.has_guid(FEED_PATH, c["id"] or title):
            feed_mod.append_item(FEED_PATH, title, c["track_url"], c["id"] or title,
                                 c["first_aired_at"], max_items=config.feed_max_items)
        if allow_daily_csv and sinks_d.get("daily_csv"):
            rows = read_daily_rows(day)
            if not any((r.get("spotify_id") == c["id"]) if c.get("id")
                       else (r.get("artist") == c["display_artist"]
                             and r.get("song") == c["display_song"]) for r in rows):
                daily_log_append(day, c["display_artist"], c["display_song"],
                                 c["track_url"], c["id"], now_pt=e_now)
        seen_keys.add(c["seen_key"])
        n += 1
    pending_mod.save(PENDING_PATH, retained)
    if n:
        print(f"[pending] reconciled local outputs for {n} inserted track(s)",
              file=sys.stderr)
    return n


def _reconcile_pending_and_save(state, config, now_pt, *, allow_feed=True,
                                allow_daily_csv=True):
    seen = load_seen()
    keys = set(seen.get("keys", []))
    if reconcile_pending([it["uri"] for it in state.items], keys,
                         config=config, now_pt=now_pt, allow_feed=allow_feed,
                         allow_daily_csv=allow_daily_csv) and keys != set(seen["keys"]):
        seen["keys"] = sorted(keys)
        save_seen(seen)


def commit_adds(session, token, config, state, candidates, seen_keys, *, dry_run,
                sinks, now_pt, ledger_path=None, resolver=None, skip_post=False):
    """The single place adds happen. Returns the number of candidates added.

    Sorted insertion: every candidate's release date is resolved, the insertion
    plan is computed ONCE against `state.items`, then ops are applied from the
    END of the playlist backwards (POST with `position`). After each op
    succeeds, its side effects (feed, daily CSV, ledger, seen key, in-memory
    playlist) are committed, so a failure on op k leaves ops <k committed and
    later candidates unseen for retry. `skip_post` is for callers that already
    inserted the uris themselves (recovery canary). With no `state` the playlist
    is treated as empty (production always passes state).
    """
    if not candidates:
        return 0
    ledger_path = ledger_path or ledger_mod.LEDGER_PATH
    resolver = ((state.resolver if state is not None else None) or resolver
                or ReleaseDateResolver(mode="spotify_album"))
    persist = sinks.persist and not dry_run
    client = None if (dry_run or skip_post) else SpotifyClient(session, config)
    today_pt = now_pt.date()

    def commit_group(group):
        entries = []
        for c in group:
            title = f'{c["display_artist"]} — {c["display_song"]}'
            if sinks.feed:
                feed_mod.append_item(FEED_PATH, title, c["track_url"], c["id"] or title,
                                     c["first_aired_at"], max_items=config.feed_max_items)
            if sinks.daily_csv:
                daily_log_append(today_pt, c["display_artist"], c["display_song"],
                                 c["track_url"], c["id"], now_pt=now_pt)
            if persist:
                entries.append(ledger_mod.entry_from_candidate(c, now_pt))
            seen_keys.add(c["seen_key"])
        if entries:
            ledger_mod.append(ledger_path, entries)

    for c in candidates:
        _resolve_candidate(resolver, c)
    with_uri = [c for c in candidates if c.get("uri")]
    by_uri = {}
    for c in with_uri:
        by_uri.setdefault(c["uri"], []).append(c)
    ops = _plan_for(state, resolver, with_uri)

    done = 0
    try:
        no_uri = [c for c in candidates if not c.get("uri")]
        if no_uri:
            commit_group(no_uri)
            done += len(no_uri)
        for op in ops:
            group = [by_uri[u].pop(0) for u in op["uris"]]
            journaled = persist and client is not None
            if journaled:
                # Journal BEFORE the POST; if this write fails the POST never happens.
                pending_mod.add(PENDING_PATH, [
                    dict(c, sinks={"feed": sinks.feed, "daily_csv": sinks.daily_csv},
                         day=today_pt.isoformat(), now=now_pt.isoformat())
                    for c in group])
            if client is not None:
                snap = client.insert_items(
                    token, op["uris"],
                    _physical_position(state.items if state is not None else [],
                                       op["position"]))
                if state is not None and snap:
                    state.snapshot_id = snap
            commit_group(group)
            if journaled:
                pending_mod.remove_uris(PENDING_PATH, [c["uri"] for c in group])
            done += len(group)
            if state is not None:
                state.items = _insert_physical(
                    state.items, op["position"], [_state_item(c) for c in group])
    finally:
        if persist:
            if resolver.new_anomalies:
                release_dates.record_anomalies(ANOMALIES_PATH, resolver.new_anomalies)
            del resolver.new_anomalies[:]
    return done


# --------------------------------------------------------------------------- #
# Backfill (one-time, weekdays 7-10am PT, oldest -> newest).
# --------------------------------------------------------------------------- #
def _parse_ymd(s) -> date:
    return datetime.strptime(s, "%Y-%m-%d").date()


def _iter_weekdays(start_d, end_d):
    d = start_d
    while d <= end_d:
        if d.weekday() < 5:
            yield d
        d = d + timedelta(days=1)


def run_backfill_if_needed(kx, session, token, config, seen, membership, *,
                           opts, now_pt, dry_run, state=None, assist=None):
    done = seen.get("flags", {}).get("backfill_done_range", False)
    if done and not opts.force_backfill:
        return (0, 0), False

    today_pt = now_pt.date()
    start_d = _parse_ymd(opts.backfill_start or "2025-01-01")
    end_d = _parse_ymd(opts.backfill_end) if opts.backfill_end else today_pt
    if end_d > today_pt:
        end_d = today_pt

    seen_keys = set(seen.get("keys", []))
    total_feed = total_sp = 0
    try:
        for d in _iter_weekdays(start_d, end_d):
            start_pt, end_pt = show_window(d)
            res = process_window(kx, session, token, config, start_pt, end_pt,
                                 seen_keys, membership, dry_run=dry_run,
                                 opts=opts, now_pt=now_pt, assist=assist)
            n = commit_adds(session, token, config, state, res.candidates, seen_keys,
                            dry_run=dry_run, sinks=LIVE_SINKS, now_pt=now_pt)
            total_feed += n
            total_sp += sum(1 for c in res.candidates if c.get("uri"))
    except BaseException:
        # Partially committed insertions must stay seen so a retry cannot re-add.
        if not dry_run and seen.get("keys") != sorted(seen_keys):
            seen["keys"] = sorted(seen_keys)
            save_seen(seen)
        raise

    if seen.get("keys") != sorted(seen_keys):
        seen["keys"] = sorted(seen_keys)
    seen.setdefault("flags", {})["backfill_done_range"] = True
    seen["flags"]["backfill_last_start"] = opts.backfill_start
    seen["flags"]["backfill_last_end"] = opts.backfill_end or today_pt.isoformat()
    save_seen(seen)
    return (total_feed, total_sp), True


def run_live(kx, session, token, config, seen, membership, *, opts, now_pt, dry_run,
             state=None, assist=None):
    end_pt = now_pt
    start_pt = now_pt - timedelta(minutes=ROLLING_WINDOW_MINUTES)
    seen_keys = set(seen.get("keys", []))
    res = process_window(kx, session, token, config, start_pt, end_pt,
                         seen_keys, membership, dry_run=dry_run,
                         opts=opts, now_pt=now_pt, assist=assist)
    try:
        n = commit_adds(session, token, config, state, res.candidates, seen_keys,
                        dry_run=dry_run, sinks=LIVE_SINKS, now_pt=now_pt)
    finally:
        # Also on a mid-plan failure: earlier ops were committed and must stay seen.
        if seen.get("keys") != sorted(seen_keys):
            seen["keys"] = sorted(seen_keys)
            save_seen(seen)
    return n, sum(1 for c in res.candidates if c.get("uri"))


# --------------------------------------------------------------------------- #
# Sweep: full-show-window pass after the show, plus Monday catch-up + audit.
# --------------------------------------------------------------------------- #
def _sweep_window(kx, session, token, config, state, membership, seen, day, *,
                  opts, now_pt, dry_run, sinks, summary, assist=None):
    """One sweep window. KEXP failures are counted and skipped (keys unmarked)."""
    start_pt, end_pt = show_window(day)
    seen_keys = set(seen.get("keys", []))
    try:
        res = process_window(kx, session, token, config, start_pt, end_pt,
                             seen_keys, membership, dry_run=dry_run, opts=opts,
                             now_pt=now_pt, sinks=sinks, added_via="sweep",
                             assist=assist)
    except Exception as e:  # noqa: BLE001 - KEXP failure after request_json retries
        print(f"[sweep] KEXP failure for {day}: {e}", file=sys.stderr)
        summary["failures"] += 1
        return
    summary["windows"] += 1
    summary["search_errors"] = summary.get("search_errors", 0) + res.errors
    summary["near_misses"] = summary.get("near_misses", 0) + res.near_misses
    try:
        summary["added"] += commit_adds(session, token, config, state, res.candidates,
                                        seen_keys, dry_run=dry_run, sinks=sinks,
                                        now_pt=now_pt)
    finally:
        seen["keys"] = sorted(seen_keys)
        save_seen(seen)


def maybe_sweep(kx, session, token, config, state, membership, *, now_pt, opts,
                dry_run, force=False, assist=None):
    today = now_pt.date()
    flag = f"sweep_done_{today.isoformat()}"
    seen = load_seen()
    if not force:
        ok, why = _gate_ok(now_pt, opts.sweep_hour, opts.sweep_min)
        if not ok:
            return {"ran": False, "reason": why}
        if seen.get("flags", {}).get(flag):
            return {"ran": False, "reason": "Already swept today"}

    summary = {"ran": True, "windows": 0, "failures": 0, "added": 0,
               "search_errors": 0, "near_misses": 0, "catchup": False,
               "audit": None}
    _sweep_window(kx, session, token, config, state, membership, seen, today,
                  opts=opts, now_pt=now_pt, dry_run=dry_run, sinks=LIVE_SINKS,
                  summary=summary, assist=assist)

    catchup_flag = f"catchup_done_{today.isoformat()}"
    if now_pt.weekday() == 0 or (force and opts.sweep_catchup_force):
        summary["catchup"] = True
        before = summary["failures"]
        before_errors = summary["search_errors"]
        for d in _iter_weekdays(today - timedelta(days=7), today - timedelta(days=1)):
            _sweep_window(kx, session, token, config, state, membership, seen, d,
                          opts=opts, now_pt=now_pt, dry_run=dry_run,
                          sinks=CATCHUP_SINKS, summary=summary, assist=assist)
        if (not dry_run and summary["failures"] == before
                and summary["search_errors"] == before_errors):
            seen.setdefault("flags", {})[catchup_flag] = True
            save_seen(seen)

    summary["audit"] = audit_mod.run_coverage_audit(
        kx, config, previous_weekday(today), set(seen.get("keys", [])),
        skip_host_check=opts.skip_host_check)

    # A forced (early) sweep cannot see later plays: only mark the day done
    # when the scheduled gate has also been reached.
    gate_passed, _why = _gate_ok(now_pt, opts.sweep_hour, opts.sweep_min)
    if (not dry_run and gate_passed and summary["failures"] == 0
            and summary["search_errors"] == 0):
        seen.setdefault("flags", {})[flag] = True
        save_seen(seen)
    return summary


# --------------------------------------------------------------------------- #
# Recovery: replay past show days oldest-first, feed-silent, resumable.
# --------------------------------------------------------------------------- #
def _write_recovery_plan(plan):
    atomic_write_json(RECOVERY_PLAN_PATH, plan, indent=2)


def _canary_insert(session, token, config, state, resolver, cands, seen_keys, *,
                   sinks, now_pt):
    """Insert exactly ONE candidate at a verified non-append position.

    Appending would pass even if Spotify ignored `position`, so only a candidate
    planned before an existing item is eligible. Returns the committed candidate,
    or None when none is insertable ("unverifiable": nothing was posted). On a
    position mismatch it alerts and raises (nothing is committed locally).
    """
    picked = None
    for cand in cands:
        _resolve_candidate(resolver, cand)
        pos = _plan_for(state, resolver, [cand])[0]["position"]
        if pos < len(state.items):
            picked = (cand, pos)
            break
    if picked is None:
        return None
    c, p = picked
    c_sinks = sinks(c) if callable(sinks) else sinks
    old = [it["uri"] for it in state.items]
    expected = old[:p] + [c["uri"]] + old[p:]
    if c_sinks.persist:
        # Journal BEFORE the POST (like commit_adds): if the insert lands but the
        # verification read fails or the position is wrong, the next run's
        # reconcile_pending still owes this track its ledger/feed/CSV outputs.
        pending_mod.add(PENDING_PATH, [
            dict(c, sinks={"feed": c_sinks.feed, "daily_csv": c_sinks.daily_csv},
                 day=now_pt.date().isoformat(), now=now_pt.isoformat())])
    sp_client = SpotifyClient(session, config)
    snap = sp_client.insert_items(
        token, [c["uri"]], _physical_position(state.items, p))
    if snap:
        state.snapshot_id = snap
    _snap, fresh = sp_client.fetch_playlist(token)
    if [it.get("uri") for it in fresh] != expected:
        msg = (f"canary failed: {c['uri']} ({c['display_artist']} — "
               f"{c['display_song']}) is not at the intended position {p} "
               f"(of {len(old)} items) after insertion")
        try:
            alerting.send_failure_email(
                config,
                subject=f"{config.mail_subject_prefix} — RECOVERY CANARY FAILED",
                body=msg)
        except Exception as alert_err:  # noqa: BLE001
            print(f"[alert] canary email failed: {alert_err}", file=sys.stderr)
        raise RuntimeError(msg)
    # `sinks` may be a per-candidate chooser (the retry pass mixes live/historic).
    commit_adds(session, token, config, state, [c], seen_keys,
                dry_run=False, sinks=c_sinks, now_pt=now_pt, skip_post=True)
    if c_sinks.persist:
        pending_mod.remove_uris(PENDING_PATH, [c["uri"]])
    return c


def _dry_plan_fields(state, resolver, dry_keys, c):
    """Dry-run plan fields for candidate `c` against the (unchanged) playlist."""
    rel = _resolve_candidate(resolver, c)
    ops = ordering.plan_insertions(dry_keys, [(ordering.sort_key(c, rel), c["uri"])])
    return {
        "release_date": rel.get("date"),
        "release_date_source": rel.get("source"),
        "version": rel.get("version"),
        "planned_position": _physical_position(
            state.items if state is not None else [], ops[0]["position"]),
    }


def run_recovery(kx, session, token, config, seen, state, membership, *, opts,
                 now_pt, dry_run, assist=None):
    from_d = _parse_ymd(opts.recover_from)
    to_d = _parse_ymd(opts.recover_to) if opts.recover_to else previous_weekday(now_pt.date())
    flags = seen.setdefault("flags", {})
    todo_all = [d for d in _iter_weekdays(from_d, to_d)
                if not flags.get(f"recover_done_{d.isoformat()}")]
    max_days = max(0, opts.recover_max_days)
    days = todo_all[:max_days]

    sinks = RECOVERY_DRY_SINKS if dry_run else RECOVERY_SINKS
    canary = opts.recover_canary and not dry_run
    seen_keys = set(seen.get("keys", []))
    counts = {"plays_examined": 0, "new_songs": 0, "already_present": 0,
              "not_found": 0, "near_misses": 0, "search_errors": 0}
    per_month = {}
    songs = []
    processed = []

    resolver = (state.resolver if state is not None else None) \
        or ReleaseDateResolver(mode="spotify_album")
    dry_keys = []   # sort keys of the (unchanging) playlist, for dry-run planning
    if dry_run:
        dry_keys = _state_keys(state, resolver)

    def record(cands):
        for c in cands:
            entry = {
                "first_aired_at": c["first_aired_at"], "artist": c["display_artist"],
                "song": c["display_song"], "spotify_id": c["id"], "uri": c["uri"],
                "spotify_name": c["name"], "spotify_artist": c["artist"],
                "album_release_date": c["album_release_date"],
            }
            if dry_run and c.get("uri"):
                entry.update(_dry_plan_fields(state, resolver, dry_keys, c))
            songs.append(entry)
            month = (c["first_aired_at"] or "")[:7]
            per_month[month] = per_month.get(month, 0) + 1
            counts["new_songs"] += 1

    def build_plan():
        return {"generated_at": now_pt.isoformat(), "dry_run": dry_run,
                "from": from_d.isoformat(), "to": to_d.isoformat(),
                "max_days": opts.recover_max_days, "days_processed": processed,
                "days_remaining": len(todo_all) - len(processed), "counts": counts,
                "per_month": dict(sorted(per_month.items())), "songs": songs}

    failure = None
    canary_result = None
    for d in days:
        start_pt, end_pt = show_window(d)
        snap_membership = [set(m) for m in membership] if canary else None
        try:
            res = process_window(kx, session, token, config, start_pt, end_pt,
                                 seen_keys, membership, dry_run=dry_run, opts=opts,
                                 now_pt=now_pt, sinks=sinks, added_via="recovery",
                                 assist=assist)
        except Exception as e:  # noqa: BLE001 - stop; next run resumes at this day
            print(f"[recovery] KEXP failure on {d}: {e}", file=sys.stderr)
            failure = e
            break
        counts["plays_examined"] += res.examined
        counts["already_present"] += res.skipped_present
        counts["not_found"] += res.not_found
        counts["near_misses"] += res.near_misses
        counts["search_errors"] += res.errors

        cands = res.candidates
        if dry_run:
            record(cands)
            processed.append(d.isoformat())
            continue

        if canary and cands:
            c = _canary_insert(session, token, config, state, resolver, cands,
                               seen_keys, sinks=sinks, now_pt=now_pt)
            if c is None:
                # Nothing was posted: undo the membership process_window added
                # (in place; the sets are shared) so later days can still add them.
                for live, saved in zip(membership, snap_membership):
                    live.clear()
                    live.update(saved)
                continue   # nothing insertable here; day stays open
            record([c])
            seen["keys"] = sorted(seen_keys)
            save_seen(seen)
            print("canary OK")
            canary_result = "ok"
            break

        try:
            commit_adds(session, token, config, state, cands, seen_keys,
                        dry_run=False, sinks=sinks, now_pt=now_pt)
        except BaseException:
            # Earlier ops of the plan were committed: keep them seen (day stays open).
            seen["keys"] = sorted(seen_keys)
            save_seen(seen)
            raise
        record(cands)
        seen["keys"] = sorted(seen_keys)
        if res.errors > 0:
            # Search errors: keep progress, but the day stays open for a rerun.
            save_seen(seen)
            continue
        flags[f"recover_done_{d.isoformat()}"] = True
        save_seen(seen)
        processed.append(d.isoformat())

    plan = build_plan()
    if canary:
        if canary_result is None and failure is None:
            print("canary cannot verify positional insertion: no recovery candidate "
                  "is planned before an existing item; nothing was inserted")
            canary_result = "unverifiable"
        if canary_result is not None:
            plan["canary"] = canary_result
    _write_recovery_plan(plan)
    print(f"[recovery] {'DRY RUN ' if dry_run else ''}{from_d}..{to_d}: "
          f"days={len(processed)} remaining={plan['days_remaining']} counts={counts}")
    for month, n in plan["per_month"].items():
        print(f"[recovery]   {month}: {n} new song(s)")
    if failure is not None:
        raise failure
    return plan


# --------------------------------------------------------------------------- #
# Standing retry queue (data/retry_queue.json): nothing is ever dropped. A play
# leaves the queue only when it is matched AND inserted (or already present, or
# the owner rejects it in data/match_overrides.json).
# --------------------------------------------------------------------------- #
def _fetch_track(session, token, track_id):
    """GET /v1/tracks/{id} -> the Spotify track object (429/5xx retried by request_json)."""
    r = request_json(session, "get", SPOTIFY_TRACK_URL_TPL.format(track_id=track_id),
                     expect=200, headers={"Authorization": f"Bearer {token}"},
                     timeout=20)
    return r.json()


def _best_candidate(tr, m, artist, song):
    """The queue's `best_candidate` record for Spotify track `tr` / MatchResult `m`."""
    tid, _isrc, tname, tartist, _sk = _track_view(tr, artist, song)
    return {"spotify_id": tid, "uri": tr.get("uri"), "name": tname,
            "artist": tartist, "score": m.get("score"), "reason": m.get("reason")}


def _aired_today(first_aired_at, now_pt):
    """True when `first_aired_at` falls on today's PT date (unparseable -> today)."""
    try:
        d = datetime.fromisoformat(first_aired_at)
    except (TypeError, ValueError):
        return True
    if d.tzinfo is None:
        d = d.replace(tzinfo=PT)
    return d.astimezone(PT).date() == now_pt.astimezone(PT).date()


def _retry_is_live(c, now_pt):
    """Live feed rules only for a KNOWN airdate that is today. Entries seeded from
    the legacy not_found.csv carry the log time, not the airdate: feed-silent."""
    return bool(c.get("airdate_known")) and _aired_today(c.get("first_aired_at"), now_pt)


def _retry_sinks_for(now_pt):
    """Per-candidate sinks: known airdate today -> live feed rules, else feed-silent."""
    def pick(c):
        return LIVE_SINKS if _retry_is_live(c, now_pt) else RETRY_SINKS
    return pick


def _track_membership(tr, artist, song):
    """A one-track (ids, isrcs, safe_keys) membership tuple."""
    tid, isrc, _tname, _tartist, safe_key = _track_view(tr, artist, song)
    return ({tid} if tid else set(), {isrc} if isrc else set(), {safe_key})


def run_retry_pass(session, token, config, state, membership, *, now_pt, dry_run,
                   assist=None, retry_max=DEFAULT_RETRY_MAX, manual=False,
                   canary=False):
    """Re-match the due entries of the standing retry queue; returns a summary dict.

    Dry run: nothing on disk changes except (manual only) data/retry_plan.json,
    and the queue file is never written. Live: confirmed adds go through
    `commit_adds` (today's airdates with the normal feed rules, older ones
    feed-silent) and an entry is resolved ONLY when its insert POST succeeded.
    The queue is saved in a `finally`, so work done before a failure survives.
    """
    q = RetryQueue.load(RETRY_QUEUE_PATH, not_found_path=LOG_NOT_FOUND, now=now_pt)
    ov = load_overrides(MATCH_OVERRIDES_PATH)
    summary = {"processed": 0, "added": 0, "already_present": 0, "review": 0,
               "none": 0, "errors": 0, "rejected": 0}

    for key, v in ov.items():
        if isinstance(v, dict) and v.get("reject") and q.resolve(key) is not None:
            summary["rejected"] += 1

    include_historic = bool(manual or q.meta.get("historic_released"))
    accepts = {k: v["accept"] for k, v in ov.items() if isinstance(v, dict) and "accept" in v}
    batch = q.due(now_pt, limit=max(0, int(retry_max)),
                  include_historic=include_historic, force_keys=accepts)
    summary["processed"] = len(batch)

    resolver = (state.resolver if state is not None else None) \
        or ReleaseDateResolver(mode="spotify_album")
    dry_keys = _state_keys(state, resolver) if dry_run else []
    search_fn = _make_search_fn(session, token)
    do_canary = bool(canary and manual and not dry_run)
    canary_result = None
    records = []
    pairs = []          # insert candidates: {"rec", "entry", "cand", "layer", "bc", "mem"}
    dependents = []     # entries whose track is a planned insert of this pass
    seen_keys = set()   # throwaway: an entry is resolved only if its key lands here
    # Membership CONFIRMED at the start of the pass; `membership` itself also
    # grows with this pass's planned (not yet posted) inserts.
    confirmed = tuple(set(x) for x in membership)
    ok = False

    try:
        for e in batch:
            key, artist, song = e["key"], e["artist"], e["song"]
            rec = {"key": key, "artist": artist, "song": song,
                   "first_seen": e.get("first_seen"), "attempts": e.get("attempts"),
                   "status": None, "confidence": None, "score": None,
                   "reason": None, "candidate": None}
            records.append(rec)
            accept = (ov.get(key) or {}).get("accept")
            try:
                if accept:
                    m = {"track": _fetch_track(session, token, accept),
                         "confidence": "high", "score": 1.0,
                         "reason": "owner_accept", "layer": None}
                else:
                    m = _match_play(search_fn, assist, artist, song,
                                    e.get("recording_id"))
            except Exception as exc:  # noqa: BLE001 - entry kept, paused for a cooldown
                print(f"[retry] {artist} — {song}: {type(exc).__name__}: {exc}",
                      file=sys.stderr)
                rec["status"] = "error"
                rec["reason"] = f"{type(exc).__name__}: {exc}"
                summary["errors"] += 1
                if not dry_run:
                    # Attempts unchanged, but a persistent error must not take a
                    # retry slot every pass (an override honours it too until
                    # the owner changes it).
                    q.record_error(key, now=now_pt, override=accept or None)
                continue

            tr = m.get("track")
            confidence = m.get("confidence") if tr else "none"
            rec["confidence"] = confidence
            rec["score"] = m.get("score")
            rec["reason"] = m.get("reason")
            bc = _best_candidate(tr, m, artist, song) if tr else None
            if bc:
                rec["candidate"] = {k: bc[k] for k in ("spotify_id", "uri", "name", "artist")}
            layer = m.get("layer")

            if confidence == "high":
                if _already_present(tr, artist, song, confirmed):
                    q.resolve(key)
                    rec["status"] = "already_present"
                    summary["already_present"] += 1
                    continue
                if _already_present(tr, artist, song, membership):
                    # Same track as an insert planned earlier in THIS pass: it is
                    # resolved only once that insert is confirmed (see finally).
                    planned = next((p for p in pairs
                                    if _already_present(tr, artist, song, p["mem"])), None)
                    if planned is not None:
                        rec["status"] = "already_present" if dry_run else "pending"
                        dependents.append({"rec": rec, "entry": e, "of": planned,
                                           "layer": layer, "bc": bc})
                        continue
                    q.resolve(key)
                    rec["status"] = "already_present"
                    summary["already_present"] += 1
                    continue
                rid = e.get("recording_id")
                cand = _candidate_from_track(
                    tr, {"airdate": e.get("airdate") or e.get("first_seen"),
                         "recording_id": rid},
                    artist, song, "retry", "retry::" + key, now_pt)
                # keep the queued title: the version classifier reads kexp["song"]
                cand["kexp"] = {"recording_id": rid, "song": song} if rid else {"song": song}
                cand["airdate_known"] = bool(e.get("airdate")
                                             and e.get("source") != "not_found_csv")
                _remember_in_membership(tr, artist, song, membership)
                if dry_run:
                    rec["status"] = "would_add"
                    if cand.get("uri"):
                        rec.update(_dry_plan_fields(state, resolver, dry_keys, cand))
                else:
                    rec["status"] = "pending"
                pairs.append({"rec": rec, "entry": e, "cand": cand, "layer": layer,
                              "bc": bc, "mem": _track_membership(tr, artist, song)})
            elif confidence == "review":
                rec["status"] = "review"
                summary["review"] += 1
                if not dry_run:
                    prev_id = (e.get("best_candidate") or {}).get("spotify_id")
                    q.record_attempt(key, now=now_pt, status="review", layer=layer,
                                     best_candidate=bc)
                    if prev_id != bc["spotify_id"]:
                        log_near_miss(artist, song,
                                      _near_miss_candidate_str(tr, artist, song),
                                      bc["spotify_id"], m.get("reason") or "",
                                      now_pt=now_pt)
            else:
                rec["status"] = "none"
                summary["none"] += 1
                if not dry_run:
                    q.record_attempt(key, now=now_pt, status="pending", layer=layer)

        if pairs and not dry_run:
            cands = [p["cand"] for p in pairs]
            if do_canary:
                # The whole bounded batch is searched for a verifiable position;
                # still at most one POST.
                done = _canary_insert(session, token, config, state, resolver,
                                      cands, seen_keys,
                                      sinks=_retry_sinks_for(now_pt), now_pt=now_pt)
                canary_result = "ok" if done is not None else "unverifiable"
                if done is None:
                    print("canary cannot verify positional insertion: no retry "
                          "candidate is planned before an existing item; nothing "
                          "was inserted")
                else:
                    print("canary OK")
            else:
                today_c = [c for c in cands if _retry_is_live(c, now_pt)]
                older_c = [c for c in cands if not _retry_is_live(c, now_pt)]
                if today_c:
                    commit_adds(session, token, config, state, today_c, seen_keys,
                                dry_run=False, sinks=LIVE_SINKS, now_pt=now_pt)
                if older_c:
                    commit_adds(session, token, config, state, older_c, seen_keys,
                                dry_run=False, sinks=RETRY_SINKS, now_pt=now_pt)
        ok = True
    finally:
        if not dry_run:
            for p in pairs:
                if p["cand"]["seen_key"] in seen_keys:
                    q.resolve(p["entry"]["key"])        # the insert POST succeeded
                    p["rec"]["status"] = "added"
                    summary["added"] += 1
                else:
                    p["rec"]["status"] = "not_added"
                    if not ok:
                        # commit raised: back this entry off so one failing
                        # candidate cannot hog every tick; it stays in the queue.
                        q.record_attempt(p["entry"]["key"], now=now_pt,
                                         status="pending", layer=p["layer"],
                                         best_candidate=p["bc"])
            for d in dependents:
                if d["of"]["cand"]["seen_key"] in seen_keys:
                    q.resolve(d["entry"]["key"])        # its track's insert succeeded
                    d["rec"]["status"] = "already_present"
                    summary["already_present"] += 1
                else:
                    d["rec"]["status"] = "not_added"     # stays queued
                    if not ok:
                        q.record_attempt(d["entry"]["key"], now=now_pt,
                                         status="pending", layer=d["layer"],
                                         best_candidate=d["bc"])
            if ok and manual and not do_canary:
                q.meta["historic_released"] = True
            q.save(RETRY_QUEUE_PATH)
        summary["resolved"] = (summary["added"] + summary["already_present"]
                               + summary["rejected"])
        # Same eligibility as batch selection (forced accept overrides included);
        # entries resolved by this pass are already gone from `q`.
        summary["due_remaining"] = len(q.due(now_pt, limit=10 ** 9,
                                             include_historic=include_historic,
                                             force_keys=accepts))
        summary["queue"] = q.stats(now_pt)
        if do_canary:
            summary["canary"] = canary_result
        if manual:
            summary["entries"] = records
            plan = dict(summary, generated_at=now_pt.isoformat(), dry_run=dry_run,
                        retry_max=retry_max)
            try:
                atomic_write_json(RETRY_PLAN_PATH, plan, indent=2)
            except Exception as plan_err:  # noqa: BLE001
                print(f"[retry] could not write {RETRY_PLAN_PATH}: {plan_err}",
                      file=sys.stderr)

    print(f"[retry] {'DRY RUN ' if dry_run else ''}"
          f"{ {k: v for k, v in summary.items() if k != 'entries'} }")
    return summary


# --------------------------------------------------------------------------- #
# Daily summary email (time-gated, once per day).
# --------------------------------------------------------------------------- #
def _send_email(config, subject, body, smtp_factory=smtplib.SMTP):
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = config.mail_from
    msg["To"] = config.mail_to
    msg.set_content(body)
    with smtp_factory(config.smtp_host, config.smtp_port, timeout=30) as s:
        s.ehlo()
        # STARTTLS must succeed before login() or credentials go out in plaintext.
        s.starttls()
        s.ehlo()
        s.login(config.smtp_username, config.smtp_password)
        s.send_message(msg)


def _todays_anomalies(now_pt):
    """Release-date anomalies logged today (PT); a missing/odd file gives []."""
    out = []
    for e in ledger_mod.read(ANOMALIES_PATH):
        try:
            logged = datetime.fromisoformat(str(e.get("logged_at")))
            if logged.tzinfo is None:
                logged = logged.replace(tzinfo=timezone.utc)
            if logged.astimezone(PT).date() == now_pt.date():
                out.append(e)
        except (TypeError, ValueError):
            continue
    return out


def maybe_send_email(config, seen, near_report, *, now_pt, opts, smtp_factory=smtplib.SMTP,
                     retry_stats=None):
    if not config.do_email:
        return False, "Email disabled"

    required = [config.smtp_host, config.smtp_port, config.smtp_username,
                config.smtp_password, config.mail_from, config.mail_to]
    if any(not x for x in required):
        return False, "Missing SMTP secrets"

    if not opts.email_test_mode:
        if now_pt.weekday() >= 5 or (now_pt.hour < 10 or (now_pt.hour == 10 and now_pt.minute < 10)):
            return False, "Too early or weekend"

    key = f"email_sent_{now_pt.date().isoformat()}"
    if seen.get("flags", {}).get(key) and not opts.email_test_mode:
        return False, "Already sent today"

    rows = read_daily_rows(now_pt.date())
    # A day whose only results need a look still gets the email.
    near_misses = audit_mod.read_near_misses(NEAR_MISSES_PATH, now_pt.date())
    if not rows and not near_misses and not opts.email_test_mode:
        return False, "No rows for today"

    date_str = now_pt.date().isoformat()
    subject, body = emailer.render_daily(rows, near_report, date_str=date_str,
                                         prefix=config.mail_subject_prefix,
                                         anomalies=_todays_anomalies(now_pt),
                                         near_misses=near_misses,
                                         retry_stats=retry_stats)
    if opts.email_test_mode:
        subject = "[TEST] " + subject

    _send_email(config, subject, body, smtp_factory=smtp_factory)

    if not opts.email_test_mode:
        seen.setdefault("flags", {})[key] = True
        save_seen(seen)
    return True, "Sent"


# --------------------------------------------------------------------------- #
# Time-gated reorder / dedupe wrappers (weekday + PT gate + once-per-day flag).
# --------------------------------------------------------------------------- #
def _gate_ok(now_pt, hour, minute):
    if now_pt.weekday() >= 5:
        return False, "Weekend"
    if now_pt.hour < hour or (now_pt.hour == hour and now_pt.minute < minute):
        return False, "Too early"
    return True, ""


def _spotify_work_pending(now_pt, seen, opts=None) -> bool:
    """True when this tick may consume the Spotify playlist pre-fetch.

    ``main`` pre-fetches the whole playlist (snapshot_id + every paged track,
    ~40 API calls) on EVERY tick to build add-time dedupe membership and the
    daily near-dupe report. Those are only consumed on weekdays between 7am and
    11am PT (the live window, backfill, and the daily email). Reorder and
    dedupe re-fetch the playlist internally, so they do not need the pre-fetch.
    Running the pre-fetch every 10 minutes, 24/7, otherwise makes thousands of
    Spotify calls a day with nothing to show for it and trips Spotify's rate
    limiter (HTTP 429). Skip Spotify work entirely when nothing here can use it
    -- but never while the one-time backfill is still incomplete, and (when
    ``opts`` is given) never while the post-show sweep is due and unfinished:
    weekday, past the sweep gate, and no ``sweep_done_<date>`` flag. That keeps
    the sweep running (and retrying after a late failure) even when
    SWEEP_AFTER_HOUR_PT is 11 or later.
    """
    flags = seen.get("flags", {})
    if flags.get("backfill_done_range") is not True:
        return True
    if now_pt.weekday() >= 5:
        return False
    if 7 <= now_pt.hour < 11:
        return True
    if opts is not None:
        ok, _why = _gate_ok(now_pt, opts.sweep_hour, opts.sweep_min)
        if ok and not flags.get(f"sweep_done_{now_pt.date().isoformat()}"):
            return True
    return False


def maybe_reorder(client, config, token, seen, *, now_pt, now_str, opts, dry_run,
                  resolver):
    if not config.do_reorder:
        return False, "Reorder disabled"
    ok, why = _gate_ok(now_pt, opts.reorder_hour, opts.reorder_min)
    if not ok:
        return False, why
    key = f"reorder_done_{now_pt.date().isoformat()}"
    if seen.get("flags", {}).get(key):
        return False, "Already reordered today"

    changed, reason = run_reorder(client, config, token, BACKUP_DIR,
                                  now_str=now_str, dry_run=dry_run, resolver=resolver,
                                  apply=opts.reorder_apply,
                                  allow_full_replace=opts.allow_full_replace,
                                  max_moves=opts.reorder_max_moves)
    if not dry_run:
        seen.setdefault("flags", {})[key] = True
        save_seen(seen)
    return changed, reason


def maybe_dedupe(client, config, token, seen, *, now_pt, now_str, opts, dry_run):
    if not config.do_dedupe:
        return False, "Dedupe disabled", 0, []
    ok, why = _gate_ok(now_pt, opts.dedupe_hour, opts.dedupe_min)
    if not ok:
        return False, why, 0, []
    key = f"dedupe_done_{now_pt.date().isoformat()}"
    if seen.get("flags", {}).get(key):
        return False, "Already deduped today", 0, []

    removed, report = run_dedupe(client, token, config.playlist_id, BACKUP_DIR,
                                 now_str=now_str, dry_run=dry_run)
    if not dry_run:
        backup_mod.prune(BACKUP_DIR, keep=30)
        seen.setdefault("flags", {})[key] = True
        save_seen(seen)
    return removed > 0, f"Removed {removed} duplicate track(s)", removed, report


# --------------------------------------------------------------------------- #
# Entry point.
# --------------------------------------------------------------------------- #
def main(session=None, env=None, now=None):
    env = env if env is not None else os.environ
    config = Config.from_env(env)

    missing = config.missing()
    if missing:
        print("Missing " + ", ".join(missing), file=sys.stderr)
        sys.exit(1)

    opts = options_from_env(env)
    dry_run = not config.do_spotify_adds
    session = session if session is not None else make_session()
    sp = SpotifyClient(session, config)
    kx = KexpClient(session)

    now_pt = now if now is not None else datetime.now(PT)
    now_str = now_pt.strftime("%Y%m%dT%H%M%S")

    counts = {"feed_added": 0, "spotify_added": 0, "removed": 0, "reported": 0}
    recovery = bool(opts.recover_from) or opts.run_mode == "recover"
    retry = opts.run_mode == "retry"
    if recovery and retry:
        print("Recovery (RECOVER_FROM / RUN_MODE=recover) and RUN_MODE=retry "
              "cannot run together", file=sys.stderr)
        sys.exit(1)
    if recovery:
        if not opts.recover_from:
            print("RUN_MODE=recover requires RECOVER_FROM=YYYY-MM-DD", file=sys.stderr)
            sys.exit(1)
        try:
            _parse_ymd(opts.recover_from)
            if opts.recover_to:
                _parse_ymd(opts.recover_to)
        except ValueError:
            print("RECOVER_FROM / RECOVER_TO must be YYYY-MM-DD", file=sys.stderr)
            sys.exit(1)
    resolver = None
    try:
        resolver = ReleaseDateResolver(mode=mode_from_env(env))
        assist = None
        if opts.mb_assist:
            from kexp.mb_assist import MB_MATCH_CACHE_PATH, MatchAssist
            # One throttled MusicBrainz client is shared with the release-date resolver.
            assist = MatchAssist(resolver._mb, cache_path=MB_MATCH_CACHE_PATH,
                                 persist=not dry_run)
        if retry:
            # Retry replaces the normal tick. A dry run touches nothing on disk
            # except data/retry_plan.json (no dirs, feed, heartbeat).
            if dry_run:
                os.makedirs("data", exist_ok=True)
            else:
                ensure_dirs()
            token = sp.refresh_token()
            snap, pl_items = sp.fetch_playlist(token)
            state = PlaylistState(snap, pl_items)
            state.resolver = resolver
            if not dry_run:
                _reconcile_pending_and_save(state, config, now_pt, allow_feed=False,
                                            allow_daily_csv=False)
            rsum = run_retry_pass(session, token, config, state,
                                  build_membership(state.items), now_pt=now_pt,
                                  dry_run=dry_run, assist=assist,
                                  retry_max=opts.retry_max, manual=True,
                                  canary=opts.recover_canary)
            counts["retry"] = {k: v for k, v in rsum.items() if k != "entries"}
            if not dry_run:
                resolver.save()
                alerting.write_heartbeat(
                    HEARTBEAT_PATH, now_str=now_pt.isoformat(), counts=counts,
                    extra={"coverage": audit_mod.latest_coverage(),
                           "retry_queue": rsum.get("queue")})
            return counts

        if recovery:
            # Recovery replaces the normal tick. A dry run touches nothing on
            # disk except data/recovery_plan.json (no dirs, feed, heartbeat).
            if dry_run:
                os.makedirs("data", exist_ok=True)
            else:
                ensure_dirs()
            token = sp.refresh_token()
            snap, pl_items = sp.fetch_playlist(token)
            state = PlaylistState(snap, pl_items)
            state.resolver = resolver
            if not dry_run:
                _reconcile_pending_and_save(state, config, now_pt, allow_feed=False,
                                            allow_daily_csv=False)
            plan = run_recovery(kx, session, token, config, load_seen(), state,
                                build_membership(state.items), opts=opts,
                                now_pt=now_pt, dry_run=dry_run, assist=assist)
            counts["recovery"] = {"counts": plan["counts"],
                                  "days_processed": len(plan["days_processed"]),
                                  "days_remaining": plan["days_remaining"]}
            if not dry_run:
                resolver.save()
                alerting.write_heartbeat(
                    HEARTBEAT_PATH, now_str=now_pt.isoformat(), counts=counts,
                    extra={"coverage": audit_mod.latest_coverage()})
            return counts

        ensure_dirs()
        feed_mod.ensure_exists(FEED_PATH, FEED_TITLE, FEED_LINK, FEED_DESC)
        if feed_mod.normalize_if_needed(FEED_PATH, max_items=config.feed_max_items,
                                        title=FEED_TITLE, link=FEED_LINK, desc=FEED_DESC):
            print("Feed normalized (healed malformed XML and/or trimmed to cap).")

        seen = load_seen()
        force_sweep = opts.run_mode == "sweep"
        if not force_sweep and not _spotify_work_pending(now_pt, seen, opts):
            print(f"No Spotify work this tick ({now_pt.isoformat()}); "
                  "skipping token refresh and playlist fetch.")
            alerting.write_heartbeat(HEARTBEAT_PATH, now_str=now_pt.isoformat(),
                                     counts=counts,
                                     extra={"coverage": audit_mod.latest_coverage()})
            return counts

        token = sp.refresh_token()

        # Pre-fetch the playlist once for add-time dedupe + the near-dupe report.
        # Cheap: one snapshot_id GET, paging only when the snapshot changed.
        _snap, pl_items = sp.fetch_playlist_cached(token)
        state = PlaylistState(_snap, pl_items)
        state.resolver = resolver
        if not dry_run:
            _reconcile_pending_and_save(state, config, now_pt)
        membership = build_membership(state.items)
        near_report = classify(pl_items).report

        seen = load_seen()
        (bf_feed, bf_sp), did_bf = run_backfill_if_needed(
            kx, session, token, config, seen, membership,
            opts=opts, now_pt=now_pt, dry_run=dry_run, state=state, assist=assist)
        if did_bf:
            print(f"Backfill 2025→today complete. Feed+Playlist added: {bf_feed}/{bf_sp}"
                  + (" [dry-run]" if dry_run else ""))

        live_feed, live_sp = run_live(
            kx, session, token, config, load_seen(), membership,
            opts=opts, now_pt=now_pt, dry_run=dry_run, state=state, assist=assist)
        print(f"Live window added → Feed: {live_feed}, Playlist: {live_sp}"
              + (" [dry-run]" if dry_run else ""))
        counts["feed_added"] = bf_feed + live_feed
        counts["spotify_added"] = bf_sp + live_sp

        # Sweep precedes email so the email includes sweep adds.
        sweep = maybe_sweep(kx, session, token, config, state, membership,
                            now_pt=now_pt, opts=opts, dry_run=dry_run,
                            force=force_sweep, assist=assist)
        print(f"Sweep status: {sweep}")
        counts["sweep_added"] = sweep.get("added", 0)

        # Standing retry queue: due entries AFTER new plays, bounded by retry_max.
        # A failure here is logged and counted but never aborts the tick (and
        # never marks anything seen).
        retry_stats = None
        if not dry_run:
            try:
                rsum = run_retry_pass(session, token, config, state, membership,
                                      now_pt=now_pt, dry_run=False, assist=assist,
                                      retry_max=opts.retry_max, manual=False)
                counts["retry"] = {k: v for k, v in rsum.items() if k != "entries"}
                retry_stats = rsum.get("queue")
            except Exception as retry_err:  # noqa: BLE001
                print(f"[retry] pass failed: {type(retry_err).__name__}: {retry_err}",
                      file=sys.stderr)
                counts["retry"] = {"error": f"{type(retry_err).__name__}: {retry_err}"}

        sent, reason = maybe_send_email(config, load_seen(), near_report,
                                        now_pt=now_pt, opts=opts,
                                        retry_stats=retry_stats)
        print(f"Email status: {sent} ({reason})")

        # Dedupe runs BEFORE reorder: dedupe's uri-based removal can re-add
        # kept exact-URI copies via POST (which append to the playlist END).
        # Reorder is now a repair-only, report-only-by-default drift check
        # (in-place moves, never a daily full replace), so it runs last and
        # reports (or, with REORDER_APPLY=1, fixes) any such out-of-place copies.
        deduped, why2, removed, report = maybe_dedupe(
            sp, config, token, load_seen(),
            now_pt=now_pt, now_str=now_str, opts=opts, dry_run=dry_run)
        print(f"Dedupe status: {deduped} ({why2})")
        counts["removed"] = removed
        counts["reported"] = len(report or near_report)

        changed, why = maybe_reorder(sp, config, token, load_seen(),
                                     now_pt=now_pt, now_str=now_str,
                                     opts=opts, dry_run=dry_run, resolver=resolver)
        print(f"Reorder status: {changed} ({why})")
        counts["reorder"] = why

        if not dry_run:
            resolver.save()

        alerting.write_heartbeat(HEARTBEAT_PATH, now_str=now_pt.isoformat(), counts=counts,
                                 extra={"coverage": audit_mod.latest_coverage(),
                                        "retry_queue": retry_stats})
    except SystemExit:
        raise
    except Exception as e:  # noqa: BLE001 - alert then re-raise so the Action shows red
        if resolver is not None and not dry_run:
            try:   # keep what was resolved (and cached) before the failure
                resolver.save()
            except Exception as save_err:  # noqa: BLE001
                print(f"[release-dates] cache save failed: {save_err}", file=sys.stderr)
        try:
            alerting.send_failure_email(
                config,
                subject=f"{config.mail_subject_prefix} — RUN FAILED",
                body=f"The KEXP run raised an unhandled error:\n\n{type(e).__name__}: {e}",
            )
        except Exception as alert_err:  # noqa: BLE001
            print(f"[alert] failure email also failed: {alert_err}", file=sys.stderr)
        raise

    return counts


if __name__ == "__main__":
    main()
