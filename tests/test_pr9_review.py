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
# 4850240837: the retry canary journals before its POST
# --------------------------------------------------------------------------- #
def test_canary_insert_whose_verification_read_fails_still_owes_its_ledger_row(
        rw, matcher):
    setup_outputs()
    late = trk("spLATELATELA", "Late", "Late Song", "2015-01-01")
    a = trk("spAAAAAAAAAA", "Band A", "Song A", "2000-01-01")
    rw.catalog += [late, a]
    rw.playlist = [late]
    seed([{"artist": "Band A", "song": "Song A"}])
    matcher.script[("Band A", "Song A")] = high(a)
    token, config, state, membership = ctx(rw)

    def read_fails(self, token):
        raise requests.ConnectionError("read failed")

    real_fetch = SpotifyClient.fetch_playlist
    SpotifyClient.fetch_playlist = read_fails
    try:
        with pytest.raises(requests.ConnectionError):
            pipeline.run_retry_pass(rw, token, config, state, membership, now_pt=NOW,
                                    dry_run=False, manual=True, canary=True)
    finally:
        SpotifyClient.fetch_playlist = real_fetch

    assert [t["id"] for t in rw.playlist] == ["spAAAAAAAAAA", "spLATELATELA"]  # it landed
    journal = pending_mod.load(pipeline.PENDING_PATH)
    assert [c["uri"] for c in journal] == [a["uri"]]
    assert journal[0]["sinks"] == {"feed": False, "daily_csv": False}       # historic
    assert _ledger_songs() == []

    # next run: reconcile owes the outputs, then the queue entry resolves
    _t, config2, state2, _m = ctx(rw)
    pipeline._reconcile_pending_and_save(state2, config2, NOW, allow_feed=False,
                                         allow_daily_csv=False)
    assert _ledger_songs() == ["Song A"]
    assert pending_mod.load(pipeline.PENDING_PATH) == []
    make_all_due()
    s = retry_pass(rw)
    assert s["already_present"] == 1 and load_q().entries == {}
    assert _ledger_songs() == ["Song A"]


def test_successful_canary_clears_its_journal_entry(rw, matcher):
    setup_outputs()
    late = trk("spLATELATELA", "Late", "Late Song", "2015-01-01")
    a = trk("spAAAAAAAAAA", "Band A", "Song A", "2000-01-01")
    rw.catalog += [late, a]
    rw.playlist = [late]
    seed([{"artist": "Band A", "song": "Song A"}])
    matcher.script[("Band A", "Song A")] = high(a)
    s = retry_pass(rw, manual=True, canary=True)
    assert s["canary"] == "ok"
    assert pending_mod.load(pipeline.PENDING_PATH) == []
    assert _ledger_songs() == ["Song A"]


# --------------------------------------------------------------------------- #
# 4850240845: a persistent Spotify error cannot hog the retry slots
# --------------------------------------------------------------------------- #
def test_failing_accept_override_cools_down_and_a_changed_one_runs_at_once(rw, matcher):
    good = trk("spGOODGOOD01", "Odd Band", "Odd Song")
    b = trk("spBBBBBBBBBB", "Band B", "Song B")
    rw.catalog += [good, b]
    seed([{"artist": "Odd Band", "song": "Odd Song"}, {"artist": "Band B", "song": "Song B"}])
    matcher.script[("Band B", "Song B")] = high(b)
    _overrides({"Odd Band|Odd Song": {"accept": "spMISSING001"}})     # 404s

    s1 = retry_pass(rw, retry_max=1)
    assert s1["errors"] == 1 and matcher.calls == []
    s2 = retry_pass(rw, retry_max=1)                 # override cooling down: B runs
    assert matcher.songs() == ["Song B"] and s2["added"] == 1
    e = load_q().entries[K("Odd Band", "Odd Song")]
    assert e["attempts"] == 0                        # kept, not counted as a try

    _overrides({"Odd Band|Odd Song": {"accept": "spGOODGOOD01"}})     # owner fixes it
    s3 = retry_pass(rw, retry_max=1)
    assert s3["added"] == 1 and load_q().entries == {}


def test_ordinary_entry_with_a_persistent_error_lets_the_next_one_run(rw, matcher):
    seed([{"artist": "Band A", "song": "Song A"}, {"artist": "Band B", "song": "Song B"}])
    matcher.script[("Band A", "Song A")] = requests.HTTPError(
        "400", response=None)
    retry_pass(rw, retry_max=1)
    retry_pass(rw, retry_max=1)
    assert matcher.songs() == ["Song A", "Song B"]
    assert K("Band A", "Song A") in load_q().entries


