"""Task 11: pipeline orchestration — run_dedupe + build_membership."""
import json
import os

from datetime import datetime
from zoneinfo import ZoneInfo

from kexp.config import Config
from kexp.spotify_client import SpotifyClient
from kexp.pipeline import run_dedupe, build_membership
import kexp.pipeline as pipeline
from tests.conftest import FakeResponse
from tests.test_e2e_dryrun import RoutingSession

PT = ZoneInfo("America/Los_Angeles")


def _cfg():
    return Config.from_env({
        "SPOTIFY_CLIENT_ID": "i", "SPOTIFY_CLIENT_SECRET": "s",
        "SPOTIFY_REFRESH_TOKEN": "r", "SPOTIFY_PLAYLIST_ID": "pl",
    })


def _dup_playlist_object_response():
    """GET .../playlists/{id}?fields=snapshot_id -- the ONLY place snapshot_id
    appears in the real API."""
    return FakeResponse(200, {"snapshot_id": "S1"})


def _dup_playlist_response():
    """GET .../playlists/{id}/tracks paging response -- NO snapshot_id key."""
    tr = {
        "uri": "spotify:track:a", "id": "a", "name": "Song",
        "artists": [{"name": "X"}], "album": {"release_date": "2020"},
        "external_ids": {"isrc": "I1"},
    }
    return FakeResponse(200, {"items": [{"track": tr}, {"track": tr}]})


def test_run_dedupe_same_uri_dup_deletes_then_readds_and_backs_up(fake_session, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)  # fetch_playlist_cached writes data/playlist_cache.json
    # The playlist holds the SAME uri twice (exact id dup) -> keep 1, so the
    # uri-based removal must DELETE the uri then re-add one kept copy.
    fake_session.queue("get", _dup_playlist_object_response())
    fake_session.queue("get", _dup_playlist_response())
    fake_session.queue("delete", FakeResponse(200, {"snapshot_id": "S2"}))
    fake_session.queue("post", FakeResponse(201, {"snapshot_id": "S3"}))
    sc = SpotifyClient(fake_session, _cfg(), sleep=lambda *_: None)

    backup_dir = str(tmp_path / "backups")
    removed, report = run_dedupe(
        sc, "tok", "pl", backup_dir, now_str="20260723T103000", dry_run=False
    )

    assert removed == 1
    assert report == []
    # DELETE issued uri-based (no positions) with the earliest-kept snapshot.
    delete_calls = [c for c in fake_session.calls if c["method"] == "delete"]
    assert len(delete_calls) == 1
    body = delete_calls[0]["json"]
    assert body["snapshot_id"] == "S1"
    assert body["tracks"] == [{"uri": "spotify:track:a"}]
    # One kept copy re-added (total_count=2, remove_count=1 -> keep=1).
    post_calls = [c for c in fake_session.calls if c["method"] == "post"]
    assert len(post_calls) == 1
    assert post_calls[0]["json"] == {"uris": ["spotify:track:a"]}
    # Backup written before the delete.
    bpath = os.path.join(backup_dir, "playlist-20260723T103000.json")
    assert os.path.exists(bpath)
    payload = json.load(open(bpath))
    assert payload["count"] == 2 and payload["snapshot_id"] == "S1"


def _distinct_dup_playlist_response():
    """Two DISTINCT uris that safe-key collide (same normalized title/artist) ->
    the removed uri appears once, so it's a pure DELETE with NO re-add.
    (Real tracks-paging shape -- NO snapshot_id key.)"""
    keep = {"uri": "spotify:track:a", "id": "a", "name": "Song",
            "artists": [{"name": "X"}], "album": {"release_date": "2020"},
            "external_ids": {"isrc": "I1"}}
    dup = {"uri": "spotify:track:b", "id": "b", "name": "Song",
           "artists": [{"name": "X"}], "album": {"release_date": "2020"},
           "external_ids": {"isrc": "I2"}}
    return FakeResponse(200, {"items": [{"track": keep}, {"track": dup}]})


def test_run_dedupe_distinct_uri_deletes_no_readd(fake_session, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)  # fetch_playlist_cached writes data/playlist_cache.json
    fake_session.queue("get", _dup_playlist_object_response())
    fake_session.queue("get", _distinct_dup_playlist_response())
    fake_session.queue("delete", FakeResponse(200, {"snapshot_id": "S2"}))
    sc = SpotifyClient(fake_session, _cfg(), sleep=lambda *_: None)

    backup_dir = str(tmp_path / "backups")
    removed, _report = run_dedupe(
        sc, "tok", "pl", backup_dir, now_str="20260723T103000", dry_run=False
    )

    assert removed == 1
    delete_calls = [c for c in fake_session.calls if c["method"] == "delete"]
    post_calls = [c for c in fake_session.calls if c["method"] == "post"]
    assert len(delete_calls) == 1
    assert delete_calls[0]["json"]["tracks"] == [{"uri": "spotify:track:b"}]
    assert delete_calls[0]["json"]["snapshot_id"] == "S1"
    assert post_calls == []   # distinct uri appears once -> no re-add


