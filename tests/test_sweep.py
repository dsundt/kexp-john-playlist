"""Phase 1: sweep, candidates/commit, retry semantics (fully offline)."""
import csv
import json
import os
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
import requests

import kexp.pipeline as pipeline
from kexp import http
from kexp import ledger as ledger_mod
from kexp.spotify_client import SpotifyClient
from tests.conftest import FakeResponse

PT = ZoneInfo("America/Los_Angeles")

THU = "2026-07-23"
BASE_ENV = {
    "SPOTIFY_CLIENT_ID": "i", "SPOTIFY_CLIENT_SECRET": "s",
    "SPOTIFY_REFRESH_TOKEN": "r", "SPOTIFY_PLAYLIST_ID": "pl",
    "DO_EMAIL": "0", "DO_REORDER": "0", "DO_DEDUPE": "0",
    "JR_SKIP_HOST_CHECK": "1",
    "RELEASE_DATE_SOURCE": "spotify_album",   # keep MusicBrainz out of offline tests
    "MB_ASSIST": "0",
}


def at(day, hh, mm=0):
    y, m, d = (int(x) for x in day.split("-"))
    return datetime(y, m, d, hh, mm, tzinfo=PT)


def make_play(track_id, artist, song, day, hh, mm=0, **extra):
    p = {"play_type": "trackplay", "airdate": at(day, hh, mm).isoformat(),
         "artist": artist, "song": song, "album": "Alb", "track_id": track_id,
         "recording_id": None, "release_id": None, "release_group_id": None,
         "release_date": None, "show_uri": "https://api.kexp.org/v2/shows/1/"}
    p.update(extra)
    return p


def make_track(tid, artist, song):
    return {"uri": f"spotify:track:{tid}", "id": tid, "name": song,
            "artists": [{"name": artist}],
            "album": {"release_date": "1999-05-01", "release_date_precision": "day"},
            "external_ids": {"isrc": f"ISRC{tid}"},
            "external_urls": {"spotify": f"https://open.spotify.com/track/{tid}"}}


class World:
    """URL-routing fake of KEXP + Spotify with injectable failures."""

    def __init__(self):
        self.plays = []          # KEXP play dicts
        self.catalog = []        # spotify track objects searchable
        self.playlist = []       # spotify track objects currently in the playlist
        self.kexp_fail = lambda after_iso: False
        self.search_fail_artists = set()
        self.post_status = 201
        self.post_position = "honor"  # or "end" / "front" (a mis-positioned insert)
        self.post_ok_before_fail = None   # N: the (N+1)th playlist POST fails with 500
        self.snapshot_n = 1
        self.calls = []

    # -- helpers for assertions
    def kexp_calls(self):
        return [c for c in self.calls if "api.kexp.org/v2/plays" in c["url"]]

    def window_starts(self):
        return [c["params"]["airdate_after"] for c in self.kexp_calls()]

    def playlist_posts(self):
        return [c for c in self.calls if c["method"] == "post" and "/tracks" in c["url"]]

    def searches(self):
        return [c for c in self.calls if c["url"].endswith("/v1/search")]

    # -- session interface
    def get(self, url, **kw):
        self.calls.append({"method": "get", "url": url, **kw})
        if "api.kexp.org/v2/plays" in url:
            a = kw["params"]["airdate_after"]
            if self.kexp_fail(a):
                return FakeResponse(502, None, text="bad gateway")
            lo = datetime.fromisoformat(a)
            hi = datetime.fromisoformat(kw["params"]["airdate_before"])
            res = [p for p in self.plays if lo <= datetime.fromisoformat(p["airdate"]) <= hi]
            res.sort(key=lambda p: p["airdate"], reverse=True)
            return FakeResponse(200, {"results": res})
        if url.endswith("/v1/search"):
            q = kw["params"]["q"].lower()
            for art in self.search_fail_artists:
                if art.lower() in q:
                    return FakeResponse(500, None, text="boom")
            items = [t for t in self.catalog
                     if t["artists"][0]["name"].lower() in q and t["name"].lower() in q]
            return FakeResponse(200, {"tracks": {"items": items}})
        if "/tracks" in url:
            return FakeResponse(200, {"items": [{"track": t} for t in self.playlist]})
        if "api.spotify.com/v1/playlists" in url:
            return FakeResponse(200, {"snapshot_id": f"S{self.snapshot_n}"})
        return FakeResponse(200, {})

    def post(self, url, **kw):
        self.calls.append({"method": "post", "url": url, **kw})
        if "accounts.spotify.com/api/token" in url:
            return FakeResponse(200, {"access_token": "tok"})
        if "/tracks" in url:
            ok_posts = len(self.playlist_posts()) - 1   # this call is already logged
            if self.post_status != 201 or (self.post_ok_before_fail is not None
                                           and ok_posts >= self.post_ok_before_fail):
                return FakeResponse(self.post_status if self.post_status != 201 else 500,
                                    None, text="fail")
            by_uri = {t["uri"]: t for t in self.catalog}
            new = [by_uri[u] for u in kw["json"]["uris"]]
            pos = kw["json"].get("position")
            if self.post_position == "front":
                pos = 0
            elif self.post_position == "end" or pos is None:
                pos = len(self.playlist)
            self.playlist = self.playlist[:pos] + new + self.playlist[pos:]
            self.snapshot_n += 1
            return FakeResponse(201, {"snapshot_id": f"S{self.snapshot_n}"})
        return FakeResponse(201, {})

    def put(self, url, **kw):
        self.calls.append({"method": "put", "url": url, **kw})
        return FakeResponse(200, {})

    def delete(self, url, **kw):
        self.calls.append({"method": "delete", "url": url, **kw})
        return FakeResponse(200, {"snapshot_id": "S9"})


