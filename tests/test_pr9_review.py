"""Regression tests for the CodeRabbit review of PR #9 (fully offline).

Each test names the review comment id it covers and fails on the code before
the fix. Spotify/KEXP are the URL-routing fakes of tests/test_sweep.py and
tests/test_retry_pass.py; nothing touches the network.
"""
import csv
import json
import os
from datetime import timedelta

import pytest
import requests

import kexp.pipeline as pipeline
from kexp import ledger as ledger_mod
from kexp import pending as pending_mod
from kexp import retry_queue as rq
from kexp.kexp_client import KexpClient
from kexp.retry_queue import RetryQueue
from kexp.spotify_client import SpotifyClient
from tests.test_near_misses import FakeSMTP, _email_cfg
from tests.test_retry_pass import (NOW, THU, K, RWorld, ctx, high, load_q,  # noqa: F401
                                   make_all_due, matcher, retry_pass, rw, seed,
                                   setup_outputs, trk)
from tests.test_sweep import (BASE_ENV, add_song, at, feed_titles, make_play,  # noqa: F401
                              make_track, run, world)


def _overrides(obj):
    with open(pipeline.MATCH_OVERRIDES_PATH, "w") as f:
        json.dump(obj, f)


def _ledger_songs():
    return [e["song"] for e in ledger_mod.read("data/ledger.jsonl")]


# --------------------------------------------------------------------------- #
# 4850240825: the matcher (and the retry queue) get KEXP's original title
# --------------------------------------------------------------------------- #
def test_live_version_play_is_not_matched_to_the_studio_track(world):
    studio = make_track("spSTUDIO0001", "Band L", "Song")
    world.catalog.append(studio)
    world.plays.append(make_play("t1", "Band L", "Song (Live)", THU, 8, 50))

    run(world, at(THU, 8, 55))                       # real matcher, MB assist off

    assert world.playlist_posts() == []              # studio version vetoed
    q = RetryQueue.load(pipeline.RETRY_QUEUE_PATH, not_found_path=pipeline.LOG_NOT_FOUND,
                        now=NOW)
    assert [e["song"] for e in q.entries.values()] == ["Song (Live)"]
    with open(pipeline.LOG_NOT_FOUND, encoding="utf-8", newline="") as f:
        assert [r["song"] for r in csv.DictReader(f)] == ["Song (Live)"]


def test_plain_title_play_still_matches_and_displays_clean(world):
    t = make_track("spPLAIN00001", "Band L", "Song")
    world.catalog.append(t)
    world.plays.append(make_play("t1", "Band L", "Song", THU, 8, 50))
    run(world, at(THU, 8, 55))
    assert [x["id"] for x in world.playlist] == ["spPLAIN00001"]
    assert feed_titles() == ["Band L — Song"]


# --------------------------------------------------------------------------- #
# 4850240831: a failed window rolls back its speculative membership
# --------------------------------------------------------------------------- #
def test_failed_queue_save_does_not_leave_speculative_membership(world):
    t = make_track("spHIGH000001", "Band H", "Hit")
    world.catalog.append(t)
    mon = "2026-07-20"
    world.plays += [make_play("p1", "Band H", "Hit", mon, 8, 0),
                    make_play("p2", "Nobody", "Nothing", mon, 8, 10),
                    make_play("p3", "Band H", "Hit", THU, 8, 0)]
    kx = KexpClient(world)
    config = pipeline.Config.from_env(dict(BASE_ENV))
    opts = pipeline.options_from_env(BASE_ENV)
    membership = pipeline.build_membership([])

    real_save = RetryQueue.save

    def boom(self, path=None):
        raise OSError("disk full")

    RetryQueue.save = boom
    try:
        s1, e1 = pipeline.show_window(at(mon, 8).date())
        with pytest.raises(OSError):
            pipeline.process_window(kx, world, "tok", config, s1, e1, set(), membership,
                                    dry_run=False, opts=opts, now_pt=NOW,
                                    sinks=pipeline.CATCHUP_SINKS, added_via="sweep")
    finally:
        RetryQueue.save = real_save
    assert membership == (set(), set(), set())       # rolled back

    s2, e2 = pipeline.show_window(at(THU, 8).date())
    seen = set()
    res = pipeline.process_window(kx, world, "tok", config, s2, e2, seen, membership,
                                  dry_run=False, opts=opts, now_pt=NOW,
                                  sinks=pipeline.CATCHUP_SINKS, added_via="sweep")
    assert res.skipped_present == 0
    assert [c["id"] for c in res.candidates] == ["spHIGH000001"]
    assert "jr::p3" not in seen                      # not marked seen before its insert