def test_run_dedupe_dry_run_mutates_nothing(fake_session, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)  # fetch_playlist_cached writes data/playlist_cache.json
    fake_session.queue("get", _dup_playlist_object_response())
    fake_session.queue("get", _dup_playlist_response())
    sc = SpotifyClient(fake_session, _cfg(), sleep=lambda *_: None)

    backup_dir = str(tmp_path / "backups")
    removed, report = run_dedupe(
        sc, "tok", "pl", backup_dir, now_str="20260723T103000", dry_run=True
    )

    # It still reports what WOULD be removed...
    assert removed == 1
    # ...but performs no DELETE and writes no backup.
    assert not any(c["method"] == "delete" for c in fake_session.calls)
    assert not os.path.exists(os.path.join(backup_dir, "playlist-20260723T103000.json"))


def test_build_membership():
    items = [
        {"uri": "u0", "id": "a", "isrc": "I1", "artist": "The X", "name": "Song!"},
        {"uri": "u1", "id": "b", "isrc": None, "artist": "Y", "name": "Other"},
    ]
    ids, isrcs, safe_keys = build_membership(items)
    assert ids == {"a", "b"}
    assert isrcs == {"I1"}
    assert ("the x", "song") in safe_keys
    assert ("y", "other") in safe_keys


def test_main_runs_dedupe_before_reorder(tmp_path, monkeypatch):
    """Dedupe's uri-based removal can re-add kept exact-URI copies via POST,
    which append to the playlist END -- so dedupe must run BEFORE the
    (repair-only) reorder, which then sees those copies as drift."""
    monkeypatch.chdir(tmp_path)
    os.makedirs("data", exist_ok=True)
    with open("data/seen.json", "w") as f:
        json.dump({"keys": [], "flags": {"backfill_done_range": True}}, f)

    call_order = []

    def fake_maybe_dedupe(client, config, token, seen, *, now_pt, now_str, opts, dry_run):
        call_order.append("dedupe")
        return False, "stub dedupe", 0, []

    def fake_maybe_reorder(client, config, token, seen, *, now_pt, now_str, opts, dry_run,
                           resolver):
        call_order.append("reorder")
        return False, "stub reorder"

    monkeypatch.setattr(pipeline, "maybe_dedupe", fake_maybe_dedupe)
    monkeypatch.setattr(pipeline, "maybe_reorder", fake_maybe_reorder)

    env = {
        "SPOTIFY_CLIENT_ID": "i", "SPOTIFY_CLIENT_SECRET": "s",
        "SPOTIFY_REFRESH_TOKEN": "r", "SPOTIFY_PLAYLIST_ID": "pl",
        "DO_SPOTIFY_ADDS": "0",   # dry-run
        "DO_EMAIL": "0",          # keep SMTP out of the test entirely
    }
    now = datetime(2026, 7, 23, 10, 30, tzinfo=PT)  # Thursday, past both gates

    session = RoutingSession()
    pipeline.main(session=session, env=env, now=now)

    assert call_order == ["dedupe", "reorder"], (
        f"expected dedupe before reorder, got {call_order}"
    )


def test_main_skips_spotify_when_no_work_pending(tmp_path, monkeypatch):
    """Outside the weekday 7-11am PT window (backfill done), main() must skip
    the Spotify token refresh + playlist pre-fetch. The unconditional 24/7
    pre-fetch was making thousands of idle Spotify calls a day and tripping
    Spotify's rate limiter (HTTP 429)."""
    monkeypatch.chdir(tmp_path)
    os.makedirs("data", exist_ok=True)
    with open("data/seen.json", "w") as f:
        json.dump({"keys": [], "flags": {"backfill_done_range": True}}, f)

    env = {
        "SPOTIFY_CLIENT_ID": "i", "SPOTIFY_CLIENT_SECRET": "s",
        "SPOTIFY_REFRESH_TOKEN": "r", "SPOTIFY_PLAYLIST_ID": "pl",
        "DO_SPOTIFY_ADDS": "0",
        "DO_EMAIL": "0",
    }
    # Saturday 3am PT: no live window, no email/reorder/dedupe, backfill done.
    now = datetime(2026, 7, 25, 3, 0, tzinfo=PT)

    session = RoutingSession()
    pipeline.main(session=session, env=env, now=now)

    assert session.calls == [], (
        f"idle run must make zero HTTP calls, got: {session.calls}"
    )
    # Heartbeat still written so the health indicator stays fresh.
    assert os.path.exists("data/heartbeat.json")


