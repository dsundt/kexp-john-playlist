"""Pipeline orchestration: wire the kexp.* modules into the daily run.

Preserves the behavior of the original single-file scripts/run.py — weekday +
PT time gates (email after 10:10, reorder after 10:20, dedupe after 10:25),
once-per-day seen.json flags, one-time 2025->today backfill, the KEXP
morning-show (7-10am PT, weekdays, John Richards) window logic, and audit-feed
writes — but routes all HTTP through the tested kexp.* clients and adds the new
safety behaviors:

  * dedupe via snapshot-guarded uri-based DELETE + kept-copy re-add (never
    full-replace/truncate; only removed uris are touched);
  * reorder via backup -> replace_with_verify -> auto-restore on verify failure;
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
from kexp.fileutil import atomic_write_json
from kexp import emailer
from kexp import feed as feed_mod
from kexp.config import Config
from kexp.dedupe import classify
from kexp.http import make_session, request_json
from kexp.kexp_client import KexpClient
from kexp.matching import normalize_title, search_best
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
RECOVERY_PLAN_PATH = "data/recovery_plan.json"

FEED_TITLE = "KEXP — John Richards — Spotify Matches"
FEED_LINK = "https://www.kexp.org/schedule/"
FEED_DESC = ("Tracks played during The Morning Show (KEXP) matched on Spotify; "
             "also auto-added to the target playlist.")

SPOTIFY_SEARCH_URL = "https://api.spotify.com/v1/search"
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
    with open(LOG_NOT_FOUND, "a", encoding="utf-8") as f:
        if new:
            f.write("timestamp_pt,artist,song,reason\n")
        ts = (now_pt or datetime.now(PT)).isoformat()
        f.write(f"{ts},{artist},{song},{reason}\n")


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


def _safe_year_from_release_date(date_str) -> int:
    if not date_str:
        return 9999
    try:
        return int(str(date_str)[:4])
    except Exception:
        return 9999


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
    snapshot_id, items = client.fetch_playlist(token)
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
# Reorder (backup -> replace_with_verify -> auto-restore on verify failure).
# --------------------------------------------------------------------------- #
def _compute_reorder(items):
    """Return de-duped, year-sorted ordered_uris (keep first id occurrence).

    NOTE: the original sorted by (year, album, artist, track); the tested
    SpotifyClient.fetch_playlist does not surface album *name*, so the album
    tie-break is dropped -> (year, artist, track). See report §deviations.
    """
    sortable = []
    for it in items:
        year = _safe_year_from_release_date(it.get("album_release_date"))
        artist = (it.get("artist") or "").lower()
        name = (it.get("name") or "").lower()
        sortable.append((year, artist, name, it["uri"], it.get("id")))
    sortable.sort(key=lambda t: (t[0], t[1], t[2]))

    seen_ids = set()
    ordered = []
    for (_, _, _, uri, tid) in sortable:
        if tid and tid in seen_ids:
            continue
        if tid:
            seen_ids.add(tid)
        ordered.append(uri)
    return ordered


def run_reorder(client, config, token, backup_dir, *, now_str, dry_run):
    """Backup -> replace_with_verify -> restore-on-verify-failure.

    Returns (changed, reason). On PlaylistVerifyError, restores the playlist to
    the backed-up order and sends a failure alert (never leaves it truncated).
    """
    snapshot_id, items = client.fetch_playlist(token)
    if not items:
        return False, "No items"

    current_uris = [it["uri"] for it in items]
    ordered_uris = _compute_reorder(items)
    if ordered_uris == current_uris:
        return False, "Already in year order (no dups)"

    if dry_run:
        return False, f"[dry-run] would reorder {len(ordered_uris)} items"

    backup_path = backup_mod.write_backup(backup_dir, snapshot_id, current_uris, now_str=now_str)
    expected_set = set(ordered_uris)
    try:
        client.replace_with_verify(token, ordered_uris, expected_set)
    except PlaylistVerifyError as e:
        # Verification failed — try to restore the original order from the backup.
        try:
            client.reorder(token, current_uris)
        except Exception as restore_err:  # noqa: BLE001 - restore is best-effort
            # CRITICAL: verify failed AND we couldn't put the playlist back. Do
            # NOT claim a restore happened — the playlist may now be inconsistent.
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
            return False, f"Verify failed AND restore FAILED; backup at {backup_path} ({e})"
        # Restore succeeded — alert that we recovered.
        alerting.send_failure_email(
            config,
            subject=f"{config.mail_subject_prefix} — REORDER VERIFY FAILED (restored)",
            body=(f"Playlist reorder verification failed and the playlist was "
                  f"restored from backup.\n\n{e}"),
        )
        backup_mod.prune(backup_dir, keep=30)
        return False, f"Verify failed; restored ({e})"

    backup_mod.prune(backup_dir, keep=30)
    return True, f"Reordered {len(ordered_uris)} items by year/artist/track (deduped)"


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


def _add_uris(session, token, playlist_id, uris, sleep=time.sleep):
    if not uris:
        return
    url = PLAYLIST_ITEMS_TPL.format(playlist_id=playlist_id)
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    for i in range(0, len(uris), 100):
        batch = uris[i:i + 100]
        request_json(session, "post", url, expect=201, sleep=sleep,
                     headers=headers, json={"uris": batch}, timeout=30)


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


@dataclass
class WindowResult:
    examined: int = 0
    errors: int = 0
    not_found: int = 0
    skipped_present: int = 0
    candidates: list = field(default_factory=list)


class PlaylistState:
    """In-memory view of the target playlist (one prefetch per run)."""

    def __init__(self, snapshot_id=None, items=None):
        self.snapshot_id = snapshot_id
        self.items = list(items or [])


def _log_nf(sinks, artist, song, reason, now_pt):
    if sinks.not_found_log:
        log_not_found(artist, song, reason, now_pt=now_pt)


def process_window(kx, session, token, config, start_pt, end_pt, seen_keys,
                   membership, *, dry_run, opts, now_pt, sinks=LIVE_SINKS,
                   added_via="live"):
    """Process one KEXP window: match -> add-time-dedupe -> candidates.

    Nothing is POSTed and no feed/CSV is written here; the returned
    `WindowResult.candidates` are committed by `commit_adds`. Keys for
    not-found / already-present plays are added to `seen_keys` immediately;
    candidate keys are committed only after the add succeeds.

    `membership` is the (ids, isrcs, safe_keys) tuple; it is mutated in place so
    later plays/windows in the same run also skip just-produced candidates.
    """
    ids, isrcs, safe_keys = membership
    plays = kx.fetch_plays(start_pt.isoformat(), end_pt.isoformat())

    search_fn = _make_search_fn(session, token)
    res = WindowResult()

    for p in john_trackplays(kx, plays, skip_host_check=opts.skip_host_check):
        artist = (p.get("artist") or "").strip()
        song = clean_title(p.get("song") or "")

        key = play_key(p)
        if key in seen_keys:
            continue

        res.examined += 1
        try:
            tr = search_best(search_fn, artist, song)
        except requests.HTTPError as e:
            code = getattr(e.response, "status_code", "?")
            _log_nf(sinks, artist, song, f"spotify_http_{code}", now_pt)
            res.errors += 1
            continue
        except Exception:
            _log_nf(sinks, artist, song, "spotify_search_error", now_pt)
            res.errors += 1
            continue

        if not tr:
            _log_nf(sinks, artist, song, "not_found", now_pt)
            seen_keys.add(key)
            res.not_found += 1
            continue

        tid = tr.get("id")
        isrc = (tr.get("external_ids") or {}).get("isrc")
        tname = tr.get("name") or song
        tartist = ", ".join(a.get("name", "") for a in (tr.get("artists") or [])) or artist
        safe_key = (normalize_title(tartist), normalize_title(tname))

        # Add-time dedupe: skip anything already in the playlist.
        if (tid and tid in ids) or (isrc and isrc in isrcs) or (safe_key in safe_keys):
            print(f"[add-dedupe] skip already-present: {tartist} — {tname}", file=sys.stderr)
            seen_keys.add(key)
            res.skipped_present += 1
            continue

        track_url = (tr.get("external_urls") or {}).get("spotify", "")
        try:
            pub_iso = datetime.fromisoformat(p["airdate"]).isoformat()
        except Exception:
            pub_iso = now_pt.isoformat()

        album = tr.get("album") or {}
        res.candidates.append({
            "uri": tr.get("uri"),
            "id": tid,
            "isrc": isrc,
            "name": tname,
            "artist": tartist,
            "album_release_date": album.get("release_date") or "",
            "album_release_date_precision": album.get("release_date_precision"),
            "seen_key": key,
            "display_artist": artist,
            "display_song": song,
            "track_url": track_url,
            "first_aired_at": pub_iso,
            "kexp": {
                "track_id": p.get("track_id"),
                "recording_id": p.get("recording_id"),
                "release_group_id": p.get("release_group_id"),
                "release_date": p.get("release_date"),
            },
            "added_via": added_via,
        })
        # Update membership so later plays in this run don't re-add.
        if tid:
            ids.add(tid)
        if isrc:
            isrcs.add(isrc)
        safe_keys.add(safe_key)

    return res


def commit_adds(session, token, config, state, candidates, seen_keys, *, dry_run,
                sinks, now_pt, ledger_path=None, resolver=None, skip_post=False):
    """The single place adds happen. Returns the number of candidates added.

    POSTs first (unless dry_run / skip_post); only after that succeeds are the
    feed, daily CSV, ledger, seen keys and in-memory playlist updated, so a
    failed POST leaves every key unseen. `skip_post` is for callers that already
    inserted the uris themselves (recovery canary).
    """
    if not candidates:
        return 0
    ledger_path = ledger_path or ledger_mod.LEDGER_PATH
    if not dry_run and not skip_post:
        _add_uris(session, token, config.playlist_id,
                  [c["uri"] for c in candidates if c.get("uri")])

    today_pt = now_pt.date()
    entries = []
    for c in candidates:
        title = f'{c["display_artist"]} — {c["display_song"]}'
        if sinks.feed:
            feed_mod.append_item(FEED_PATH, title, c["track_url"], c["id"] or title,
                                 c["first_aired_at"], max_items=config.feed_max_items)
        if sinks.daily_csv:
            daily_log_append(today_pt, c["display_artist"], c["display_song"],
                             c["track_url"], c["id"], now_pt=now_pt)
        if sinks.persist and not dry_run:
            entries.append(ledger_mod.entry_from_candidate(c, now_pt))
        seen_keys.add(c["seen_key"])
        if state is not None:
            state.items.append({
                "uri": c["uri"], "id": c["id"], "isrc": c["isrc"], "name": c["name"],
                "artist": c["artist"], "album_release_date": c["album_release_date"],
                "position": len(state.items),
            })
    if entries:
        ledger_mod.append(ledger_path, entries)
    return len(candidates)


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
                           opts, now_pt, dry_run, state=None):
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
    for d in _iter_weekdays(start_d, end_d):
        start_pt, end_pt = show_window(d)
        res = process_window(kx, session, token, config, start_pt, end_pt,
                             seen_keys, membership, dry_run=dry_run,
                             opts=opts, now_pt=now_pt)
        n = commit_adds(session, token, config, state, res.candidates, seen_keys,
                        dry_run=dry_run, sinks=LIVE_SINKS, now_pt=now_pt)
        total_feed += n
        total_sp += sum(1 for c in res.candidates if c.get("uri"))

    if seen.get("keys") != sorted(seen_keys):
        seen["keys"] = sorted(seen_keys)
    seen.setdefault("flags", {})["backfill_done_range"] = True
    seen["flags"]["backfill_last_start"] = opts.backfill_start
    seen["flags"]["backfill_last_end"] = opts.backfill_end or today_pt.isoformat()
    save_seen(seen)
    return (total_feed, total_sp), True


def run_live(kx, session, token, config, seen, membership, *, opts, now_pt, dry_run,
             state=None):
    end_pt = now_pt
    start_pt = now_pt - timedelta(minutes=ROLLING_WINDOW_MINUTES)
    seen_keys = set(seen.get("keys", []))
    res = process_window(kx, session, token, config, start_pt, end_pt,
                         seen_keys, membership, dry_run=dry_run,
                         opts=opts, now_pt=now_pt)
    n = commit_adds(session, token, config, state, res.candidates, seen_keys,
                    dry_run=dry_run, sinks=LIVE_SINKS, now_pt=now_pt)
    if seen.get("keys") != sorted(seen_keys):
        seen["keys"] = sorted(seen_keys)
        save_seen(seen)
    return n, sum(1 for c in res.candidates if c.get("uri"))


# --------------------------------------------------------------------------- #
# Sweep: full-show-window pass after the show, plus Monday catch-up + audit.
# --------------------------------------------------------------------------- #
def _sweep_window(kx, session, token, config, state, membership, seen, day, *,
                  opts, now_pt, dry_run, sinks, summary):
    """One sweep window. KEXP failures are counted and skipped (keys unmarked)."""
    start_pt, end_pt = show_window(day)
    seen_keys = set(seen.get("keys", []))
    try:
        res = process_window(kx, session, token, config, start_pt, end_pt,
                             seen_keys, membership, dry_run=dry_run, opts=opts,
                             now_pt=now_pt, sinks=sinks, added_via="sweep")
    except Exception as e:  # noqa: BLE001 - KEXP failure after request_json retries
        print(f"[sweep] KEXP failure for {day}: {e}", file=sys.stderr)
        summary["failures"] += 1
        return
    summary["windows"] += 1
    summary["added"] += commit_adds(session, token, config, state, res.candidates,
                                    seen_keys, dry_run=dry_run, sinks=sinks,
                                    now_pt=now_pt)
    seen["keys"] = sorted(seen_keys)
    save_seen(seen)


def maybe_sweep(kx, session, token, config, state, membership, *, now_pt, opts,
                dry_run, force=False):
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
               "catchup": False, "audit": None}
    _sweep_window(kx, session, token, config, state, membership, seen, today,
                  opts=opts, now_pt=now_pt, dry_run=dry_run, sinks=LIVE_SINKS,
                  summary=summary)

    catchup_flag = f"catchup_done_{today.isoformat()}"
    if now_pt.weekday() == 0 or (force and opts.sweep_catchup_force):
        summary["catchup"] = True
        before = summary["failures"]
        for d in _iter_weekdays(today - timedelta(days=7), today - timedelta(days=1)):
            _sweep_window(kx, session, token, config, state, membership, seen, d,
                          opts=opts, now_pt=now_pt, dry_run=dry_run,
                          sinks=CATCHUP_SINKS, summary=summary)
        if not dry_run and summary["failures"] == before:
            seen.setdefault("flags", {})[catchup_flag] = True
            save_seen(seen)

    summary["audit"] = audit_mod.run_coverage_audit(
        kx, config, previous_weekday(today), set(seen.get("keys", [])),
        skip_host_check=opts.skip_host_check)

    if not dry_run and summary["failures"] == 0:
        seen.setdefault("flags", {})[flag] = True
        save_seen(seen)
    return summary


# --------------------------------------------------------------------------- #
# Recovery: replay past show days oldest-first, feed-silent, resumable.
# --------------------------------------------------------------------------- #
def _write_recovery_plan(plan):
    atomic_write_json(RECOVERY_PLAN_PATH, plan, indent=2)


def run_recovery(kx, session, token, config, seen, state, membership, *, opts,
                 now_pt, dry_run):
    from_d = _parse_ymd(opts.recover_from)
    to_d = _parse_ymd(opts.recover_to) if opts.recover_to else previous_weekday(now_pt.date())
    flags = seen.setdefault("flags", {})
    todo_all = [d for d in _iter_weekdays(from_d, to_d)
                if not flags.get(f"recover_done_{d.isoformat()}")]
    max_days = max(0, opts.recover_max_days)
    days = todo_all[:max_days]
    remaining = len(todo_all) - len(days)

    sinks = RECOVERY_DRY_SINKS if dry_run else RECOVERY_SINKS
    canary = opts.recover_canary and not dry_run
    seen_keys = set(seen.get("keys", []))
    counts = {"plays_examined": 0, "new_songs": 0, "already_present": 0,
              "not_found": 0, "search_errors": 0}
    per_month = {}
    songs = []
    processed = []

    def record(cands):
        for c in cands:
            songs.append({
                "first_aired_at": c["first_aired_at"], "artist": c["display_artist"],
                "song": c["display_song"], "spotify_id": c["id"], "uri": c["uri"],
                "spotify_name": c["name"], "spotify_artist": c["artist"],
                "album_release_date": c["album_release_date"],
            })
            month = (c["first_aired_at"] or "")[:7]
            per_month[month] = per_month.get(month, 0) + 1
            counts["new_songs"] += 1

    def build_plan():
        return {"generated_at": now_pt.isoformat(), "dry_run": dry_run,
                "from": from_d.isoformat(), "to": to_d.isoformat(),
                "max_days": opts.recover_max_days, "days_processed": processed,
                "days_remaining": remaining, "counts": counts,
                "per_month": dict(sorted(per_month.items())), "songs": songs}

    failure = None
    canary_done = False
    for d in days:
        start_pt, end_pt = show_window(d)
        try:
            res = process_window(kx, session, token, config, start_pt, end_pt,
                                 seen_keys, membership, dry_run=dry_run, opts=opts,
                                 now_pt=now_pt, sinks=sinks, added_via="recovery")
        except Exception as e:  # noqa: BLE001 - stop; next run resumes at this day
            print(f"[recovery] KEXP failure on {d}: {e}", file=sys.stderr)
            failure = e
            break
        counts["plays_examined"] += res.examined
        counts["already_present"] += res.skipped_present
        counts["not_found"] += res.not_found
        counts["search_errors"] += res.errors

        cands = res.candidates
        if canary and cands:
            cands = cands[:1]
        if dry_run:
            record(cands)
            processed.append(d.isoformat())
            continue

        if canary and cands:
            c = cands[0]
            _add_uris(session, token, config.playlist_id, [c["uri"]])
            _snap, fresh = SpotifyClient(session, config).fetch_playlist(token)
            if not fresh or fresh[-1].get("uri") != c["uri"]:
                msg = (f"canary failed: {c['uri']} ({c['display_artist']} — "
                       f"{c['display_song']}) is not at the intended position "
                       f"(end of playlist) after insertion")
                try:
                    alerting.send_failure_email(
                        config,
                        subject=f"{config.mail_subject_prefix} — RECOVERY CANARY FAILED",
                        body=msg)
                except Exception as alert_err:  # noqa: BLE001
                    print(f"[alert] canary email failed: {alert_err}", file=sys.stderr)
                raise RuntimeError(msg)
            commit_adds(session, token, config, state, cands, seen_keys,
                        dry_run=False, sinks=sinks, now_pt=now_pt, skip_post=True)
            record(cands)
            seen["keys"] = sorted(seen_keys)
            save_seen(seen)
            print("canary OK")
            canary_done = True
            break

        commit_adds(session, token, config, state, cands, seen_keys,
                    dry_run=False, sinks=sinks, now_pt=now_pt)
        record(cands)
        seen["keys"] = sorted(seen_keys)
        flags[f"recover_done_{d.isoformat()}"] = True
        save_seen(seen)
        processed.append(d.isoformat())

    if canary_done:
        remaining = len(todo_all) - len(processed)
    plan = build_plan()
    _write_recovery_plan(plan)
    print(f"[recovery] {'DRY RUN ' if dry_run else ''}{from_d}..{to_d}: "
          f"days={len(processed)} remaining={remaining} counts={counts}")
    for month, n in plan["per_month"].items():
        print(f"[recovery]   {month}: {n} new song(s)")
    if failure is not None:
        raise failure
    return plan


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


def maybe_send_email(config, seen, near_report, *, now_pt, opts, smtp_factory=smtplib.SMTP):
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
    if not rows and not opts.email_test_mode:
        return False, "No rows for today"

    date_str = now_pt.date().isoformat()
    subject, body = emailer.render_daily(rows, near_report, date_str=date_str,
                                         prefix=config.mail_subject_prefix)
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


def _spotify_work_pending(now_pt, seen) -> bool:
    """True when this tick may consume the Spotify playlist pre-fetch.

    ``main`` pre-fetches the whole playlist (snapshot_id + every paged track,
    ~40 API calls) on EVERY tick to build add-time dedupe membership and the
    daily near-dupe report. Those are only consumed on weekdays between 7am and
    11am PT (the live window, backfill, and the daily email). Reorder and
    dedupe re-fetch the playlist internally, so they do not need the pre-fetch.
    Running the pre-fetch every 10 minutes, 24/7, otherwise makes thousands of
    Spotify calls a day with nothing to show for it and trips Spotify's rate
    limiter (HTTP 429). Skip Spotify work entirely when nothing here can use it
    -- but never while the one-time backfill is still incomplete.
    """
    if seen.get("flags", {}).get("backfill_done_range") is not True:
        return True
    if now_pt.weekday() >= 5:
        return False
    return 7 <= now_pt.hour < 11


def maybe_reorder(client, config, token, seen, *, now_pt, now_str, opts, dry_run):
    if not config.do_reorder:
        return False, "Reorder disabled"
    ok, why = _gate_ok(now_pt, opts.reorder_hour, opts.reorder_min)
    if not ok:
        return False, why
    key = f"reorder_done_{now_pt.date().isoformat()}"
    if seen.get("flags", {}).get(key):
        return False, "Already reordered today"

    changed, reason = run_reorder(client, config, token, BACKUP_DIR,
                                  now_str=now_str, dry_run=dry_run)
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
    try:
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
            plan = run_recovery(kx, session, token, config, load_seen(), state,
                                build_membership(state.items), opts=opts,
                                now_pt=now_pt, dry_run=dry_run)
            counts["recovery"] = {"counts": plan["counts"],
                                  "days_processed": len(plan["days_processed"]),
                                  "days_remaining": plan["days_remaining"]}
            if not dry_run:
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
        if not force_sweep and not _spotify_work_pending(now_pt, seen):
            print(f"No Spotify work this tick ({now_pt.isoformat()}); "
                  "skipping token refresh and playlist fetch.")
            alerting.write_heartbeat(HEARTBEAT_PATH, now_str=now_pt.isoformat(),
                                     counts=counts,
                                     extra={"coverage": audit_mod.latest_coverage()})
            return counts

        token = sp.refresh_token()

        # Pre-fetch the playlist once for add-time dedupe + the near-dupe report.
        _snap, pl_items = sp.fetch_playlist(token)
        state = PlaylistState(_snap, pl_items)
        membership = build_membership(state.items)
        near_report = classify(pl_items).report

        seen = load_seen()
        (bf_feed, bf_sp), did_bf = run_backfill_if_needed(
            kx, session, token, config, seen, membership,
            opts=opts, now_pt=now_pt, dry_run=dry_run, state=state)
        if did_bf:
            print(f"Backfill 2025→today complete. Feed+Playlist added: {bf_feed}/{bf_sp}"
                  + (" [dry-run]" if dry_run else ""))

        live_feed, live_sp = run_live(
            kx, session, token, config, load_seen(), membership,
            opts=opts, now_pt=now_pt, dry_run=dry_run, state=state)
        print(f"Live window added → Feed: {live_feed}, Playlist: {live_sp}"
              + (" [dry-run]" if dry_run else ""))
        counts["feed_added"] = bf_feed + live_feed
        counts["spotify_added"] = bf_sp + live_sp

        # Sweep precedes email so the email includes sweep adds.
        sweep = maybe_sweep(kx, session, token, config, state, membership,
                            now_pt=now_pt, opts=opts, dry_run=dry_run,
                            force=force_sweep)
        print(f"Sweep status: {sweep}")
        counts["sweep_added"] = sweep.get("added", 0)

        sent, reason = maybe_send_email(config, load_seen(), near_report,
                                        now_pt=now_pt, opts=opts)
        print(f"Email status: {sent} ({reason})")

        # Dedupe runs BEFORE reorder: dedupe's uri-based removal can re-add
        # kept exact-URI copies via POST (which append to the playlist END),
        # so reorder must run last -- its full ordered replace then covers
        # any copies dedupe re-added, establishing the final sorted order
        # over the already-deduped set.
        deduped, why2, removed, report = maybe_dedupe(
            sp, config, token, load_seen(),
            now_pt=now_pt, now_str=now_str, opts=opts, dry_run=dry_run)
        print(f"Dedupe status: {deduped} ({why2})")
        counts["removed"] = removed
        counts["reported"] = len(report or near_report)

        changed, why = maybe_reorder(sp, config, token, load_seen(),
                                     now_pt=now_pt, now_str=now_str,
                                     opts=opts, dry_run=dry_run)
        print(f"Reorder status: {changed} ({why})")

        alerting.write_heartbeat(HEARTBEAT_PATH, now_str=now_pt.isoformat(), counts=counts,
                                 extra={"coverage": audit_mod.latest_coverage()})
    except SystemExit:
        raise
    except Exception as e:  # noqa: BLE001 - alert then re-raise so the Action shows red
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
