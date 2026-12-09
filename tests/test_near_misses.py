"""Near misses and queue intake from process_window (fully offline).

Matching is scripted through `pipeline.search_match` (see tests/test_retry_pass.py).
Each test drives main() over the URL-routing World, so it exercises code that
did not exist at HEAD (the review branch, near_misses.csv, RetryQueue intake).
"""
import csv
import json
import os

import requests

import kexp.pipeline as pipeline
from kexp.config import Config
from kexp.retry_queue import RetryQueue
from tests.conftest import FakeResponse
from tests.test_retry_pass import (NOW, THU, K, Matcher, NONE, RWorld, high,  # noqa: F401
                                   listing, load_q, matcher, near_miss_rows, review, rw,
                                   seed, trk)
from tests.test_sweep import BASE_ENV, add_song, at, read_seen, run, world  # noqa: F401

TICK = at(THU, 8, 55)          # live window 08:25-08:55


def not_found_rows():
    with open("data/not_found.csv", encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))


def queue_entries():
    return RetryQueue.load(pipeline.RETRY_QUEUE_PATH,
                           not_found_path=pipeline.LOG_NOT_FOUND, now=TICK).entries


def test_review_play_is_logged_marked_seen_enqueued_and_not_added(rw, matcher):
    add_song(rw, "t1", "Beck", "Odd Song", THU, 8, 50, in_catalog=False)
    cand = trk("spXXXXXXXXXX", "Beck", "Odd Song (Sometimes)")
    matcher.script[("Beck", "Odd Song")] = review(cand, "unclassified_decoration")

    counts = run(rw, TICK)

    assert rw.playlist_posts() == [] and rw.playlist == []
    assert counts["spotify_added"] == 0
    rows = near_miss_rows()
    assert len(rows) == 1
    assert (rows[0]["artist"], rows[0]["song"], rows[0]["candidate"],
            rows[0]["spotify_id"], rows[0]["reason"]) == (
        "Beck", "Odd Song", "Beck — Odd Song (Sometimes)", "spXXXXXXXXXX",
        "unclassified_decoration")
    assert rows[0]["timestamp"] == TICK.isoformat()
    assert [(r["artist"], r["song"], r["reason"]) for r in not_found_rows()] == [
        ("Beck", "Odd Song", "near_miss")]
    assert "jr::t1" in read_seen()["keys"]

    e = queue_entries()[K("Beck", "Odd Song")]
    assert e["status"] == "review" and e["source"] == "live" and e["attempts"] == 0
    assert e["airdate"] == at(THU, 8, 50).isoformat()
    assert e["best_candidate"]["spotify_id"] == "spXXXXXXXXXX"
    assert e["best_candidate"]["reason"] == "unclassified_decoration"
    assert e["best_candidate"]["score"] == 0.8


def test_no_match_is_enqueued_pending_with_one_queue_save_per_window(rw, matcher, monkeypatch):
    for i in range(3):
        add_song(rw, f"t{i}", f"Nobody {i}", f"Missing {i}", THU, 8, 30 + i, in_catalog=False)
    saves, loads = [], []
    real_save, real_load = RetryQueue.save, RetryQueue.load.__func__
    monkeypatch.setattr(RetryQueue, "save",
                        lambda self, *a, **k: (saves.append(1), real_save(self, *a, **k))[1])
    monkeypatch.setattr(RetryQueue, "load", classmethod(
        lambda cls, *a, **k: (loads.append(1), real_load(cls, *a, **k))[1]))
    monkeypatch.setattr(pipeline, "run_retry_pass", lambda *a, **k: {"queue": None})

    run(rw, TICK)

    assert [r["reason"] for r in not_found_rows()] == ["not_found"] * 3
    assert len(saves) == 1 and len(loads) == 1      # live window: ONE load + ONE save
    entries = queue_entries()
    assert sorted(e["song"] for e in entries.values()) == ["Missing 0", "Missing 1", "Missing 2"]
    assert {e["status"] for e in entries.values()} == {"pending"}
    assert {e["best_candidate"] for e in entries.values()} == {None}
    assert near_miss_rows() == []


def test_fresh_entries_are_not_rematched_in_the_same_tick(rw, matcher):
    for i in range(3):
        add_song(rw, f"t{i}", f"Nobody {i}", f"Missing {i}", THU, 8, 30 + i, in_catalog=False)
    counts = run(rw, TICK)
    assert len(matcher.calls) == 3              # enqueued entries are due tomorrow, not now
    assert counts["retry"]["processed"] == 0


def test_spotify_errors_are_neither_seen_nor_enqueued(rw, matcher):
    add_song(rw, "t1", "Bad One", "Http Song", THU, 8, 40, in_catalog=False)
    add_song(rw, "t2", "Bad Two", "Crash Song", THU, 8, 41, in_catalog=False)
    matcher.script[("Bad One", "Http Song")] = requests.HTTPError(
        "500", response=FakeResponse(500, None, text="boom"))
    matcher.script[("Bad Two", "Crash Song")] = RuntimeError("kaboom")

    run(rw, TICK)

    assert read_seen()["keys"] == []
    assert sorted(r["reason"] for r in not_found_rows()) == [
        "spotify_http_500", "spotify_search_error"]
    assert queue_entries() == {}
    assert near_miss_rows() == []


