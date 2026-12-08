"""Review round 2: physical insert positions, canary membership leak, recovery reconcile."""
import json
import os

import kexp.pipeline as pipeline
from kexp import ledger as ledger_mod
from kexp import pending as pending_mod
from tests.test_insertion import (  # noqa: F401  (env is a fixture)
    NOW, FakePlaylistSession, cand, env, item, resolver_for)
from tests.test_recovery import plan  # noqa: F401
from tests.test_sweep import (  # noqa: F401  (world is a fixture)
    World, add_song, at, make_play, make_track, read_seen, run, world)


# --------------------------------------------------------------------------- #
# A) physical positions with null rows in the playlist
# --------------------------------------------------------------------------- #
class NullRowSession(FakePlaylistSession):
    """Playlist whose physical row 0 is a null row (not part of state.items)."""

    def __init__(self, uris):
        super().__init__(["<null>"] + list(uris))


def _null_state():
    a = item("a", "Aaa", "One", "1980-01-01")
    b = item("b", "Bbb", "Two", "2000-01-01")
    a["position"], b["position"] = 1, 2      # physical: row 0 is null
    st = pipeline.PlaylistState("S0", [a, b])
    st.resolver = resolver_for()
    return st


def _commit(env, st, sess, cands):
    return pipeline.commit_adds(sess, "tok", env, st, cands, set(), dry_run=False,
                                sinks=pipeline.LIVE_SINKS, now_pt=NOW)


def test_insert_position_is_physical_with_null_rows(env):
    st = _null_state()
    sess = NullRowSession(["spotify:track:a", "spotify:track:b"])
    _commit(env, st, sess, [cand("n1", "Mmm", "Mid", "1990-01-01")])
    assert [c["json"]["position"] for c in sess.posts()] == [2]
    assert sess.uris == ["<null>", "spotify:track:a", "spotify:track:n1", "spotify:track:b"]
    assert [it["position"] for it in st.items] == [1, 2, 3]


def test_second_commit_on_same_state_posts_correct_physical_position(env):
    st = _null_state()
    sess = NullRowSession(["spotify:track:a", "spotify:track:b"])
    _commit(env, st, sess, [cand("n1", "Mmm", "Mid", "1990-01-01")])
    _commit(env, st, sess, [cand("n2", "Nnn", "Mid2", "1995-01-01")])
    assert [c["json"]["position"] for c in sess.posts()] == [2, 3]
    assert sess.uris == ["<null>", "spotify:track:a", "spotify:track:n1",
                         "spotify:track:n2", "spotify:track:b"]
    # Appending lands after the last physical row.
    _commit(env, st, sess, [cand("n3", "Zzz", "Late", "2015-01-01")])
    assert sess.posts()[-1]["json"]["position"] == 5
    assert [it["position"] for it in st.items] == [1, 2, 3, 4, 5]


def test_canary_posts_physical_position(world):
    from tests.test_recovery import NOW as RNOW, REC
    add_song(world, "t0", "Artist A", "Tune A", "2026-07-13", 8, 30)
    late = make_track("late", "Late Artist", "Late Tune")
    late["album"] = {"release_date": "2015-01-01", "release_date_precision": "day"}
    world.playlist = [None, late]            # physical row 0 is a null row
    run(world, RNOW, RECOVER_CANARY="1", **REC)
    posts = world.playlist_posts()
    assert len(posts) == 1 and posts[0]["json"]["position"] == 1
    assert plan()["canary"] == "ok"


# --------------------------------------------------------------------------- #
# B) canary must not leak unposted membership into later days
# --------------------------------------------------------------------------- #
def test_canary_unposted_candidate_does_not_poison_later_day(world):
    from tests.test_recovery import NOW as RNOW
    d1, d2 = "2026-07-13", "2026-07-14"
    add_song(world, "tX1", "Artist X", "Tune X", d1, 8, 30)
    world.plays.append(make_play("tX1", "Artist X", "Tune X", d2, 8, 10))
    add_song(world, "tY", "Artist Y", "Tune Y", d2, 8, 30)
    for t in world.catalog:
        if t["id"] == "sptY":
            t["album"] = {"release_date": "1970-01-01", "release_date_precision": "day"}
    old = make_track("old", "Old Artist", "Old Tune")
    old["album"] = {"release_date": "1980-01-01", "release_date_precision": "day"}
    world.playlist = [old]

    run(world, RNOW, RECOVER_CANARY="1", RECOVER_FROM=d1, RECOVER_TO=d2)

    assert [t["id"] for t in world.playlist] == ["sptY", "old"]
    assert read_seen()["keys"] == ["jr::tY"]
    assert plan()["canary"] == "ok"


