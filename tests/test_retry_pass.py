"""Standing retry queue pass: run_retry_pass + main wiring (fully offline).

Matching is scripted by monkeypatching `pipeline.search_match`, so these tests
do not depend on matcher internals; Spotify/KEXP are the URL-routing World of
tests/test_sweep.py (extended with GET /v1/tracks/{id} and a per-uri POST
failure). Every test here exercises code that did not exist at HEAD
(run_retry_pass, _fetch_track, the queue wiring in main/process_window), so it
fails there with an AttributeError / missing-module error.
"""
import csv
import json
import os
from datetime import timedelta

import pytest
import requests

import kexp.pipeline as pipeline
from kexp import feed as feed_mod
from kexp import ledger as ledger_mod
from kexp.config import Config
from kexp.matching import fold_key
from kexp.release_dates import ReleaseDateResolver
from kexp.retry_queue import RetryQueue
from kexp.spotify_client import SpotifyClient
from tests.conftest import FakeResponse
from tests.test_sweep import (BASE_ENV, World, add_song, at, feed_titles,  # noqa: F401
                              make_track, read_seen, run, world)

THU = "2026-07-23"
NOW = at(THU, 10, 30)
DUE = (NOW - timedelta(hours=1)).isoformat()


# --------------------------------------------------------------------------- #
# Harness
# --------------------------------------------------------------------------- #
class RWorld(World):
    """World + GET /v1/tracks/{id} + POSTs that fail for chosen uris."""

    def __init__(self):
        super().__init__()
        self.fail_post_uris = set()

    def get(self, url, **kw):
        if "/v1/tracks/" in url:
            self.calls.append({"method": "get", "url": url, **kw})
            tid = url.rsplit("/", 1)[1]
            for t in self.catalog:
                if t["id"] == tid:
                    return FakeResponse(200, t)
            return FakeResponse(404, None, text="nope")
        return super().get(url, **kw)

    def post(self, url, **kw):
        if ("/tracks" in url and "accounts.spotify.com" not in url
                and self.fail_post_uris & set(kw["json"]["uris"])):
            self.calls.append({"method": "post", "url": url, **kw})
            return FakeResponse(500, None, text="fail")
        return super().post(url, **kw)

    def track_gets(self):
        return [c["url"] for c in self.calls if "/v1/tracks/" in c["url"]]


@pytest.fixture
def rw(world):          # `world` sets up the scratch cwd, data/ and no-sleep patches
    return RWorld()


def trk(tid, artist, song, date="1999-05-01"):
    t = make_track(tid, artist, song)
    t["album"] = {"release_date": date, "release_date_precision": "day"}
    return t


def _result(track, confidence, score, reason, layer="L2"):
    return {"track": track, "confidence": confidence, "score": score, "reason": reason,
            "detail": "", "layer": layer, "layers_tried": [layer],
            "requests": {"spotify": 1, "mb": 0}}


def high(track, reason="exact_title"):
    return _result(track, "high", 1.0, reason)


def review(track, reason="missing_co_artist"):
    return _result(track, "review", 0.8, reason)


NONE = _result(None, "none", 0.0, "no_candidates", layer=None)


class Matcher:
    """Scripted stand-in for kexp.matching.search_match."""

    def __init__(self):
        self.script = {}     # (artist, song) -> result dict | Exception
        self.calls = []

    def __call__(self, search_fn, artist, song, *, assist=None, recording_id=None, **kw):
        self.calls.append({"artist": artist, "song": song, "assist": assist,
                           "recording_id": recording_id})
        r = self.script.get((artist, song), NONE)
        if isinstance(r, Exception):
            raise r
        return r

    def songs(self):
        return [c["song"] for c in self.calls]


@pytest.fixture
def matcher(monkeypatch):
    m = Matcher()
    monkeypatch.setattr(pipeline, "search_match", m)
    return m


def listing():
    out = set()
    for dp, _dn, fn in os.walk("."):
        for f in fn:
            out.add(os.path.relpath(os.path.join(dp, f), "."))
    return out


