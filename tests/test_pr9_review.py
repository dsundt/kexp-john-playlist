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
