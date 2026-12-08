"""Recovery mode: dry-run, feed-silent, bounded, resumable, canary (offline)."""
import json
import os

import pytest

from kexp import alerting
from kexp import ledger as ledger_mod
from tests.test_sweep import (  # noqa: F401  (world is a fixture)
    World, add_song, at, csv_rows, make_track, read_seen, run, world)

NOW = at("2026-07-23", 12, 0)          # Thursday, after the show
DAYS = ["2026-07-13", "2026-07-14", "2026-07-15", "2026-07-16", "2026-07-17"]
REC = {"RECOVER_FROM": "2026-07-13", "RECOVER_TO": "2026-07-19"}   # Mon..Sun


def seed_week(world):
    for i, d in enumerate(DAYS):
        add_song(world, f"t{i}", f"Artist {chr(65 + i)}", f"Tune {chr(65 + i)}", d, 8, 30)
    # A weekend play must never be examined.
    add_song(world, "tsat", "Artist Sat", "Tune Sat", "2026-07-18", 8, 30)


def files(root="."):
    out = set()
    for dp, _dn, fn in os.walk(root):
        for f in fn:
            out.add(os.path.relpath(os.path.join(dp, f), root))
    return out


def snapshot_bytes(paths):
    return {p: (open(p, "rb").read() if os.path.exists(p) else None) for p in paths}


def day_starts(world):
    return [s[:10] for s in world.window_starts() if s.endswith("T07:00:00-07:00")]


def plan():
    with open("data/recovery_plan.json") as f:
        return json.load(f)


def test_dry_run_writes_plan_only(world):
    seed_week(world)
    seen_before = open("data/seen.json", "rb").read()
    before = files()

    run(world, NOW, DO_SPOTIFY_ADDS="0", **REC)

    assert files() - before == {os.path.join("data", "recovery_plan.json")}
    assert before - files() == set()
    assert open("data/seen.json", "rb").read() == seen_before
    assert not os.path.exists("docs/feed.xml")
    assert not os.path.exists("data/ledger.jsonl")
    assert not os.path.exists("data/not_found.csv")
    assert not os.path.exists("data/daily")

    # Only the OAuth token POST is allowed; no playlist writes of any kind.
    assert world.playlist_posts() == []
    assert [c for c in world.calls if c["method"] in ("put", "delete")] == []
    assert world.playlist == []

    p = plan()
    assert p["dry_run"] is True
    assert p["counts"]["new_songs"] == 5
    assert p["counts"]["plays_examined"] == 5
    assert p["per_month"] == {"2026-07": 5}
    assert p["days_processed"] == DAYS and p["days_remaining"] == 0
    assert [(s["artist"], s["song"], s["spotify_id"], s["uri"]) for s in p["songs"]] == [
        (f"Artist {chr(65 + i)}", f"Tune {chr(65 + i)}", f"spt{i}", f"spotify:track:spt{i}")
        for i in range(5)]
    assert [s["first_aired_at"][:10] for s in p["songs"]] == DAYS
    assert "2026-07-18" not in day_starts(world)


def test_real_run_is_feed_silent_and_records_ledger_and_flags(world):
    seed_week(world)
    run(world, NOW, **REC)

    assert len(world.playlist_posts()) == 5 and len(world.playlist) == 5
    entries = ledger_mod.read("data/ledger.jsonl")
    assert len(entries) == 5
    assert {e["added_via"] for e in entries} == {"recovery"}
    seen = read_seen()
    for d in DAYS:
        assert seen["flags"][f"recover_done_{d}"] is True
    assert "recover_done_2026-07-18" not in seen["flags"]
    assert len(seen["keys"]) == 5

    assert not os.path.exists("docs/feed.xml")
    assert csv_rows("2026-07-23") == []
    assert not os.path.exists("data/daily/2026-07-23.csv")
    assert os.listdir("data/daily") == []
    assert plan()["dry_run"] is False


def test_bounded_max_days_processes_oldest_and_skips_weekends(world):
    seed_week(world)
    counts = run(world, NOW, RECOVER_MAX_DAYS="2", **REC)

    assert day_starts(world) == DAYS[:2]
    p = plan()
    assert p["days_processed"] == DAYS[:2]
    assert p["days_remaining"] == 3
    assert counts["recovery"]["days_remaining"] == 3
    assert len(world.playlist_posts()) == 2
    flags = read_seen()["flags"]
    assert [d for d in DAYS if flags.get(f"recover_done_{d}")] == DAYS[:2]


def test_second_run_resumes_from_first_unfinished_day(world):
    seed_week(world)
    run(world, NOW, RECOVER_MAX_DAYS="2", **REC)
    world.calls.clear()
    run(world, NOW, RECOVER_MAX_DAYS="2", **REC)

    assert day_starts(world) == DAYS[2:4]
    assert plan()["days_remaining"] == 1
    assert len(world.playlist_posts()) == 2

    world.calls.clear()
    run(world, NOW, RECOVER_MAX_DAYS="2", **REC)
    assert day_starts(world) == DAYS[4:]
    assert len(world.playlist) == 5

    world.calls.clear()                       # everything flagged -> nothing to do
    run(world, NOW, RECOVER_MAX_DAYS="2", **REC)
    assert day_starts(world) == [] and world.playlist_posts() == []