def seed(entries, *, historic_released=False):
    """Write data/retry_queue.json with every entry due an hour ago."""
    q = RetryQueue()
    q.meta["historic_released"] = historic_released
    for e in entries:
        q.enqueue(e["artist"], e["song"], now=NOW - timedelta(days=3),
                  airdate=e.get("airdate", (NOW - timedelta(days=3)).isoformat()),
                  status=e.get("status", "pending"), best_candidate=e.get("best"),
                  source=e.get("source", "live"), recording_id=e.get("recording_id"))
        ent = q.entries[fold_key(e["artist"], e["song"])]
        ent["next_retry_at"] = e.get("next_retry_at", DUE)
        ent["attempts"] = e.get("attempts", 0)
    q.save(pipeline.RETRY_QUEUE_PATH)


def load_q():
    return RetryQueue.load(pipeline.RETRY_QUEUE_PATH,
                           not_found_path=pipeline.LOG_NOT_FOUND, now=NOW)


def make_all_due():
    q = load_q()
    for e in q.entries.values():
        e["next_retry_at"] = DUE
    q.save(pipeline.RETRY_QUEUE_PATH)


def K(artist, song):
    return fold_key(artist, song)


def ctx(w):
    config = Config.from_env(dict(BASE_ENV))
    token = "tok"
    snap, items = SpotifyClient(w, config).fetch_playlist(token)
    state = pipeline.PlaylistState(snap, items)
    state.resolver = ReleaseDateResolver(mode="spotify_album")
    return token, config, state, pipeline.build_membership(state.items)


def retry_pass(w, **kw):
    token, config, state, membership = ctx(w)
    kw.setdefault("now_pt", NOW)
    kw.setdefault("dry_run", False)
    return pipeline.run_retry_pass(w, token, config, state, membership, **kw)


def setup_outputs():
    pipeline.ensure_dirs()
    feed_mod.ensure_exists(pipeline.FEED_PATH, pipeline.FEED_TITLE, pipeline.FEED_LINK,
                           pipeline.FEED_DESC)


def near_miss_rows():
    if not os.path.exists(pipeline.NEAR_MISSES_PATH):
        return []
    with open(pipeline.NEAR_MISSES_PATH, encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))


# --------------------------------------------------------------------------- #
# Dry run
# --------------------------------------------------------------------------- #
def test_manual_dry_run_writes_only_retry_plan_and_leaves_queue_unchanged(rw, matcher):
    a = trk("spAAAAAAAAAA", "Band A", "Song A")
    rw.catalog.append(a)
    rw.playlist = [trk("spMIDMIDMIDM", "Mid", "Mid Song", "2005-01-01")]
    seed([{"artist": "Band A", "song": "Song A"}, {"artist": "Nobody", "song": "Nothing"}])
    matcher.script[("Band A", "Song A")] = high(a)
    before = listing()
    qbytes = open(pipeline.RETRY_QUEUE_PATH, "rb").read()

    s = retry_pass(rw, dry_run=True, manual=True)

    assert listing() - before == {os.path.join("data", "retry_plan.json")}
    assert before - listing() == set()
    assert open(pipeline.RETRY_QUEUE_PATH, "rb").read() == qbytes
    assert rw.playlist_posts() == []
    assert [c for c in rw.calls if c["method"] in ("put", "delete")] == []
    assert s["processed"] == 2 and s["added"] == 0 and s["none"] == 1

    with open("data/retry_plan.json") as f:
        plan = json.load(f)
    assert plan["dry_run"] is True
    by_song = {e["song"]: e for e in plan["entries"]}
    assert by_song["Song A"]["status"] == "would_add"
    assert by_song["Song A"]["candidate"]["spotify_id"] == "spAAAAAAAAAA"
    assert by_song["Song A"]["planned_position"] == 0       # 1999 sorts before 2005
    assert by_song["Nothing"]["status"] == "none"


def test_non_manual_dry_run_touches_nothing_at_all(rw, matcher):
    seed([{"artist": "Nobody", "song": "Nothing"}])
    before = listing()
    qbytes = open(pipeline.RETRY_QUEUE_PATH, "rb").read()
    s = retry_pass(rw, dry_run=True, manual=False)
    assert listing() == before
    assert open(pipeline.RETRY_QUEUE_PATH, "rb").read() == qbytes
    assert s["processed"] == 1 and "entries" not in s


