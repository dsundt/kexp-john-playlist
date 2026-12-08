"""Phase 2: sorted insertion in commit_adds, canary position, anomalies, email (offline)."""
import json
import os
from datetime import datetime, timezone

import pytest
import requests

import kexp.pipeline as pipeline
from kexp import feed as feed_mod
from kexp import http
from kexp import ledger as ledger_mod
from kexp import ordering
from kexp.config import Config
from kexp.release_dates import ReleaseDateResolver
from kexp.spotify_client import SpotifyClient
from tests.conftest import FakeResponse
from tests.test_sweep import (  # noqa: F401  (world is a fixture)
    BASE_ENV, PT, World, add_song, at, make_track, read_seen, run, world)

THU = "2026-07-23"
NOW = at(THU, 10, 6)
MAIL_NOW = at(THU, 10, 30)      # past the 10:10 PT email gate


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
class FakeMB:
    """MusicBrainz stand-in that knows nothing (outage-free)."""
    errored = False

    def recording(self, mbid):
        return None

    def release_group(self, mbid):
        return None

    def isrc_recordings(self, isrc):
        return []

    def artist_earliest(self, mbid):
        return None


class FakePlaylistSession:
    """Spotify POST /tracks with real insert-at-position semantics."""

    def __init__(self, uris):
        self.uris = list(uris)
        self.calls = []
        self.ok_before_fail = None
        self.n = 0

    def _log(self, method, url, kw):
        self.calls.append({"method": method, "url": url, **kw})

    def post(self, url, **kw):
        self._log("post", url, kw)
        if self.ok_before_fail is not None and self.n >= self.ok_before_fail:
            return FakeResponse(500, None, text="boom")
        body = kw["json"]
        assert len(body["uris"]) <= 100
        p = body["position"]
        self.uris[p:p] = body["uris"]
        self.n += 1
        return FakeResponse(201, {"snapshot_id": f"S{self.n}"})

    def put(self, url, **kw):
        self._log("put", url, kw)
        raise AssertionError("PUT must never be used in the add path")

    def posts(self):
        return [c for c in self.calls if c["method"] == "post"]


def item(i, artist, name, date, prec="day"):
    return {"uri": f"spotify:track:{i}", "id": i, "isrc": f"ISRC{i}", "name": name,
            "artist": artist, "album_release_date": date,
            "album_release_date_precision": prec, "album_name": "Alb",
            "album_type": "album", "position": 0}


def cand(i, artist, name, date, kexp=None, album_name="Alb", **over):
    c = {"uri": f"spotify:track:{i}", "id": i, "isrc": f"ISRC{i}", "name": name,
         "artist": artist, "album_release_date": date,
         "album_release_date_precision": None, "album_name": album_name,
         "album_type": "album", "seen_key": f"jr::{i}", "display_artist": artist,
         "display_song": name, "track_url": f"https://open.spotify.com/track/{i}",
         "first_aired_at": "2026-07-23T08:10:00-07:00", "kexp": kexp or {},
         "added_via": "live"}
    c.update(over)
    return c


def state_of(items, resolver):
    for n, it in enumerate(items):
        it["position"] = n
    st = pipeline.PlaylistState("S0", items)
    st.resolver = resolver
    return st


def sorted_items():
    return [item("a", "Aaa", "One", "1960-01-01"), item("b", "Bbb", "Two", "1971-05-01"),
            item("c", "Ccc", "Three", "1971-05-01"), item("d", "Ddd", "Four", "1990-01-01"),
            item("e", "Eee", "Five", "2005-06-01")]


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    nosleep = lambda *_: None  # noqa: E731
    monkeypatch.setitem(http.request_json.__kwdefaults__, "sleep", nosleep)
    monkeypatch.setattr(SpotifyClient.__init__, "__defaults__", (nosleep,))
    pipeline.ensure_dirs()
    feed_mod.ensure_exists(pipeline.FEED_PATH, pipeline.FEED_TITLE, pipeline.FEED_LINK,
                           pipeline.FEED_DESC)
    return Config.from_env(BASE_ENV)


def resolver_for(mode="spotify_album", mb=None):
    return ReleaseDateResolver(mode=mode, mb=mb or FakeMB(),
                               cache_path="data/release_dates.json",
                               overrides_path="data/release_overrides.json")