# --------------------------------------------------------------------------- #
# 4850240886: a near-miss-only day still gets the email
# --------------------------------------------------------------------------- #
def test_email_is_sent_when_today_has_only_near_misses(world):
    FakeSMTP.sent = []
    pipeline.ensure_dirs()
    pipeline.log_near_miss("Beck", "Odd Song", "Beck — Odd Song (Sometimes)", "spX",
                           "unclassified_decoration", now_pt=NOW)
    opts = pipeline.options_from_env(BASE_ENV)
    sent, why = pipeline.maybe_send_email(_email_cfg(), {"keys": [], "flags": {}}, [],
                                          now_pt=NOW, opts=opts, smtp_factory=FakeSMTP)
    assert sent, why
    assert "Needs a look" in FakeSMTP.sent[0].get_content()


def test_email_is_skipped_with_neither_rows_nor_near_misses(world):
    pipeline.ensure_dirs()
    opts = pipeline.options_from_env(BASE_ENV)
    sent, why = pipeline.maybe_send_email(_email_cfg(), {"keys": [], "flags": {}}, [],
                                          now_pt=NOW, opts=opts, smtp_factory=FakeSMTP)
    assert not sent and why == "No rows for today"


# --------------------------------------------------------------------------- #
# 4850240892: legacy unquoted not_found.csv rows
# --------------------------------------------------------------------------- #
def _write_nf(path, text):
    with open(path, "w", encoding="utf-8") as f:
        f.write("timestamp_pt,artist,song,reason\n" + text)


def test_legacy_row_with_comma_in_the_artist_is_split_at_the_real_boundary(tmp_path):
    p = tmp_path / "nf.csv"
    _write_nf(p, "2025-08-15T19:53:50-07:00,Tyler, The Creator,See You Again,not_found\n"
                 "2025-08-15T19:53:51-07:00,Emancipator, Sigur Rós & Mobb Deep,Shook,not_found\n"
                 "2025-08-15T19:53:52-07:00,Bill McClintock,Whip My Lonely, Dark Heart,not_found\n")
    rows = rq.read_not_found_rows(str(p))
    assert [(r["artist"], r["song"]) for r in rows] == [
        ("Tyler, The Creator", "See You Again"),
        ("Emancipator, Sigur Rós & Mobb Deep", "Shook"),
        ("Bill McClintock", "Whip My Lonely, Dark Heart")]


def test_ambiguous_legacy_row_is_kept_for_correction_not_seeded(tmp_path):
    nf = tmp_path / "nf.csv"
    _write_nf(nf, "2025-08-15T19:53:50-07:00,A,B,C,not_found\n"
                  "2025-08-15T19:53:51-07:00,Good,Song,not_found\n")
    unparsed = []
    rows = rq.read_not_found_rows(str(nf), unparsed)
    assert [(r["artist"], r["song"]) for r in rows] == [("Good", "Song")]
    assert unparsed == ["2025-08-15T19:53:50-07:00,A,B,C,not_found"]
    q = RetryQueue.load(str(tmp_path / "q.json"), not_found_path=str(nf), now=NOW)
    assert list(q.entries) == [K("Good", "Song")]
    assert q.meta["not_found_unparsed"] == unparsed


# --------------------------------------------------------------------------- #
# 4850240899: invalid saved attempt counters are repaired on load
# --------------------------------------------------------------------------- #
def test_invalid_attempts_is_repaired_on_load_and_valid_ones_kept(tmp_path, capsys):
    path = tmp_path / "q.json"
    q = RetryQueue()
    for artist, attempts in (("Bad", "unknown"), ("Str", "3"), ("Ok", 2), ("Neg", -4)):
        q.enqueue(artist, "Song", now=NOW)
        q.entries[K(artist, "Song")]["attempts"] = attempts
    q.save(str(path))

    q2 = RetryQueue.load(str(path), not_found_path=str(tmp_path / "none.csv"), now=NOW)
    got = {e["artist"]: e["attempts"] for e in q2.entries.values()}
    assert got == {"Bad": 0, "Str": 3, "Ok": 2, "Neg": 0}
    assert "invalid attempts 'unknown'" in capsys.readouterr().err
    e = q2.record_attempt(K("Bad", "Song"), now=NOW, status="pending")
    assert e["attempts"] == 1


def test_retry_pass_survives_a_corrupt_attempt_counter(rw, matcher):
    seed([{"artist": "Nobody", "song": "Nothing", "attempts": "unknown"}])
    s = retry_pass(rw)
    assert s["none"] == 1
    assert load_q().entries[K("Nobody", "Nothing")]["attempts"] == 1