# --------------------------------------------------------------------------- #
# Live pass: insert, resolve only confirmed inserts
# --------------------------------------------------------------------------- #
def test_live_pass_resolves_only_entries_whose_insert_succeeded(rw, matcher):
    setup_outputs()
    mid = trk("spMIDMIDMIDM", "Mid", "Mid Song", "2000-01-01")
    a = trk("spAAAAAAAAAA", "Band A", "Song A", "1990-01-01")   # planned before mid
    b = trk("spBBBBBBBBBB", "Band B", "Song B", "2010-01-01")   # planned after mid
    rw.catalog += [a, b]
    rw.playlist = [mid]
    seed([{"artist": "Band A", "song": "Song A"}, {"artist": "Band B", "song": "Song B"},
          {"artist": "Nobody", "song": "Nothing"}])
    matcher.script[("Band A", "Song A")] = high(a)
    matcher.script[("Band B", "Song B")] = high(b)
    rw.fail_post_uris = {a["uri"]}

    with pytest.raises(requests.HTTPError):
        retry_pass(rw)

    # B (applied first, from the end of the playlist) landed; A's POST failed.
    assert [t["id"] for t in rw.playlist] == ["spMIDMIDMIDM", "spBBBBBBBBBB"]
    q = load_q()            # the queue was saved although commit_adds raised
    assert K("Band B", "Song B") not in q.entries
    assert K("Band A", "Song A") in q.entries
    assert q.entries[K("Band A", "Song A")]["attempts"] == 1      # backed off, kept
    assert q.entries[K("Nobody", "Nothing")]["attempts"] == 1
    assert [e["song"] for e in ledger_mod.read("data/ledger.jsonl")] == ["Song B"]
    assert not any(k.startswith("retry::") for k in read_seen()["keys"])

    rw.fail_post_uris = set()
    make_all_due()
    s = retry_pass(rw)
    assert s["added"] == 1
    assert [t["id"] for t in rw.playlist] == ["spAAAAAAAAAA", "spMIDMIDMIDM", "spBBBBBBBBBB"]
    assert K("Band A", "Song A") not in load_q().entries
    assert K("Nobody", "Nothing") in load_q().entries     # never dropped


def test_already_present_is_resolved_without_a_post(rw, matcher):
    a = trk("spAAAAAAAAAA", "Band A", "Song A")
    rw.catalog.append(a)
    rw.playlist = [a]
    seed([{"artist": "Band A", "song": "Song A"}])
    matcher.script[("Band A", "Song A")] = high(a)

    s = retry_pass(rw)

    assert s["already_present"] == 1 and s["added"] == 0 and s["resolved"] == 1
    assert rw.playlist_posts() == []
    assert load_q().entries == {}
    assert not os.path.exists("data/ledger.jsonl")


def test_accept_override_fetches_the_track_and_inserts_it(rw, matcher):
    a = trk("spACCEPT0001", "Odd Band", "Odd Song")
    rw.catalog.append(a)
    seed([{"artist": "Odd Band", "song": "Odd Song"}])
    with open(pipeline.MATCH_OVERRIDES_PATH, "w") as f:
        json.dump({"Odd Band|Odd Song": {"accept": "spACCEPT0001"}}, f)
    q = load_q()
    q.entries[K("Odd Band", "Odd Song")]["next_retry_at"] = (NOW + timedelta(days=9)).isoformat()
    q.save(pipeline.RETRY_QUEUE_PATH)             # not due: only the override forces it

    s = retry_pass(rw, manual=True)

    assert matcher.calls == []                    # the override replaces matching
    assert rw.track_gets() == ["https://api.spotify.com/v1/tracks/spACCEPT0001"]
    assert [t["id"] for t in rw.playlist] == ["spACCEPT0001"]
    assert s["added"] == 1 and load_q().entries == {}
    assert s["entries"][0]["reason"] == "owner_accept"