def commit(cfg, st, cands, sess, seen=None, dry_run=False, sinks=pipeline.LIVE_SINKS):
    seen = set() if seen is None else seen
    n = pipeline.commit_adds(sess, "tok", cfg, st, cands, seen, dry_run=dry_run,
                             sinks=sinks, now_pt=NOW)
    return n, seen


def expected_merge(items, cands, resolver):
    keyed = [(ordering.sort_key(it, resolver.info_for(it)), it["uri"]) for it in items]
    for c in cands:
        keyed.append((ordering.sort_key(c, c["release"]), c["uri"]))
    # stable: existing first, new after equal keys
    return [u for _k, u in sorted(keyed, key=lambda t: t[0])]


# --------------------------------------------------------------------------- #
def test_inserts_land_at_sorted_position_and_equal_merge(env):
    items = sorted_items()
    sess = FakePlaylistSession([it["uri"] for it in items])
    st = state_of(items, resolver_for())
    cands = [cand("n1", "Zzz", "Late", "2015-01-01"),
             cand("n2", "Mmm", "Mid", "1980-03-01"),
             cand("n3", "Ccc", "Same", "1971-05-01"),
             cand("n4", "Yyy", "Old", "1950")]
    n, seen = commit(env, st, cands, sess)

    assert n == 4 and seen == {f"jr::n{i}" for i in range(1, 5)}
    assert sess.uris == ["spotify:track:n4", "spotify:track:a", "spotify:track:b",
                         "spotify:track:n3", "spotify:track:c", "spotify:track:n2",
                         "spotify:track:d", "spotify:track:e", "spotify:track:n1"]
    # In-memory state matches the playlist and has renumbered positions.
    assert [it["uri"] for it in st.items] == sess.uris
    assert [it["position"] for it in st.items] == list(range(9))
    assert st.snapshot_id == f"S{len(sess.posts())}"
    assert [c for c in sess.calls if c["method"] == "put"] == []


def test_several_positions_are_applied_end_first(env):
    items = sorted_items()
    sess = FakePlaylistSession([it["uri"] for it in items])
    st = state_of(items, resolver_for())
    cands = [cand("n2", "Mmm", "Mid", "1980-03-01"), cand("n1", "Zzz", "Late", "2015-01-01"),
             cand("n4", "Yyy", "Old", "1950")]
    commit(env, st, cands, sess)
    positions = [c["json"]["position"] for c in sess.posts()]
    assert positions == [5, 3, 0]
    assert positions == sorted(positions, reverse=True)


def test_more_than_100_at_one_position_are_batched(env):
    items = sorted_items()
    sess = FakePlaylistSession([it["uri"] for it in items])
    st = state_of(items, resolver_for())
    cands = [cand(f"x{i:03d}", f"Art {i:03d}", "Song", "1980-01-01") for i in range(150)]
    commit(env, st, cands, sess)

    sizes = [len(c["json"]["uris"]) for c in sess.posts()]
    assert sorted(sizes) == [50, 100] and all(s <= 100 for s in sizes)
    assert {c["json"]["position"] for c in sess.posts()} == {3}
    want = ["spotify:track:a", "spotify:track:b", "spotify:track:c"] + \
           [f"spotify:track:x{i:03d}" for i in range(150)] + \
           ["spotify:track:d", "spotify:track:e"]
    assert sess.uris == want


def test_ties_land_after_equal_keys(env):
    items = sorted_items()
    sess = FakePlaylistSession([it["uri"] for it in items])
    st = state_of(items, resolver_for())
    # identical (date, artist, title) to existing item "b"
    commit(env, st, [cand("dupkey", "Bbb", "Two", "1971-05-01")], sess)
    assert sess.uris.index("spotify:track:dupkey") == sess.uris.index("spotify:track:b") + 1
    assert sess.posts()[0]["json"]["position"] == 2