@pytest.fixture
def world(tmp_path, monkeypatch):
    """A World in a scratch cwd with a done-backfill seen.json and no sleeping."""
    monkeypatch.chdir(tmp_path)
    nosleep = lambda *_: None  # noqa: E731
    monkeypatch.setitem(http.request_json.__kwdefaults__, "sleep", nosleep)
    monkeypatch.setattr(pipeline._make_search_fn, "__defaults__", (nosleep,))
    monkeypatch.setattr(SpotifyClient.__init__, "__defaults__", (nosleep,))
    os.makedirs("data", exist_ok=True)
    write_seen({"keys": [], "flags": {"backfill_done_range": True}})
    return World()


def write_seen(obj):
    with open("data/seen.json", "w") as f:
        json.dump(obj, f)


def read_seen():
    with open("data/seen.json") as f:
        return json.load(f)


def run(world, now, **env):
    e = dict(BASE_ENV)
    e.update(env)
    return pipeline.main(session=world, env=e, now=now)


def feed_titles():
    import xml.etree.ElementTree as ET
    root = ET.parse("docs/feed.xml").getroot()
    return [i.findtext("title") for i in root.iter("item")]


def csv_rows(day):
    path = f"data/daily/{day}.csv"
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as f:
        return list(csv.DictReader(f))


def add_song(world, tid, artist, song, day, hh, mm=0, in_catalog=True):
    world.plays.append(make_play(tid, artist, song, day, hh, mm))
    if in_catalog:
        world.catalog.append(make_track(f"sp{tid}", artist, song))


# --------------------------------------------------------------------------- #
def test_sweep_finds_play_missed_by_live_window(world):
    add_song(world, "t1", "Band A", "Early Song", THU, 8, 10)   # far outside live window
    add_song(world, "t2", "Band B", "Late Song", THU, 9, 50)    # inside live window
    run(world, at(THU, 10, 6))

    # The live tick (first KEXP call) only looked at 09:36-10:06.
    first = world.kexp_calls()[0]["params"]
    assert first["airdate_after"] == at(THU, 9, 36).isoformat()
    assert at(THU, 8, 10) < datetime.fromisoformat(first["airdate_after"])

    assert feed_titles() == ["Band B — Late Song", "Band A — Early Song"]
    rows = csv_rows(THU)
    assert sorted(r["song"] for r in rows) == ["Early Song", "Late Song"]
    entries = {e["song"]: e for e in ledger_mod.read("data/ledger.jsonl")}
    assert entries["Early Song"]["added_via"] == "sweep"
    assert entries["Late Song"]["added_via"] == "live"
    assert entries["Early Song"]["release_date_source"] == "spotify_album"
    assert entries["Early Song"]["release_date_precision"] == "day"
    assert len(world.playlist) == 2