def test_reject_override_resolves_the_entry_without_matching(rw, matcher):
    seed([{"artist": "Odd Band", "song": "Odd Song"}, {"artist": "Band A", "song": "Song A"}])
    with open(pipeline.MATCH_OVERRIDES_PATH, "w") as f:
        json.dump({"Odd Band|Odd Song": {"reject": True}}, f)

    s = retry_pass(rw)

    assert s["rejected"] == 1 and s["resolved"] == 1
    assert matcher.songs() == ["Song A"]
    assert list(load_q().entries) == [K("Band A", "Song A")]


# --------------------------------------------------------------------------- #
# Review handling
# --------------------------------------------------------------------------- #
def test_review_is_relogged_only_when_the_candidate_changes(rw, matcher):
    x = trk("spXXXXXXXXXX", "Band A", "Song A (Sometimes)")
    y = trk("spYYYYYYYYYY", "Band A", "Song A (Live)")
    seed([{"artist": "Band A", "song": "Song A"}])
    matcher.script[("Band A", "Song A")] = review(x)

    s = retry_pass(rw)
    assert s["review"] == 1
    e = load_q().entries[K("Band A", "Song A")]
    assert e["status"] == "review" and e["attempts"] == 1
    assert e["best_candidate"]["spotify_id"] == "spXXXXXXXXXX"
    rows = near_miss_rows()
    assert [(r["artist"], r["song"], r["spotify_id"], r["reason"]) for r in rows] == [
        ("Band A", "Song A", "spXXXXXXXXXX", "missing_co_artist")]
    assert rows[0]["candidate"] == "Band A — Song A (Sometimes)"

    make_all_due()
    retry_pass(rw)                                    # same candidate -> no new row
    assert len(near_miss_rows()) == 1
    assert load_q().entries[K("Band A", "Song A")]["attempts"] == 2

    matcher.script[("Band A", "Song A")] = review(y)
    make_all_due()
    retry_pass(rw)                                    # candidate changed -> logged again
    assert [r["spotify_id"] for r in near_miss_rows()] == ["spXXXXXXXXXX", "spYYYYYYYYYY"]
    assert rw.playlist_posts() == []                  # review is never inserted


def test_none_keeps_the_entry_pending_and_backs_it_off(rw, matcher):
    seed([{"artist": "Nobody", "song": "Nothing", "status": "review"}])
    s = retry_pass(rw)
    assert s["none"] == 1
    e = load_q().entries[K("Nobody", "Nothing")]
    assert e["status"] == "pending" and e["attempts"] == 1
    assert e["last_tried"] == NOW.isoformat()
    assert e["next_retry_at"] == (NOW + timedelta(days=1)).isoformat()
    assert s["due_remaining"] == 0


# --------------------------------------------------------------------------- #
# Historic gate, feed rules, bounds, canary
# --------------------------------------------------------------------------- #
def test_historic_entries_wait_for_the_manual_release(rw, matcher):
    seed([{"artist": "Old Band", "song": "Old Song", "source": "not_found_csv"},
          {"artist": "Live Band", "song": "Live Song", "source": "live"}])

    s = retry_pass(rw)                                # live tick: historic skipped
    assert matcher.songs() == ["Live Song"] and s["processed"] == 1
    assert load_q().meta["historic_released"] is False
    assert s["queue"]["historic"] == 1

    make_all_due()
    retry_pass(rw, manual=True, dry_run=True)         # dry run never releases
    assert load_q().meta["historic_released"] is False

    retry_pass(rw, manual=True, canary=True)          # canary never releases
    assert load_q().meta["historic_released"] is False

    del matcher.calls[:]
    make_all_due()
    s = retry_pass(rw, manual=True)                   # real manual run: historic included
    assert sorted(matcher.songs()) == ["Live Song", "Old Song"] and s["processed"] == 2
    assert load_q().meta["historic_released"] is True

    q = load_q()                                      # now live ticks work historic too
    q.enqueue("Older", "Older Song", now=NOW - timedelta(days=9), source="not_found_csv")
    q.entries[K("Older", "Older Song")]["next_retry_at"] = DUE
    q.save(pipeline.RETRY_QUEUE_PATH)
    del matcher.calls[:]
    retry_pass(rw)
    assert "Older Song" in matcher.songs()