def test_cooldown_ends_after_a_day(rw, matcher):
    seed([{"artist": "Band A", "song": "Song A"}])
    matcher.script[("Band A", "Song A")] = requests.HTTPError("500", response=None)
    retry_pass(rw)
    retry_pass(rw, now_pt=NOW + timedelta(hours=23))
    assert len(matcher.calls) == 1
    retry_pass(rw, now_pt=NOW + timedelta(days=1, minutes=1))
    assert len(matcher.calls) == 2


# --------------------------------------------------------------------------- #
# 4850240855: entries resolve only against confirmed membership
# --------------------------------------------------------------------------- #
def _two_keys_one_track(rw, matcher, playlist):
    a = trk("spAAAAAAAAAA", "Band A", "Song A", "2000-01-01")
    rw.catalog.append(a)
    rw.playlist = playlist
    seed([{"artist": "Band A", "song": "Song A"},
          {"artist": "Band A & Friends", "song": "Song A"}])
    matcher.script[("Band A", "Song A")] = high(a)
    matcher.script[("Band A & Friends", "Song A")] = high(a)
    return a


def test_duplicate_of_an_unverifiable_canary_insert_stays_queued(rw, matcher):
    _two_keys_one_track(rw, matcher, [])             # empty playlist: append only
    s = retry_pass(rw, manual=True, canary=True)
    assert s["canary"] == "unverifiable" and rw.playlist_posts() == []
    assert set(load_q().entries) == {K("Band A", "Song A"), K("Band A & Friends", "Song A")}
    assert s["already_present"] == 0


def test_duplicate_of_a_failed_post_stays_queued(rw, matcher):
    a = _two_keys_one_track(rw, matcher, [])
    rw.fail_post_uris = {a["uri"]}
    with pytest.raises(requests.HTTPError):
        retry_pass(rw)
    assert set(load_q().entries) == {K("Band A", "Song A"), K("Band A & Friends", "Song A")}


def test_duplicate_of_a_successful_insert_resolves_with_one_post(rw, matcher):
    _two_keys_one_track(rw, matcher, [])
    s = retry_pass(rw)
    assert len(rw.playlist_posts()) == 1 and [t["id"] for t in rw.playlist] == ["spAAAAAAAAAA"]
    assert s["added"] == 1 and s["already_present"] == 1 and load_q().entries == {}


# --------------------------------------------------------------------------- #
# 4850240860: entries seeded from the legacy log never reach the public feed
# --------------------------------------------------------------------------- #
def test_csv_seeded_entry_logged_today_is_feed_silent(rw, matcher):
    setup_outputs()
    old = trk("spOLDOLDOLD1", "Old Band", "Old Song", "1992-01-01")
    rw.catalog.append(old)
    # not_found.csv row written TODAY (e.g. by a backfill) for an older play
    seed([{"artist": "Old Band", "song": "Old Song", "source": "not_found_csv",
           "airdate": at(THU, 9, 0).isoformat()}])
    matcher.script[("Old Band", "Old Song")] = high(old)

    s = retry_pass(rw, manual=True)

    assert s["added"] == 1
    assert feed_titles() == []
    assert not os.path.exists(f"data/daily/{THU}.csv")
    assert _ledger_songs() == ["Old Song"]


def test_csv_seeded_canary_insert_is_feed_silent(rw, matcher):
    setup_outputs()
    late = trk("spLATELATELA", "Late", "Late Song", "2015-01-01")
    old = trk("spOLDOLDOLD1", "Old Band", "Old Song", "1992-01-01")
    rw.catalog += [late, old]
    rw.playlist = [late]
    seed([{"artist": "Old Band", "song": "Old Song", "source": "not_found_csv",
           "airdate": at(THU, 9, 0).isoformat()}])
    matcher.script[("Old Band", "Old Song")] = high(old)
    s = retry_pass(rw, manual=True, canary=True)
    assert s["canary"] == "ok"
    assert feed_titles() == [] and not os.path.exists(f"data/daily/{THU}.csv")


def test_live_entry_aired_today_still_follows_live_rules(rw, matcher):
    setup_outputs()
    t = trk("spTODAYTODAY", "Today Band", "Today Song", "1991-01-01")
    rw.catalog.append(t)
    seed([{"artist": "Today Band", "song": "Today Song", "airdate": at(THU, 8, 5).isoformat()}])
    matcher.script[("Today Band", "Today Song")] = high(t)
    retry_pass(rw)
    assert feed_titles() == ["Today Band — Today Song"]


