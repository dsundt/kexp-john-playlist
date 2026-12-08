"""Pending-output journal: local outputs survive a failure after a confirmed insert."""
import json
import os

import pytest

import kexp.pipeline as pipeline
from kexp import feed as feed_mod
from kexp import ledger as ledger_mod
from tests.test_insertion import (  # noqa: F401  (env is a fixture)
    NOW, FakePlaylistSession, cand, commit, env, resolver_for, sorted_items, state_of)


def _journal():
    path = pipeline.PENDING_PATH
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def _feed_text():
    with open(pipeline.FEED_PATH, encoding="utf-8") as f:
        return f.read()


def _setup(env):
    items = sorted_items()
    sess = FakePlaylistSession([it["uri"] for it in items])
    st = state_of(items, resolver_for())
    return sess, st


def test_local_write_failure_after_insert_is_journaled_and_reconciled(env, monkeypatch):
    sess, st = _setup(env)
    c = cand("n1", "Zzz", "Late", "2015-01-01")
    real_append = ledger_mod.append
    state = {"boom": True}

    def flaky(path, entries):
        if state["boom"]:
            state["boom"] = False
            raise OSError("disk full")
        return real_append(path, entries)

    monkeypatch.setattr(ledger_mod, "append", flaky)
    seen = set()
    with pytest.raises(OSError):
        commit(env, st, [c], sess, seen=seen)
    assert len(sess.posts()) == 1
    j = _journal()
    assert [e["uri"] for e in j] == ["spotify:track:n1"]
    assert j[0]["sinks"] == {"feed": True, "daily_csv": True}
    assert not ledger_mod.read(ledger_mod.LEDGER_PATH)

    # next run: the track is in the live playlist -> outputs are redone, no new POST
    keys = set()
    n = pipeline.reconcile_pending(sess.uris, keys, config=env, now_pt=NOW)
    assert n == 1 and keys == {"jr::n1"}
    assert [r["spotify_id"] for r in ledger_mod.read(ledger_mod.LEDGER_PATH)] == ["n1"]
    assert _feed_text().count("<guid isPermaLink=\"false\">n1</guid>") == 1
    rows = pipeline.read_daily_rows(NOW.date())
    assert [r["spotify_id"] for r in rows] == ["n1"]
    assert len(sess.posts()) == 1
    assert _journal() == [] and not os.path.exists(pipeline.PENDING_PATH)

    # idempotent: a second reconcile (even with a restored journal) duplicates nothing
    from kexp import pending as pending_mod
    pending_mod.save(pipeline.PENDING_PATH, j)
    pipeline.reconcile_pending(sess.uris, keys, config=env, now_pt=NOW)
    assert _feed_text().count("<guid isPermaLink=\"false\">n1</guid>") == 1
    assert len(pipeline.read_daily_rows(NOW.date())) == 1
    assert len(ledger_mod.read(ledger_mod.LEDGER_PATH)) == 1


def test_feed_has_guid(env):
    assert not feed_mod.has_guid(pipeline.FEED_PATH, "x&y")
    feed_mod.append_item(pipeline.FEED_PATH, "t", "http://l", "x&y", "2026-01-01T00:00:00")
    assert feed_mod.has_guid(pipeline.FEED_PATH, "x&y")
    assert not feed_mod.has_guid(pipeline.FEED_PATH, "other")


def test_rejected_post_is_dropped_on_reconcile_and_stays_eligible(env):
    sess, st = _setup(env)
    sess.ok_before_fail = 0                      # first POST gets an HTTP 500
    seen = set()
    with pytest.raises(Exception):
        commit(env, st, [cand("n1", "Zzz", "Late", "2015-01-01")], sess, seen=seen)
    assert [e["uri"] for e in _journal()] == ["spotify:track:n1"]

    keys = set()
    n = pipeline.reconcile_pending(sess.uris, keys, config=env, now_pt=NOW)
    assert n == 0 and keys == set() and "jr::n1" not in seen
    assert _journal() == []
    assert not ledger_mod.read(ledger_mod.LEDGER_PATH)
    assert "n1" not in _feed_text()
    assert pipeline.read_daily_rows(NOW.date()) == []