def test_historic_inserts_are_feed_silent_and_todays_follow_live_rules(rw, matcher):
    setup_outputs()
    today = trk("spTODAYTODAY", "Today Band", "Today Song", "1991-01-01")
    old = trk("spOLDOLDOLD1", "Old Band", "Old Song", "1992-01-01")
    rw.catalog += [today, old]
    seed([{"artist": "Today Band", "song": "Today Song", "airdate": at(THU, 8, 5).isoformat()},
          {"artist": "Old Band", "song": "Old Song", "airdate": at("2026-07-20", 8, 5).isoformat()}])
    matcher.script[("Today Band", "Today Song")] = high(today)
    matcher.script[("Old Band", "Old Song")] = high(old)

    s = retry_pass(rw)

    assert s["added"] == 2 and load_q().entries == {}
    assert feed_titles() == ["Today Band — Today Song"]
    with open(f"data/daily/{THU}.csv", encoding="utf-8") as f:
        assert [r["song"] for r in csv.DictReader(f)] == ["Today Song"]
    entries = ledger_mod.read("data/ledger.jsonl")
    assert sorted((e["song"], e["added_via"]) for e in entries) == [
        ("Old Song", "retry"), ("Today Song", "retry")]
    assert {t["id"] for t in rw.playlist} == {"spTODAYTODAY", "spOLDOLDOLD1"}


def test_retry_max_bounds_the_batch(rw, matcher):
    seed([{"artist": f"Band {i}", "song": f"Song {i}"} for i in range(5)])
    s = retry_pass(rw, retry_max=2)
    assert s["processed"] == 2 and len(matcher.calls) == 2
    assert s["due_remaining"] == 3
    s = retry_pass(rw, retry_max=0)
    assert s["processed"] == 0 and len(matcher.calls) == 2


def test_canary_inserts_exactly_one_verifies_and_stops(rw, matcher):
    setup_outputs()
    late = trk("spLATELATELA", "Late", "Late Song", "2015-01-01")
    a = trk("spAAAAAAAAAA", "Band A", "Song A", "2000-01-01")
    b = trk("spBBBBBBBBBB", "Band B", "Song B", "2001-01-01")
    rw.catalog += [a, b]
    rw.playlist = [late]
    seed([{"artist": "Band A", "song": "Song A"}, {"artist": "Band B", "song": "Song B"}])
    matcher.script[("Band A", "Song A")] = high(a)
    matcher.script[("Band B", "Song B")] = high(b)

    s = retry_pass(rw, manual=True, canary=True)

    assert len(rw.playlist_posts()) == 1 and len(rw.playlist) == 2
    assert s["canary"] == "ok" and s["added"] == 1
    q = load_q()
    assert len(q.entries) == 1                       # the other candidate is untouched
    left = next(iter(q.entries.values()))
    assert left["attempts"] == 0 and left["next_retry_at"] == DUE
    assert q.meta["historic_released"] is False
    with open("data/retry_plan.json") as f:
        assert json.load(f)["canary"] == "ok"


def test_canary_without_a_verifiable_position_inserts_nothing(rw, matcher):
    a = trk("spAAAAAAAAAA", "Band A", "Song A")
    rw.catalog.append(a)                              # empty playlist: only an append
    seed([{"artist": "Band A", "song": "Song A"}])
    matcher.script[("Band A", "Song A")] = high(a)
    s = retry_pass(rw, manual=True, canary=True)
    assert s["canary"] == "unverifiable" and rw.playlist_posts() == []
    assert K("Band A", "Song A") in load_q().entries