def test_sweep_gate_and_once_per_day_flag(world):
    add_song(world, "t1", "Band A", "Early Song", THU, 8, 10)
    start = at(THU, 7).isoformat()

    run(world, at(THU, 10, 4))                       # before 10:05 -> no sweep
    assert start not in world.window_starts()
    assert read_seen()["flags"].get(f"sweep_done_{THU}") is None

    run(world, at(THU, 10, 6))                       # sweep runs
    assert world.window_starts().count(start) == 1
    assert read_seen()["flags"][f"sweep_done_{THU}"] is True

    run(world, at(THU, 10, 16))                      # flag set -> not again
    assert world.window_starts().count(start) == 1

    # Weekend / pre-gate checks directly on the gate (no network touched).
    opts = pipeline.options_from_env(BASE_ENV)
    sat = at("2026-07-25", 10, 30)
    assert pipeline.maybe_sweep(None, None, "t", None, None, None, now_pt=sat,
                                opts=opts, dry_run=False)["ran"] is False


def test_sweep_idempotent_second_run_adds_nothing(world):
    add_song(world, "t1", "Band A", "Early Song", THU, 8, 10)
    run(world, at(THU, 10, 6))
    assert len(world.playlist_posts()) == 1
    feed_before = feed_titles()

    # Forced second sweep (bypasses the flag): nothing new anywhere.
    run(world, at(THU, 10, 20), RUN_MODE="sweep")
    assert len(world.playlist_posts()) == 1
    assert feed_titles() == feed_before
    assert len(ledger_mod.read("data/ledger.jsonl")) == 1
    assert len(csv_rows(THU)) == 1


def test_monday_catchup_walks_previous_7_days_feed_silent(world):
    mon = "2026-07-27"
    add_song(world, "t1", "Band A", "Mon Song", mon, 8, 15)
    add_song(world, "t2", "Band B", "Wed Song", "2026-07-22", 8, 30)
    add_song(world, "t3", "Band C", "Fri Song", "2026-07-24", 9, 0)
    run(world, at(mon, 10, 6))

    starts = [s for s in world.window_starts() if s.endswith("T07:00:00-07:00")]
    days = [s[:10] for s in starts]
    # today first, then previous-7-days weekdays oldest-first, then the audit day.
    assert days == [mon, "2026-07-20", "2026-07-21", "2026-07-22",
                    "2026-07-23", "2026-07-24", "2026-07-24"]

    # Feed-silent + CSV-silent for catch-up days: only Monday's own play shows.
    assert feed_titles() == ["Band A — Mon Song"]
    assert [r["song"] for r in csv_rows(mon)] == ["Mon Song"]
    assert csv_rows("2026-07-22") == [] and csv_rows("2026-07-24") == []

    entries = ledger_mod.read("data/ledger.jsonl")
    assert sorted(e["song"] for e in entries) == ["Fri Song", "Mon Song", "Wed Song"]
    assert {e["added_via"] for e in entries} == {"sweep"}
    flags = read_seen()["flags"]
    assert flags[f"catchup_done_{mon}"] is True and flags[f"sweep_done_{mon}"] is True


def test_search_error_not_marked_seen_and_retried_by_sweep(world):
    add_song(world, "t1", "Bad Artist", "Flaky Song", THU, 8, 50)
    world.search_fail_artists = {"Bad Artist"}
    run(world, at(THU, 8, 55))                       # live tick; Spotify 500s
    assert read_seen()["keys"] == []
    assert "spotify_http_500" in open("data/not_found.csv").read()
    assert not os.path.exists("data/ledger.jsonl")

    world.search_fail_artists = set()
    run(world, at(THU, 10, 6))                       # sweep retries and adds
    entries = ledger_mod.read("data/ledger.jsonl")
    assert [(e["song"], e["added_via"]) for e in entries] == [("Flaky Song", "sweep")]
    assert "jr::t1" in read_seen()["keys"]