def test_successful_commit_leaves_no_journal(env):
    sess, st = _setup(env)
    n, seen = commit(env, st, [cand("n1", "Zzz", "Late", "2015-01-01")], sess)
    assert n == 1 and "jr::n1" in seen
    assert not os.path.exists(pipeline.PENDING_PATH)
    assert len(ledger_mod.read(ledger_mod.LEDGER_PATH)) == 1


def test_journal_write_failure_blocks_the_post(env, monkeypatch):
    sess, st = _setup(env)

    def boom(path, entries):
        raise OSError("read-only fs")

    monkeypatch.setattr(pipeline.pending_mod, "add", boom)
    with pytest.raises(OSError):
        commit(env, st, [cand("n1", "Zzz", "Late", "2015-01-01")], sess)
    assert sess.posts() == []


def test_dry_run_writes_no_journal(env):
    sess, st = _setup(env)
    n, _seen = commit(env, st, [cand("n1", "Zzz", "Late", "2015-01-01")], sess, dry_run=True)
    assert n == 1 and sess.posts() == []
    assert not os.path.exists(pipeline.PENDING_PATH)


def test_skip_post_writes_no_journal(env):
    sess, st = _setup(env)
    pipeline.commit_adds(sess, "tok", env, st, [cand("n1", "Zzz", "Late", "2015-01-01")],
                         set(), dry_run=False, sinks=pipeline.LIVE_SINKS, now_pt=NOW,
                         skip_post=True)
    assert sess.posts() == []
    assert not os.path.exists(pipeline.PENDING_PATH)


# ---- corrupt / unreadable journal must fail closed (never treated as empty) ----
from kexp import pending as _pending_mod  # noqa: E402


def _write_raw(path, text):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)


def _read_raw(path):
    with open(path, "rb") as f:
        return f.read()


def test_pending_load_missing_file_is_empty(env):
    assert _pending_mod.load(pipeline.PENDING_PATH) == []


def test_pending_load_corrupt_json_raises_and_keeps_file(env):
    _write_raw(pipeline.PENDING_PATH, "{not json")
    with pytest.raises(_pending_mod.PendingJournalError, match="pending_outputs"):
        _pending_mod.load(pipeline.PENDING_PATH)
    assert _read_raw(pipeline.PENDING_PATH) == b"{not json"


def test_pending_load_non_list_raises(env):
    _write_raw(pipeline.PENDING_PATH, '{"uri": "spotify:track:x"}')
    with pytest.raises(_pending_mod.PendingJournalError):
        _pending_mod.load(pipeline.PENDING_PATH)


def test_pending_load_element_without_uri_raises(env):
    _write_raw(pipeline.PENDING_PATH, '[{"uri": "spotify:track:a"}, {"id": "b"}]')
    with pytest.raises(_pending_mod.PendingJournalError):
        _pending_mod.load(pipeline.PENDING_PATH)


def test_pending_add_on_corrupt_journal_raises_and_file_unchanged(env):
    _write_raw(pipeline.PENDING_PATH, "[{truncated")
    before = _read_raw(pipeline.PENDING_PATH)
    with pytest.raises(_pending_mod.PendingJournalError):
        _pending_mod.add(pipeline.PENDING_PATH, [{"uri": "spotify:track:n"}])
    assert _read_raw(pipeline.PENDING_PATH) == before


def test_commit_adds_with_corrupt_journal_raises_before_post(env):
    sess, st = _setup(env)
    _write_raw(pipeline.PENDING_PATH, "garbage")
    with pytest.raises(_pending_mod.PendingJournalError):
        commit(env, st, [cand("n1", "Zzz", "Late", "2015-01-01")], sess)
    assert sess.posts() == []
    assert _read_raw(pipeline.PENDING_PATH) == b"garbage"