# --------------------------------------------------------------------------- #
# Failure isolation
# --------------------------------------------------------------------------- #
def test_search_error_keeps_the_entry_and_pauses_it_without_an_attempt(rw, matcher):
    seed([{"artist": "Band A", "song": "Song A"}, {"artist": "Band B", "song": "Song B"}])
    before = load_q().entries[K("Band A", "Song A")]
    matcher.script[("Band A", "Song A")] = requests.HTTPError(
        "500", response=FakeResponse(500, None, text="boom"))

    s = retry_pass(rw)

    assert s["errors"] == 1 and s["none"] == 1
    after = load_q().entries[K("Band A", "Song A")]
    assert after["attempts"] == before["attempts"] == 0       # not counted as a try
    assert after["status"] == before["status"]
    assert after["next_retry_at"] == (NOW + timedelta(days=1)).isoformat()
    assert s["due_remaining"] == 0                    # cooling down, due again tomorrow


def test_mb_outage_falls_through_to_spotify_only_matching(rw):
    """Real matcher + an assist whose every call raises: the play still matches."""
    a = trk("spAAAAAAAAAA", "Band A", "Song A")
    rw.catalog.append(a)
    seed([{"artist": "Band A", "song": "Song A", "recording_id": "rec-1"}])

    class DeadAssist:
        calls = 0

        def lookup(self, *a, **kw):
            DeadAssist.calls += 1
            raise RuntimeError("musicbrainz is down")

    s = retry_pass(rw, assist=DeadAssist())

    assert DeadAssist.calls >= 1                      # it WAS consulted (recording id given)
    assert s["added"] == 1 and s["errors"] == 0
    assert [t["id"] for t in rw.playlist] == ["spAAAAAAAAAA"]
    assert load_q().entries == {}


def test_recording_id_and_assist_are_passed_to_the_matcher(rw, matcher):
    seed([{"artist": "Band A", "song": "Song A", "recording_id": "rec-9"}])
    marker = object()
    retry_pass(rw, assist=marker)
    assert matcher.calls == [{"artist": "Band A", "song": "Song A", "assist": marker,
                              "recording_id": "rec-9"}]


# --------------------------------------------------------------------------- #
# main() wiring
# --------------------------------------------------------------------------- #
def test_main_retry_mode_dry_run_end_to_end(rw, matcher):
    a = trk("spAAAAAAAAAA", "Band A", "Song A")
    rw.catalog.append(a)
    seed([{"artist": "Band A", "song": "Song A", "source": "not_found_csv"}])
    matcher.script[("Band A", "Song A")] = high(a)
    before = listing()

    counts = run(rw, NOW, RUN_MODE="retry", DO_SPOTIFY_ADDS="0")

    assert listing() - before == {os.path.join("data", "retry_plan.json")}
    assert before - listing() == set()
    assert rw.playlist_posts() == [] and rw.playlist == []
    assert counts["retry"]["processed"] == 1 and "entries" not in counts["retry"]
    with open("data/retry_plan.json") as f:
        plan = json.load(f)
    assert plan["dry_run"] is True and plan["entries"][0]["status"] == "would_add"
    assert K("Band A", "Song A") in load_q().entries


def test_main_retry_mode_live_run_inserts_releases_history_and_bounds(rw, matcher):
    tracks = [trk(f"spLIVE00000{i}", f"Band {i}", f"Song {i}", f"199{i}-01-01")
              for i in range(3)]
    rw.catalog += tracks
    seed([{"artist": f"Band {i}", "song": f"Song {i}", "source": "not_found_csv"}
          for i in range(3)])
    for i, t in enumerate(tracks):
        matcher.script[(f"Band {i}", f"Song {i}")] = high(t)

    counts = run(rw, NOW, RUN_MODE="retry", RETRY_MAX="2")

    assert counts["retry"]["processed"] == 2 and counts["retry"]["added"] == 2
    assert len(rw.playlist) == 2
    q = load_q()
    assert len(q.entries) == 1 and q.meta["historic_released"] is True
    hb = json.load(open("data/heartbeat.json"))
    assert hb["retry_queue"]["total"] == 1
    assert os.path.exists("data/retry_plan.json")
    assert not os.path.exists("docs/feed.xml")        # historic -> feed-silent