def test_original_resolution_moves_remaster_to_original_year(env):
    r = resolver_for("original")
    items = sorted_items()
    sess = FakePlaylistSession([it["uri"] for it in items])
    st = state_of(items, r)
    # Spotify says the 2011 remaster; KEXP knows the 1971 original release.
    c = cand("rm", "Ccd", "Remastered Tune", "2011-01-01", album_name="Deluxe Remaster",
             kexp={"release_date": "1971-05-01", "song": "Remastered Tune", "album": "Orig"})
    commit(env, st, [c], sess)
    assert c["release"]["date"].startswith("1971")
    assert sess.uris.index("spotify:track:rm") == 3            # after the 1971-05 items
    # and it is NOT where the Spotify date (2011) would have put it: the very end.
    assert sess.uris[-1] == "spotify:track:e"


def test_distinct_version_stays_at_its_own_date(env):
    r = resolver_for("original")
    items = sorted_items() + [item("orig", "Fff", "Song", "1965-01-01")]
    items.sort(key=lambda it: ordering.sort_key(it, r.info_for(it)))
    sess = FakePlaylistSession([it["uri"] for it in items])
    st = state_of(items, r)
    c = cand("lv", "Fff", "Song", "2000-01-01", album_name="Live on KEXP",
             kexp={"song": "Song (Live on KEXP)", "album": "Live on KEXP", "is_live": True,
                   "release_date": "2000-06-01"})
    commit(env, st, [c], sess)
    assert c["release"]["version"] == "distinct_version"
    assert c["release"]["date"] == "2000-01-01"
    assert not c["release"]["date"].startswith("1965")
    assert [u.split(":")[-1] for u in sess.uris] == ["a", "orig", "b", "c", "d", "lv", "e"]


def test_mid_plan_failure_commits_earlier_ops_only(env):
    items = sorted_items()
    sess = FakePlaylistSession([it["uri"] for it in items])
    sess.ok_before_fail = 1                                     # 2nd POST fails
    st = state_of(items, resolver_for())
    cands = [cand("lo", "Yyy", "Old", "1950"), cand("mid", "Mmm", "Mid", "1980-03-01"),
             cand("hi", "Zzz", "Late", "2015-01-01")]
    seen = set()
    with pytest.raises(requests.HTTPError):
        commit(env, st, cands, sess, seen=seen)

    # END-first: "hi" (pos 5) committed, then "mid" (pos 3) failed, "lo" never tried.
    assert seen == {"jr::hi"}
    assert [e["spotify_id"] for e in ledger_mod.read(ledger_mod.LEDGER_PATH)] == ["hi"]
    assert "Zzz — Late" in open(pipeline.FEED_PATH, encoding="utf-8").read()
    assert "Mmm" not in open(pipeline.FEED_PATH, encoding="utf-8").read()
    assert sess.uris[-1] == "spotify:track:hi"
    assert [it["uri"] for it in st.items] == sess.uris
    assert [it["position"] for it in st.items] == list(range(6))


def test_ledger_carries_resolved_date_and_anomalies_written_for_real_run(env):
    r = resolver_for("original")
    items = sorted_items()
    sess = FakePlaylistSession([it["uri"] for it in items])
    st = state_of(items, r)
    good = cand("g", "Ggg", "Good", "2011-01-01", kexp={"release_date": "1971-02-03"})
    nodate = cand("nd", "Hhh", "Undated", "")
    commit(env, st, [good, nodate], sess)

    entries = {e["spotify_id"]: e for e in ledger_mod.read(ledger_mod.LEDGER_PATH)}
    assert entries["g"]["release_date"] == "1971-02-03"
    assert entries["g"]["release_date_source"] == "kexp"
    assert entries["g"]["release_date_precision"] == "day"
    assert entries["g"]["release_version"] == "original"
    assert entries["nd"]["release_date"] is None or entries["nd"]["release_date_source"]

    logged = ledger_mod.read(pipeline.ANOMALIES_PATH)
    assert [a["spotify_id"] for a in logged] == ["nd"]
    assert "date_missing" in logged[0]["anomalies"]
    assert r.new_anomalies == []                                # cleared after recording