# --------------------------------------------------------------------------- #
# 4850240866: the queued recording id reaches the resolver and the ledger
# --------------------------------------------------------------------------- #
def test_queued_recording_id_is_kept_for_release_dates_and_the_ledger(rw, matcher):
    a = trk("spAAAAAAAAAA", "Band A", "Song A")
    rw.catalog.append(a)
    seed([{"artist": "Band A", "song": "Song A", "recording_id": "rec-9"}])
    matcher.script[("Band A", "Song A")] = high(a)
    token, config, state, membership = ctx(rw)
    seen_kexp = []
    real = state.resolver.resolve

    def spy(item, kexp=None, **kw):
        seen_kexp.append(kexp)
        return real(item, kexp=kexp, **kw)

    state.resolver.resolve = spy
    pipeline.run_retry_pass(rw, token, config, state, membership, now_pt=NOW,
                            dry_run=False)
    assert seen_kexp and seen_kexp[0]["recording_id"] == "rec-9"
    assert ledger_mod.read("data/ledger.jsonl")[0]["kexp_recording_id"] == "rec-9"


# --------------------------------------------------------------------------- #
# 4850240872: the canary searches the whole bounded batch
# --------------------------------------------------------------------------- #
def test_canary_finds_a_verifiable_position_beyond_the_tenth_match(rw, matcher):
    mid = trk("spMIDMIDMIDM", "Mid", "Mid Song", "2000-01-01")
    rw.playlist = [mid]
    entries = []
    for i in range(11):
        date = "1990-01-01" if i == 10 else f"20{10 + i}-01-01"   # only #11 goes before mid
        t = trk(f"spCANARY{i:04d}", f"Band {i:02d}", f"Song {i:02d}", date)
        rw.catalog.append(t)
        entries.append({"artist": f"Band {i:02d}", "song": f"Song {i:02d}"})
        matcher.script[(f"Band {i:02d}", f"Song {i:02d}")] = high(t)
    seed(entries)

    s = retry_pass(rw, manual=True, canary=True)

    assert s["canary"] == "ok" and len(rw.playlist_posts()) == 1
    assert [t["id"] for t in rw.playlist] == ["spCANARY0010", "spMIDMIDMIDM"]


# --------------------------------------------------------------------------- #
# 4850240875: due_remaining counts forced accept overrides
# --------------------------------------------------------------------------- #
def test_due_remaining_counts_unprocessed_accept_overrides(rw, matcher):
    a = trk("spACCEPT0001", "Odd A", "Song A")
    b = trk("spACCEPT0002", "Odd B", "Song B")
    rw.catalog += [a, b]
    tomorrow = (NOW + timedelta(days=1)).isoformat()
    seed([{"artist": "Odd A", "song": "Song A", "next_retry_at": tomorrow},
          {"artist": "Odd B", "song": "Song B", "next_retry_at": tomorrow}])
    _overrides({"Odd A|Song A": {"accept": "spACCEPT0001"},
                "Odd B|Song B": {"accept": "spACCEPT0002"}})

    s = retry_pass(rw, retry_max=1, manual=True)
    assert s["added"] == 1 and s["due_remaining"] == 1
    s = retry_pass(rw, retry_max=1, manual=True)
    assert s["added"] == 1 and s["due_remaining"] == 0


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


# --------------------------------------------------------------------------- #
# 4850581307: mb_assist keys on the same primary artist as matching.parse_play
# --------------------------------------------------------------------------- #
def test_mb_assist_primary_splits_on_plus_like_parse_play(tmp_path):
    from tests.test_mb_assist import FakeMB, _assist
    body = {"id": "r", "isrcs": [], "artist-credit": [
        {"name": "Beta", "artist": {"name": "Beta", "aliases": [{"name": "Beta Alias"}]},
         "joinphrase": " & "},
        {"name": "Alpha", "artist": {"name": "Alpha", "aliases": [{"name": "Alpha Alias"}]}}]}
    out = _assist(tmp_path, FakeMB({"/recording/r": body})).lookup(
        "Alpha + Beta", "S", recording_id="r")
    assert out["aliases"] == ["Alpha Alias"]          # not Beta's (first-credit fallback)


# --------------------------------------------------------------------------- #
# 4850581310: the retry candidate keeps the queued title for version detection
# --------------------------------------------------------------------------- #
def test_retry_candidate_keeps_the_queued_title_in_kexp(rw, matcher, monkeypatch):
    from kexp.release_dates import ReleaseDateResolver
    seen = []
    orig = ReleaseDateResolver.resolve

    def spy(self, item, kexp=None, first_aired_at=None):
        seen.append(dict(kexp or {}))
        return orig(self, item, kexp=kexp, first_aired_at=first_aired_at)

    monkeypatch.setattr(ReleaseDateResolver, "resolve", spy)
    t = trk("spLIVELIVELI", "Band A", "Song A (Live)")
    rw.catalog.append(t)
    seed([{"artist": "Band A", "song": "Song A (Live)", "recording_id": "rec-live"}])
    matcher.script[("Band A", "Song A (Live)")] = high(t)
    retry_pass(rw, dry_run=True)
    assert seen and all(k.get("song") == "Song A (Live)" for k in seen)
    assert seen[0].get("recording_id") == "rec-live"