def test_recovery_and_retry_together_exit_1(rw, matcher):
    with pytest.raises(SystemExit) as e:
        run(rw, NOW, RUN_MODE="retry", RECOVER_FROM="2026-07-13")
    assert e.value.code == 1
    assert rw.calls == []


def test_normal_tick_runs_the_retry_pass_after_the_sweep(rw, matcher, monkeypatch):
    a = trk("spAAAAAAAAAA", "Band A", "Song A", "1990-01-01")
    rw.catalog.append(a)
    seed([{"artist": "Band A", "song": "Song A"}])
    matcher.script[("Band A", "Song A")] = high(a)
    order = []
    real_sweep, real_pass = pipeline.maybe_sweep, pipeline.run_retry_pass
    monkeypatch.setattr(pipeline, "maybe_sweep",
                        lambda *a_, **k: (order.append("sweep"), real_sweep(*a_, **k))[1])
    monkeypatch.setattr(pipeline, "run_retry_pass",
                        lambda *a_, **k: (order.append("retry"), real_pass(*a_, **k))[1])

    counts = run(rw, at(THU, 10, 6))

    assert order == ["sweep", "retry"]
    assert counts["retry"]["added"] == 1 and "entries" not in counts["retry"]
    assert [t["id"] for t in rw.playlist] == ["spAAAAAAAAAA"]
    assert load_q().entries == {}
    assert json.load(open("data/heartbeat.json"))["retry_queue"]["total"] == 0


def test_a_failing_retry_pass_does_not_abort_the_tick(rw, matcher, monkeypatch):
    add_song(rw, "t1", "Band L", "Live Song", THU, 8, 50)     # a normal live add
    matcher.script[("Band L", "Live Song")] = high(rw.catalog[0])

    def boom(*a, **k):
        raise RuntimeError("queue exploded")

    monkeypatch.setattr(pipeline, "run_retry_pass", boom)

    counts = run(rw, at(THU, 8, 55))                  # must not raise

    assert "RuntimeError: queue exploded" in counts["retry"]["error"]
    assert counts["spotify_added"] == 1
    assert [t["id"] for t in rw.playlist] == ["spt1"]
    keys = read_seen()["keys"]
    assert "jr::t1" in keys and not any(k.startswith("retry::") for k in keys)
    assert os.path.exists("data/heartbeat.json")


def test_dry_tick_skips_the_retry_pass(rw, matcher, monkeypatch):
    def boom(*a, **k):
        raise AssertionError("retry pass must not run in a dry tick")

    monkeypatch.setattr(pipeline, "run_retry_pass", boom)
    counts = run(rw, at(THU, 8, 55), DO_SPOTIFY_ADDS="0")
    assert "retry" not in counts


def test_retry_options_default_and_env():
    assert pipeline.options_from_env(BASE_ENV).retry_max == 40
    assert pipeline.options_from_env(dict(BASE_ENV, RETRY_MAX="7")).retry_max == 7
    assert pipeline.options_from_env(dict(BASE_ENV, RETRY_MAX="")).retry_max == 40
    assert pipeline.options_from_env(dict(BASE_ENV, RUN_MODE=" Retry ")).run_mode == "retry"
    assert not hasattr(pipeline, "run_retry_misses")
    assert pipeline.read_not_found_rows is not None       # still importable from pipeline


def test_fetch_track_gets_the_track_and_honours_429(world, fake_session):
    t = trk("spAAAAAAAAAA", "Band A", "Song A")
    fake_session.queue("get", FakeResponse(429, None, headers={"Retry-After": "1"}),
                       FakeResponse(200, t))
    got = pipeline._fetch_track(fake_session, "tok", "spAAAAAAAAAA")
    assert got == t
    assert [c["url"] for c in fake_session.calls] == [
        "https://api.spotify.com/v1/tracks/spAAAAAAAAAA"] * 2
    assert fake_session.calls[0]["headers"] == {"Authorization": "Bearer tok"}


def test_fetch_track_404_raises(world, fake_session):
    fake_session.queue("get", FakeResponse(404, None, text="nope"))
    with pytest.raises(requests.HTTPError):
        pipeline._fetch_track(fake_session, "tok", "missing")