def test_dry_run_writes_no_anomalies_ledger_or_posts(env):
    r = resolver_for("original")
    items = sorted_items()
    sess = FakePlaylistSession([it["uri"] for it in items])
    st = state_of(items, r)
    nodate = cand("nd", "Hhh", "Undated", "")
    n, seen = commit(env, st, [nodate], sess, dry_run=True)
    assert n == 1 and seen == {"jr::nd"}
    assert sess.calls == []
    assert not os.path.exists(pipeline.ANOMALIES_PATH)
    assert not os.path.exists(ledger_mod.LEDGER_PATH)
    assert not os.path.exists("data/release_dates.json")
    assert len(st.items) == 6                                   # in-memory plan still tracked


def test_no_state_falls_back_without_network(env):
    sess = FakePlaylistSession([])
    c = cand("solo", "Aaa", "Alone", "1999-01-01")
    n = pipeline.commit_adds(sess, "tok", env, None, [c], set(), dry_run=True,
                             sinks=pipeline.LIVE_SINKS, now_pt=NOW)
    assert n == 1 and c["release"]["source"] == "spotify_album"


# --------------------------------------------------------------------------- #
# Email section
# --------------------------------------------------------------------------- #
class FakeSMTP:
    sent = []

    def __init__(self, *a, **k):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def ehlo(self):
        pass

    def starttls(self):
        pass

    def login(self, *a):
        pass

    def send_message(self, msg):
        FakeSMTP.sent.append(msg)


def _email_cfg():
    e = dict(BASE_ENV, DO_EMAIL="1", SMTP_HOST="h", SMTP_USERNAME="u", SMTP_PASSWORD="p",
             MAIL_FROM="f@x", MAIL_TO="t@x")
    return Config.from_env(e)


def _anomaly(sid, logged_at):
    return {"spotify_id": sid, "artist": f"Art {sid}", "song": f"Song {sid}",
            "anomalies": ["sources_disagree"], "date": "1971", "source": "mb_recording",
            "logged_at": logged_at}


def test_daily_email_includes_todays_anomalies_only(env):
    FakeSMTP.sent = []
    pipeline.daily_log_append(NOW.date(), "A", "S", "u", "id1", now_pt=MAIL_NOW)
    today_utc = MAIL_NOW.astimezone(timezone.utc).isoformat()
    ledger_mod.append(pipeline.ANOMALIES_PATH, [
        _anomaly("t1", today_utc),
        _anomaly("old", "2026-07-22T15:00:00+00:00")])
    opts = pipeline.options_from_env(BASE_ENV)
    sent, why = pipeline.maybe_send_email(_email_cfg(), {"keys": [], "flags": {}}, [],
                                          now_pt=MAIL_NOW, opts=opts, smtp_factory=FakeSMTP)
    assert sent, why
    body = FakeSMTP.sent[0].get_content()
    assert "Release dates — needs a look" in body
    assert "- Art t1 — Song t1: sources_disagree (1971, mb_recording)" in body
    assert "Art old" not in body


def test_daily_email_without_anomaly_file_has_no_section(env):
    FakeSMTP.sent = []
    pipeline.daily_log_append(NOW.date(), "A", "S", "u", "id1", now_pt=MAIL_NOW)
    opts = pipeline.options_from_env(BASE_ENV)
    sent, _ = pipeline.maybe_send_email(_email_cfg(), {"keys": [], "flags": {}}, [],
                                        now_pt=MAIL_NOW, opts=opts, smtp_factory=FakeSMTP)
    assert sent
    assert "needs a look" not in FakeSMTP.sent[0].get_content()


# --------------------------------------------------------------------------- #
# Through main(): sorted insert, canary at a middle position, dry-run plan
# --------------------------------------------------------------------------- #
def dated(tid, artist, song, date):
    t = make_track(tid, artist, song)
    t["album"] = {"release_date": date, "release_date_precision": "day"}
    return t


def seed_sorted_playlist(world):
    world.playlist = [dated("p1", "Pa", "S1", "1980-01-01"), dated("p2", "Pb", "S2", "1990-01-01"),
                      dated("p3", "Pc", "S3", "2005-01-01"), dated("p4", "Pd", "S4", "2010-01-01")]
    world.catalog.extend(world.playlist)


def test_main_sweep_inserts_sorted_without_put(world):
    seed_sorted_playlist(world)
    add_song(world, "t1", "Band A", "Early Song", THU, 8, 10)      # 1999-05-01 -> position 2
    run(world, NOW)
    assert [t["id"] for t in world.playlist] == ["p1", "p2", "spt1", "p3", "p4"]
    assert [c for c in world.calls if c["method"] == "put"] == []
    assert world.playlist_posts()[0]["json"]["position"] == 2