# --------------------------------------------------------------------------- #
# C) recovery reconcile is feed- and daily-CSV-silent
# --------------------------------------------------------------------------- #
def _journal_entry(env_cfg):
    c = cand("n1", "Zzz", "Late", "2015-01-01")
    c.update(sinks={"feed": True, "daily_csv": True},
             day=NOW.date().isoformat(), now=NOW.isoformat())
    pending_mod.save(pipeline.PENDING_PATH, [c])
    return c


def _feed_text():
    if not os.path.exists(pipeline.FEED_PATH):
        return ""
    with open(pipeline.FEED_PATH, encoding="utf-8") as f:
        return f.read()


def _journal():
    return pending_mod.load(pipeline.PENDING_PATH)


def test_recovery_reconcile_keeps_feed_and_csv_owed_then_live_writes_them(env):
    _journal_entry(env)
    uris = ["spotify:track:n1"]
    keys = set()
    n = pipeline.reconcile_pending(uris, keys, config=env, now_pt=NOW,
                                   allow_feed=False, allow_daily_csv=False)
    assert n == 1 and keys == {"jr::n1"}
    assert len(ledger_mod.read(ledger_mod.LEDGER_PATH)) == 1
    assert "<guid" not in _feed_text() or "n1" not in _feed_text()
    assert pipeline.read_daily_rows(NOW.date()) == []
    j = _journal()
    assert [e["uri"] for e in j] == ["spotify:track:n1"]
    assert j[0]["sinks"] == {"feed": True, "daily_csv": True}

    # Recovery again: still no feed/CSV, still no duplicate ledger row.
    pipeline.reconcile_pending(uris, keys, config=env, now_pt=NOW,
                               allow_feed=False, allow_daily_csv=False)
    assert len(ledger_mod.read(ledger_mod.LEDGER_PATH)) == 1
    assert len(_journal()) == 1

    # Next live reconcile writes feed + CSV and clears the journal.
    pipeline.reconcile_pending(uris, keys, config=env, now_pt=NOW)
    assert _feed_text().count('<guid isPermaLink="false">n1</guid>') == 1
    assert [r["spotify_id"] for r in pipeline.read_daily_rows(NOW.date())] == ["n1"]
    assert len(ledger_mod.read(ledger_mod.LEDGER_PATH)) == 1
    assert _journal() == []


def test_recovery_reconcile_still_drops_absent_entries(env):
    _journal_entry(env)
    n = pipeline.reconcile_pending([], set(), config=env, now_pt=NOW,
                                   allow_feed=False, allow_daily_csv=False)
    assert n == 0 and _journal() == []


def test_recovery_run_does_not_write_feed_or_csv_from_journal(world):
    from tests.test_recovery import NOW as RNOW
    pipeline.ensure_dirs()
    t = make_track("n1", "Zzz", "Late")
    world.playlist = [t]
    c = cand("n1", "Zzz", "Late", "2015-01-01")
    c.update(sinks={"feed": True, "daily_csv": True},
             day="2026-07-23", now=RNOW.isoformat())
    pending_mod.save(pipeline.PENDING_PATH, [c])
    run(world, RNOW, RECOVER_FROM="2026-07-13", RECOVER_TO="2026-07-13")
    assert not os.path.exists("docs/feed.xml") or "n1" not in _feed_text()
    assert pipeline.read_daily_rows(RNOW.date()) == []
    assert len(ledger_mod.read(ledger_mod.LEDGER_PATH)) == 1
    assert [e["uri"] for e in _journal()] == ["spotify:track:n1"]