def test_main_still_fetches_during_active_window(tmp_path, monkeypatch):
    """Guard the idle skip: a weekday 7-11am PT tick must still fetch the
    playlist (the skip must not eat the morning show window)."""
    monkeypatch.chdir(tmp_path)
    os.makedirs("data", exist_ok=True)
    with open("data/seen.json", "w") as f:
        json.dump({"keys": [], "flags": {"backfill_done_range": True}}, f)

    env = {
        "SPOTIFY_CLIENT_ID": "i", "SPOTIFY_CLIENT_SECRET": "s",
        "SPOTIFY_REFRESH_TOKEN": "r", "SPOTIFY_PLAYLIST_ID": "pl",
        "DO_SPOTIFY_ADDS": "0",
        "DO_EMAIL": "0",
    }
    now = datetime(2026, 7, 23, 7, 30, tzinfo=PT)  # Thursday 7:30am PT

    session = RoutingSession()
    pipeline.main(session=session, env=env, now=now)

    playlist_calls = [c for c in session.calls
                      if "api.spotify.com/v1/playlists" in c.get("url", "")]
    assert playlist_calls, "active-window run must still fetch the playlist"


def _late_sweep_env():
    return {
        "SPOTIFY_CLIENT_ID": "i", "SPOTIFY_CLIENT_SECRET": "s",
        "SPOTIFY_REFRESH_TOKEN": "r", "SPOTIFY_PLAYLIST_ID": "pl",
        "DO_SPOTIFY_ADDS": "0", "DO_EMAIL": "0", "JR_SKIP_HOST_CHECK": "1",
        "SWEEP_AFTER_HOUR_PT": "11",
    }


def _seed_flags(flags):
    os.makedirs("data", exist_ok=True)
    with open("data/seen.json", "w") as f:
        json.dump({"keys": [], "flags": {"backfill_done_range": True, **flags}}, f)


def _token_refreshes(session):
    return [c for c in session.calls if "accounts.spotify.com/api/token" in c["url"]]


def test_due_unfinished_sweep_keeps_spotify_work_pending_after_11(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _seed_flags({})
    session = RoutingSession()
    pipeline.main(session=session, env=_late_sweep_env(),
                  now=datetime(2026, 7, 23, 11, 5, tzinfo=PT))
    assert _token_refreshes(session), "due sweep must not take the fast exit"


def test_finished_sweep_after_11_takes_fast_exit(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _seed_flags({"sweep_done_2026-07-23": True})
    session = RoutingSession()
    pipeline.main(session=session, env=_late_sweep_env(),
                  now=datetime(2026, 7, 23, 11, 5, tzinfo=PT))
    assert session.calls == []


def test_weekend_after_11_takes_fast_exit_even_without_sweep_flag(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _seed_flags({})
    session = RoutingSession()
    pipeline.main(session=session, env=_late_sweep_env(),
                  now=datetime(2026, 7, 25, 11, 5, tzinfo=PT))
    assert session.calls == []


def test_work_pending_without_opts_keeps_old_behaviour():
    seen = {"flags": {"backfill_done_range": True}}
    assert pipeline._spotify_work_pending(
        datetime(2026, 7, 23, 11, 5, tzinfo=PT), seen) is False


def test_options_reorder_defaults_and_env():
    o = pipeline.options_from_env({})
    assert (o.reorder_apply, o.allow_full_replace, o.reorder_max_moves) == (False, False, 200)
    o = pipeline.options_from_env({"REORDER_APPLY": "1", "ALLOW_FULL_REPLACE": "1",
                                   "REORDER_MAX_MOVES": "7"})
    assert (o.reorder_apply, o.allow_full_replace, o.reorder_max_moves) == (True, True, 7)


def test_maybe_reorder_passes_options_and_resolver(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    seen = {"keys": [], "flags": {}}
    got = {}

    def fake_run_reorder(client, config, token, backup_dir, **kw):
        got.update(kw)
        return False, "stub"

    monkeypatch.setattr(pipeline, "run_reorder", fake_run_reorder)
    opts = pipeline.options_from_env({"REORDER_APPLY": "1", "REORDER_MAX_MOVES": "5"})
    res = object()
    out = pipeline.maybe_reorder(None, _cfg(), "tok", seen,
                                 now_pt=datetime(2026, 7, 23, 10, 30, tzinfo=PT),
                                 now_str="x", opts=opts, dry_run=False, resolver=res)
    assert out == (False, "stub")
    assert got["resolver"] is res and got["apply"] is True
    assert got["allow_full_replace"] is False and got["max_moves"] == 5
    assert seen["flags"]["reorder_done_2026-07-23"] is True