def test_interruption_mid_range_then_rerun_resumes_without_readding(world):
    seed_week(world)
    day3 = at(DAYS[2], 7).isoformat()
    world.kexp_fail = lambda after: after == day3

    with pytest.raises(Exception):
        run(world, NOW, **REC)

    flags = read_seen()["flags"]
    assert flags.get(f"recover_done_{DAYS[0]}") is True
    assert flags.get(f"recover_done_{DAYS[1]}") is True
    assert not flags.get(f"recover_done_{DAYS[2]}")
    assert len(world.playlist_posts()) == 2
    assert len(ledger_mod.read("data/ledger.jsonl")) == 2
    assert plan()["days_processed"] == DAYS[:2]      # progress report still written

    world.kexp_fail = lambda after: False
    world.calls.clear()
    run(world, NOW, **REC)

    assert day_starts(world) == DAYS[2:]             # days 1-2 not revisited
    assert len(world.playlist_posts()) == 3
    assert len(world.playlist) == 5
    assert len({t["id"] for t in world.playlist}) == 5
    assert len(ledger_mod.read("data/ledger.jsonl")) == 5
    assert all(read_seen()["flags"].get(f"recover_done_{d}") for d in DAYS)


def test_failure_mid_run_reports_days_remaining_for_unprocessed_days(world):
    seed_week(world)
    day3 = at(DAYS[2], 7).isoformat()
    world.kexp_fail = lambda after: after == day3
    with pytest.raises(Exception):
        run(world, NOW, **REC)
    p = plan()
    assert p["days_processed"] == DAYS[:2]
    assert p["days_remaining"] == 3


def test_search_error_day_is_not_checkpointed_and_rerun_adds_only_the_missing_song(world):
    one_day = {"RECOVER_FROM": DAYS[0], "RECOVER_TO": DAYS[0]}
    add_song(world, "tA", "Good Artist", "Good Tune", DAYS[0], 8, 30)
    add_song(world, "tB", "Bad Artist", "Bad Tune", DAYS[0], 9, 0)
    world.search_fail_artists = {"Bad Artist"}

    run(world, NOW, **one_day)
    assert [t["id"] for t in world.playlist] == ["sptA"]       # progress kept
    seen = read_seen()
    assert "jr::tA" in seen["keys"] and "jr::tB" not in seen["keys"]
    assert not seen["flags"].get(f"recover_done_{DAYS[0]}")
    p = plan()
    assert p["days_processed"] == [] and p["days_remaining"] == 1

    world.search_fail_artists = set()
    world.calls.clear()
    run(world, NOW, **one_day)
    assert [c["json"]["uris"] for c in world.playlist_posts()] == [["spotify:track:sptB"]]
    assert sorted(t["id"] for t in world.playlist) == ["sptA", "sptB"]
    assert read_seen()["flags"][f"recover_done_{DAYS[0]}"] is True
    assert plan()["days_remaining"] == 0


def test_canary_success_adds_exactly_one_and_verifies(world, capsys):
    seed_week(world)
    # A later-dated item so the candidate lands before it (not an append).
    late = make_track("late", "Late Artist", "Late Tune")
    late["album"] = {"release_date": "2015-01-01", "release_date_precision": "day"}
    world.playlist = [late]
    run(world, NOW, RECOVER_CANARY="1", **REC)

    posts = world.playlist_posts()
    assert len(posts) == 1 and len(posts[0]["json"]["uris"]) == 1
    assert posts[0]["json"]["uris"] == ["spotify:track:spt0"]
    playlist_gets = [c for c in world.calls
                     if c["method"] == "get" and c["url"].endswith("/tracks")]
    assert len(playlist_gets) == 2                   # prefetch + canary re-fetch
    assert "canary OK" in capsys.readouterr().out
    assert plan()["canary"] == "ok"
    assert day_starts(world) == DAYS[:1]             # stopped after the canary
    assert [t["id"] for t in world.playlist] == ["spt0", "late"]
    assert [e["spotify_id"] for e in ledger_mod.read("data/ledger.jsonl")] == ["spt0"]
    assert read_seen()["keys"] == ["jr::t0"]
    assert not os.path.exists("docs/feed.xml")


def test_canary_failure_aborts_alerts_and_records_nothing(world, monkeypatch):
    seed_week(world)
    world.playlist = [make_track("pre", "Old Artist", "Old Tune")]
    world.post_position = "end"                      # intended position 0, lands at the end
    sent = []
    monkeypatch.setattr(alerting, "send_failure_email",
                        lambda config, *, subject, body, **kw: sent.append((subject, body)))

    with pytest.raises(RuntimeError, match="canary failed"):
        run(world, NOW, RECOVER_CANARY="1", **REC)

    assert len(world.playlist_posts()) == 1
    assert any("CANARY" in s for s, _b in sent)
    assert read_seen()["keys"] == []
    assert not any(k.startswith("recover_done_") for k in read_seen()["flags"])
    assert not os.path.exists("data/ledger.jsonl")
    assert day_starts(world) == DAYS[:1]


def test_recover_mode_requires_recover_from(world):
    with pytest.raises(SystemExit) as ei:
        run(world, NOW, RUN_MODE="recover")
    assert ei.value.code == 1
    assert world.calls == []


@pytest.mark.parametrize("env", [{"RECOVER_FROM": "2026-13-45"},
                                 {"RECOVER_FROM": "yesterday"},
                                 {"RECOVER_FROM": "2026-07-13", "RECOVER_TO": "soon"}])
def test_bad_recover_date_exits_1(world, env):
    with pytest.raises(SystemExit) as ei:
        run(world, NOW, **env)
    assert ei.value.code == 1
    assert world.calls == []