def test_reject_override_keeps_a_play_out_of_the_queue(rw, matcher):
    add_song(rw, "t1", "Nobody", "Missing Song", THU, 8, 40, in_catalog=False)
    add_song(rw, "t2", "Other", "Other Song", THU, 8, 41, in_catalog=False)
    with open(pipeline.MATCH_OVERRIDES_PATH, "w") as f:
        json.dump({"nobody|missing song": {"reject": True}}, f)

    run(rw, TICK)

    assert {"jr::t1", "jr::t2"} <= set(read_seen()["keys"])      # still logged and seen
    assert sorted(r["song"] for r in not_found_rows()) == ["Missing Song", "Other Song"]
    assert list(queue_entries()) == [K("Other", "Other Song")]


def test_high_confidence_play_is_not_enqueued(rw, matcher):
    add_song(rw, "t1", "Band A", "Song A", THU, 8, 40)
    matcher.script[("Band A", "Song A")] = high(rw.catalog[0])
    run(rw, TICK)
    assert [t["id"] for t in rw.playlist] == ["spt1"]
    assert queue_entries() == {}


def test_first_run_seeds_history_before_this_windows_misses_are_logged(rw, matcher):
    with open("data/not_found.csv", "w", encoding="utf-8") as f:
        f.write("timestamp_pt,artist,song,reason\n"
                "2026-07-01T08:00:00-07:00,Old Artist,Old Song,not_found\n")
    add_song(rw, "t1", "Nobody", "Missing Song", THU, 8, 40, in_catalog=False)

    run(rw, TICK)

    entries = queue_entries()
    assert entries[K("Old Artist", "Old Song")]["source"] == "not_found_csv"
    assert entries[K("Nobody", "Missing Song")]["source"] == "live"   # not swallowed by the seed
    assert RetryQueue.load(pipeline.RETRY_QUEUE_PATH, now=TICK).meta["seeded"] is True


def test_dry_run_tick_enqueues_nothing(rw, matcher):
    add_song(rw, "t1", "Nobody", "Missing Song", THU, 8, 40, in_catalog=False)
    run(rw, TICK, DO_SPOTIFY_ADDS="0")
    assert not os.path.exists(pipeline.RETRY_QUEUE_PATH)


def test_sweep_and_recovery_misses_record_their_source(rw, matcher):
    add_song(rw, "t1", "Early", "Early Miss", THU, 8, 10, in_catalog=False)   # sweep-only
    run(rw, at(THU, 10, 6))
    assert queue_entries()[K("Early", "Early Miss")]["source"] == "sweep"

    add_song(rw, "t2", "Past", "Past Miss", "2026-07-14", 8, 30, in_catalog=False)
    run(rw, at(THU, 12, 0), RECOVER_FROM="2026-07-14", RECOVER_TO="2026-07-14",
        RUN_MODE="recover")
    e = queue_entries()[K("Past", "Past Miss")]
    assert e["source"] == "recovery"
    assert e["airdate"] == at("2026-07-14", 8, 30).isoformat()


def test_recovery_dry_run_neither_logs_nor_enqueues(rw, matcher):
    add_song(rw, "t2", "Past", "Past Miss", "2026-07-14", 8, 30, in_catalog=False)
    before = listing()
    run(rw, at(THU, 12, 0), RECOVER_FROM="2026-07-14", RECOVER_TO="2026-07-14",
        RUN_MODE="recover", DO_SPOTIFY_ADDS="0")
    assert listing() - before == {os.path.join("data", "recovery_plan.json")}


# --------------------------------------------------------------------------- #
# Daily email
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
    return Config.from_env(dict(BASE_ENV, DO_EMAIL="1", SMTP_HOST="h", SMTP_USERNAME="u",
                                SMTP_PASSWORD="p", MAIL_FROM="f@x", MAIL_TO="t@x"))


def _send(retry_stats=None):
    FakeSMTP.sent = []
    pipeline.ensure_dirs()
    pipeline.daily_log_append(NOW.date(), "A", "S", "u", "id1", now_pt=NOW)
    opts = pipeline.options_from_env(BASE_ENV)
    sent, why = pipeline.maybe_send_email(_email_cfg(), {"keys": [], "flags": {}}, [],
                                          now_pt=NOW, opts=opts, smtp_factory=FakeSMTP,
                                          retry_stats=retry_stats)
    assert sent, why
    return FakeSMTP.sent[0].get_content()


def test_email_lists_todays_near_misses_and_the_retry_queue_line(world):
    pipeline.log_near_miss("Beck", "Odd Song", "Beck — Odd Song (Sometimes)", "spX",
                           "unclassified_decoration", now_pt=NOW)
    pipeline.log_near_miss("Yesterday", "Old Song", "Y — Old", "spY", "missing_co_artist",
                           now_pt=NOW.replace(day=22))

    body = _send({"total": 7, "pending": 5, "review": 2, "due": 1, "historic": 3})

    assert "Needs a look — possible matches NOT added:" in body
    assert "- Beck — Odd Song -> Beck — Odd Song (Sometimes) (unclassified_decoration)" in body
    assert "Yesterday" not in body
    assert "Retry queue: 7 waiting (2 need a look)" in body


def test_email_without_near_misses_or_stats_has_neither_section(world):
    body = _send()
    assert "Needs a look" not in body and "Retry queue" not in body