def test_forced_early_sweep_does_not_mark_scheduled_sweep_done(world):
    add_song(world, "t1", "Band A", "Early Song", THU, 7, 30)
    run(world, at(THU, 8, 0), RUN_MODE="sweep")
    assert f"sweep_done_{THU}" not in read_seen()["flags"]

    add_song(world, "t2", "Band B", "Missed Song", THU, 9, 30)   # after the forced sweep
    run(world, at(THU, 10, 6))                       # live window 09:36+ misses it
    titles = [e["song"] for e in ledger_mod.read("data/ledger.jsonl")]
    assert "Missed Song" in titles
    assert read_seen()["flags"][f"sweep_done_{THU}"] is True


def test_search_error_during_sweep_keeps_sweep_open_until_retry_succeeds(world):
    add_song(world, "t1", "Bad Artist", "Flaky Song", THU, 8, 50)
    world.search_fail_artists = {"Bad Artist"}
    run(world, at(THU, 10, 6))                       # sweep sees a Spotify 500
    assert f"sweep_done_{THU}" not in read_seen()["flags"]
    assert read_seen()["keys"] == []
    assert world.playlist == []

    world.search_fail_artists = set()
    run(world, at(THU, 10, 16))                      # next tick re-sweeps
    assert [e["song"] for e in ledger_mod.read("data/ledger.jsonl")] == ["Flaky Song"]
    assert read_seen()["flags"][f"sweep_done_{THU}"] is True
    assert len(world.playlist) == 1


def test_search_error_during_catchup_leaves_catchup_flag_unset(world):
    mon = "2026-07-27"
    add_song(world, "t1", "Bad Artist", "Flaky Song", "2026-07-22", 8, 30)
    world.search_fail_artists = {"Bad Artist"}
    run(world, at(mon, 10, 6))
    flags = read_seen()["flags"]
    assert f"catchup_done_{mon}" not in flags
    assert f"sweep_done_{mon}" not in flags

    world.search_fail_artists = set()
    run(world, at(mon, 10, 16))
    flags = read_seen()["flags"]
    assert flags[f"catchup_done_{mon}"] is True and flags[f"sweep_done_{mon}"] is True
    assert [e["song"] for e in ledger_mod.read("data/ledger.jsonl")] == ["Flaky Song"]


def test_not_found_is_marked_seen(world):
    add_song(world, "t1", "Nobody", "Missing Song", THU, 8, 0, in_catalog=False)
    run(world, at(THU, 10, 6))
    assert "jr::t1" in read_seen()["keys"]
    assert "not_found" in open("data/not_found.csv").read()
    n = len(world.searches())
    assert n > 0
    run(world, at(THU, 10, 20), RUN_MODE="sweep")    # forced re-sweep
    assert len(world.searches()) == n                # never searched again
    assert world.playlist_posts() == []


def test_kexp_5xx_during_sweep_never_marks_seen_and_no_flag(world):
    add_song(world, "t1", "Band A", "Early Song", THU, 8, 10)
    sweep_start = at(THU, 7).isoformat()
    world.kexp_fail = lambda after: after == sweep_start

    run(world, at(THU, 10, 6))                       # must not raise
    assert read_seen()["keys"] == []
    assert f"sweep_done_{THU}" not in read_seen()["flags"]
    assert not os.path.exists("data/ledger.jsonl")
    assert world.playlist == []

    world.kexp_fail = lambda after: False            # next tick retries and succeeds
    run(world, at(THU, 10, 16))
    assert "jr::t1" in read_seen()["keys"]
    assert read_seen()["flags"][f"sweep_done_{THU}"] is True
    assert len(world.playlist) == 1


def test_post_failure_does_not_mark_seen(world):
    add_song(world, "t1", "Band A", "Song", THU, 9, 50)
    world.post_status = 500
    with pytest.raises(requests.HTTPError):
        run(world, at(THU, 10, 0))
    assert read_seen()["keys"] == []
    assert not os.path.exists("data/ledger.jsonl")
    assert feed_titles() == []
    assert csv_rows(THU) == []
    assert world.playlist == []


def test_live_lookback_is_30_minutes(world):
    assert pipeline.ROLLING_WINDOW_MINUTES == 30
    now = at(THU, 8, 0)
    run(world, now)
    params = world.kexp_calls()[0]["params"]
    after = datetime.fromisoformat(params["airdate_after"])
    before = datetime.fromisoformat(params["airdate_before"])
    assert before == now
    assert before - after == timedelta(minutes=30)