def test_canary_passes_at_a_middle_position(world, capsys):
    from tests.test_recovery import DAYS, REC, seed_week
    seed_week(world)
    seed_sorted_playlist(world)
    from tests.test_recovery import NOW as RNOW
    run(world, RNOW, RECOVER_CANARY="1", **REC)
    assert [t["id"] for t in world.playlist] == ["p1", "p2", "spt0", "p3", "p4"]
    assert world.playlist_posts()[0]["json"]["position"] == 2
    assert "canary OK" in capsys.readouterr().out
    assert read_seen()["keys"] == ["jr::t0"]
    assert DAYS


def test_canary_with_only_an_append_candidate_is_unverifiable(world, capsys):
    from tests.test_recovery import DAYS, NOW as RNOW, REC, plan
    world.playlist = [dated("p1", "Pa", "S1", "1980-01-01")]
    add_song(world, "t0", "Artist A", "Tune A", DAYS[0], 8, 30)    # 1999 -> sorts last
    run(world, RNOW, RECOVER_CANARY="1", **REC)
    out = capsys.readouterr().out
    assert world.playlist_posts() == []
    assert "canary cannot verify positional insertion" in out
    assert "canary OK" not in out
    assert plan()["canary"] == "unverifiable"
    assert read_seen()["keys"] == []
    assert not read_seen()["flags"].get(f"recover_done_{DAYS[0]}")


def test_canary_skips_append_candidate_and_verifies_a_middle_one(world, capsys):
    from tests.test_recovery import DAYS, NOW as RNOW, REC, plan
    from tests.test_sweep import make_play
    world.playlist = [dated("p1", "Pa", "S1", "1980-01-01")]
    add_song(world, "t0", "Artist A", "Tune A", DAYS[0], 8, 30)    # 1999 -> end
    world.plays.append(make_play("t1", "Artist B", "Tune B", DAYS[0], 9, 0))
    world.catalog.append(dated("spt1", "Artist B", "Tune B", "1970-01-01"))   # -> front
    run(world, RNOW, RECOVER_CANARY="1", **REC)
    assert [t["id"] for t in world.playlist] == ["spt1", "p1"]
    posts = world.playlist_posts()
    assert len(posts) == 1 and posts[0]["json"]["position"] == 0
    assert "canary OK" in capsys.readouterr().out
    assert plan()["canary"] == "ok"
    assert read_seen()["keys"] == ["jr::t1"]


def test_canary_aborts_when_fake_inserts_at_end_instead(world, monkeypatch):
    from kexp import alerting
    from tests.test_recovery import REC, seed_week
    from tests.test_recovery import NOW as RNOW
    seed_week(world)
    seed_sorted_playlist(world)
    world.post_position = "end"
    sent = []
    monkeypatch.setattr(alerting, "send_failure_email",
                        lambda config, *, subject, body, **kw: sent.append((subject, body)))
    with pytest.raises(RuntimeError, match="intended position 2"):
        run(world, RNOW, RECOVER_CANARY="1", **REC)
    assert any("CANARY" in s for s, _b in sent)
    assert read_seen()["keys"] == []
    assert not os.path.exists("data/ledger.jsonl")


def test_recovery_dry_run_plan_has_dates_and_positions_and_writes_nothing_else(world):
    from tests.test_recovery import REC, plan, seed_week
    from tests.test_recovery import NOW as RNOW
    seed_week(world)
    seed_sorted_playlist(world)
    run(world, RNOW, DO_SPOTIFY_ADDS="0", **REC)
    songs = plan()["songs"]
    assert len(songs) == 5
    s0 = songs[0]
    assert s0["release_date"] == "1999-05-01" and s0["release_date_source"] == "spotify_album"
    assert s0["version"] is None and s0["planned_position"] == 2   # spotify_album mode
    assert not os.path.exists("data/release_dates.json")
    assert not os.path.exists("data/release_anomalies.jsonl")
    assert not os.path.exists("data/ledger.jsonl")
    assert world.playlist_posts() == []
