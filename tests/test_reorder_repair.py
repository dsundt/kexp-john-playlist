"""Repair-only reorder: report-only by default, in-place moves when applied."""
import json
import os

import pytest

from kexp import ordering
import kexp.pipeline as pipeline
from kexp.config import Config
from kexp.pipeline import run_reorder
from kexp.spotify_client import PlaylistVerifyError


def _cfg():
    return Config.from_env({
        "SPOTIFY_CLIENT_ID": "i", "SPOTIFY_CLIENT_SECRET": "s",
        "SPOTIFY_REFRESH_TOKEN": "r", "SPOTIFY_PLAYLIST_ID": "pl",
    })


class _Resolver:
    """info_for straight from the item's album_release_date."""
    def info_for(self, item):
        return {"date": item.get("album_release_date"), "precision": "year",
                "source": "spotify_album"}


def _item(uri, year, artist="X", name=None):
    return {"uri": uri, "id": uri, "isrc": None, "name": name or uri,
            "artist": artist, "album_release_date": str(year), "position": 0}


class FakePlaylist:
    """Simulates the Spotify playlist; records every mutating call."""
    def __init__(self, items, *, move_raises_at=None):
        self.items = list(items)
        self.snap = 1
        self.calls = []
        self.move_raises_at = move_raises_at
        self.n_moves = 0
        self.reorder_calls = 0
        self.cached_reads = 0
        self.full_reads = 0

    def _view(self):
        return [dict(it, position=i) for i, it in enumerate(self.items)]

    def fetch_playlist_cached(self, token):
        self.cached_reads += 1
        return f"S{self.snap}", self._view()

    def fetch_playlist(self, token):
        self.full_reads += 1
        return f"S{self.snap}", self._view()

    def move_items(self, token, range_start, insert_before, range_length, snapshot_id):
        self.calls.append(("PUT", {"range_start": range_start, "insert_before": insert_before,
                                   "range_length": range_length, "snapshot_id": snapshot_id}))
        if snapshot_id != f"S{self.snap}":
            raise RuntimeError(f"stale snapshot {snapshot_id}")
        if self.move_raises_at is not None and self.n_moves == self.move_raises_at:
            self.n_moves += 1
            raise RuntimeError("boom")
        self.n_moves += 1
        uris = ordering.apply_moves([it["uri"] for it in self.items],
                                    [{"range_start": range_start,
                                      "insert_before": insert_before,
                                      "range_length": range_length}])
        by = {it["uri"]: it for it in self.items}
        self.items = [by[u] for u in uris]
        self.snap += 1
        return f"S{self.snap}"

    # full-replace path
    def replace_with_verify(self, token, ordered_uris, expected_set):
        self.calls.append(("PUT", {"uris": list(ordered_uris)}))
        by = {it["uri"]: it for it in self.items}
        self.items = [by[u] for u in ordered_uris]
        self.snap += 1
        return True

    def reorder(self, token, ordered_uris):
        self.reorder_calls += 1
        self.calls.append(("PUT", {"uris": list(ordered_uris)}))
        by = {it["uri"]: it for it in self.items}
        self.items = [by[u] for u in ordered_uris]
        self.snap += 1

    def mutations(self):
        return self.calls


def _uris(pl):
    return [it["uri"] for it in pl.items]


def _drifted():
    # years: c=2010 a=1990 b=2000 d=2020 -> desired a b c d
    return [_item("c", 2010), _item("a", 1990), _item("b", 2000), _item("d", 2020)]


def _reversed():
    # fully reversed -> several moves are needed
    return [_item("e", 2040), _item("d", 2030), _item("c", 2020), _item("b", 2010),
            _item("a", 2000)]


def _desired(items):
    return [it["uri"] for it in sorted(
        items, key=lambda it: ordering.sort_key(it, _Resolver().info_for(it)))]


@pytest.fixture
def alerts(monkeypatch):
    sent = []
    monkeypatch.setattr(pipeline.alerting, "send_failure_email",
                        lambda config, *, subject, body: sent.append((subject, body)) or True)
    return sent


def _run(pl, tmp_path, **kw):
    kw.setdefault("dry_run", False)
    return run_reorder(pl, _cfg(), "tok", str(tmp_path / "backups"),
                       now_str="20260723T104000", resolver=_Resolver(), **kw)


def test_in_order_makes_no_mutation(tmp_path):
    pl = FakePlaylist([_item("a", 1990), _item("b", 2000)])
    assert _run(pl, tmp_path, apply=True) == (False, "In order")
    assert pl.calls == [] and pl.full_reads == 0
    assert not os.path.exists(tmp_path / "backups")


def test_drift_default_is_report_only(tmp_path):
    pl = FakePlaylist(_drifted())
    changed, reason = _run(pl, tmp_path)           # apply defaults to False
    assert changed is False and reason.startswith("[report-only]")
    assert "out of place" in reason and "move(s)" in reason
    assert pl.calls == [] and not os.path.exists(tmp_path / "backups")


def test_drift_dry_run_is_report_only_even_when_apply(tmp_path):
    pl = FakePlaylist(_drifted())
    changed, reason = _run(pl, tmp_path, dry_run=True, apply=True)
    assert changed is False and reason.startswith("[report-only]")
    assert pl.calls == []


def test_apply_uses_only_move_bodies_and_reaches_desired(tmp_path):
    pl = FakePlaylist(_drifted())
    want = _desired(pl.items)
    changed, reason = _run(pl, tmp_path, apply=True)
    assert changed is True, reason
    assert _uris(pl) == want
    assert pl.calls, "expected at least one move"
    for verb, body in pl.calls:
        assert verb == "PUT" and "uris" not in body
        assert set(body) == {"range_start", "insert_before", "range_length", "snapshot_id"}
    # snapshot chaining: first uses the read snapshot, then each returned one
    assert [b["snapshot_id"] for _, b in pl.calls] == [f"S{i}" for i in range(1, 1 + len(pl.calls))]
    # backup written first, with the ORIGINAL order
    bp = tmp_path / "backups" / "playlist-20260723T104000.json"
    assert json.load(open(bp))["uris"] == ["c", "a", "b", "d"]
    assert pl.reorder_calls == 0


def test_apply_keeps_duplicates(tmp_path):
    pl = FakePlaylist([_item("c", 2010), _item("a", 1990), _item("c", 2010)])
    changed, _ = _run(pl, tmp_path, apply=True)
    assert changed is True and _uris(pl) == ["a", "c", "c"]


def test_too_many_moves_not_applied(tmp_path):
    items = [_item(f"u{i:02d}", 2000 - i) for i in range(10)]   # fully reversed
    pl = FakePlaylist(items)
    moves = ordering.plan_moves(_uris(pl), _desired(items))
    assert len(moves) > 1
    changed, reason = _run(pl, tmp_path, apply=True, max_moves=len(moves) - 1)
    assert changed is False and reason.startswith("[report-only]")
    assert "REORDER_MAX_MOVES" in reason and "ALLOW_FULL_REPLACE" in reason
    assert pl.calls == [] and not os.path.exists(tmp_path / "backups")


def test_verify_mismatch_restores_via_moves_and_alerts(tmp_path, alerts):
    pl = FakePlaylist(_drifted())
    original = _uris(pl)
    real_fetch = pl.fetch_playlist
    state = {"n": 0}

    def flaky_fetch(token):
        state["n"] += 1
        snap, view = real_fetch(token)
        if state["n"] == 1:                       # the verify read lies
            view = list(reversed(view))
        return snap, view

    pl.fetch_playlist = flaky_fetch
    changed, reason = _run(pl, tmp_path, apply=True)
    assert changed is False and "restored" in reason.lower()
    assert _uris(pl) == original                  # restored by moves
    assert pl.reorder_calls == 0
    assert all("uris" not in b for _, b in pl.calls)
    assert len(alerts) == 1 and "(restored)" in alerts[0][0]


def test_exception_midway_restores(tmp_path, alerts):
    pl = FakePlaylist(_reversed(), move_raises_at=1)
    original = _uris(pl)
    changed, reason = _run(pl, tmp_path, apply=True)
    assert changed is False and "restored" in reason.lower()
    assert _uris(pl) == original
    assert len(alerts) == 1 and "(restored)" in alerts[0][0]


def test_restore_not_a_permutation_sends_critical_alert(tmp_path, alerts):
    pl = FakePlaylist(_drifted(), move_raises_at=0)
    real_fetch = pl.fetch_playlist

    def fetch_with_extra(token):
        snap, view = real_fetch(token)
        return snap, view + [_item("zzz", 2030)]   # someone else changed the playlist

    pl.fetch_playlist = fetch_with_extra
    changed, reason = _run(pl, tmp_path, apply=True)
    assert changed is False
    assert "restore" in reason.lower() and "FAILED" in reason
    assert len(alerts) == 1
    subject, body = alerts[0]
    assert "RESTORE FAILED" in subject
    assert "playlist-20260723T104000.json" in body


def test_restore_move_raises_sends_critical_alert(tmp_path, alerts):
    pl = FakePlaylist(_reversed())
    real_move = pl.move_items
    state = {"n": 0}

    def move(token, rs, ib, rl, snap):
        state["n"] += 1
        if state["n"] == 1:
            return real_move(token, rs, ib, rl, snap)
        raise RuntimeError("write failed")

    pl.move_items = move
    changed, reason = _run(pl, tmp_path, apply=True)
    assert changed is False and "FAILED" in reason and state["n"] >= 2
    assert len(alerts) == 1 and "RESTORE FAILED" in alerts[0][0]
    assert "playlist-20260723T104000.json" in alerts[0][1]


def test_allow_full_replace_uses_old_replace_and_logs(tmp_path, capsys):
    pl = FakePlaylist(_drifted())
    want = _desired(pl.items)
    changed, reason = _run(pl, tmp_path, apply=True, allow_full_replace=True, max_moves=0)
    assert changed is True, reason
    assert _uris(pl) == want
    assert pl.calls == [("PUT", {"uris": want})]
    assert "[reorder] ALLOW_FULL_REPLACE=1: using full replace (last resort)" in capsys.readouterr().err


def test_allow_full_replace_within_max_moves_still_uses_moves(tmp_path, capsys):
    pl = FakePlaylist(_drifted())
    want = _desired(pl.items)
    changed, reason = _run(pl, tmp_path, apply=True, allow_full_replace=True)
    assert changed is True, reason
    assert _uris(pl) == want
    assert pl.calls
    for verb, body in pl.calls:
        assert "uris" not in body
    assert "full replace" not in capsys.readouterr().err


def test_full_replace_requires_apply(tmp_path):
    pl = FakePlaylist(_drifted())
    changed, reason = _run(pl, tmp_path, apply=False, allow_full_replace=True)
    assert changed is False and reason.startswith("[report-only]")
    assert pl.calls == []


def test_full_replace_verify_failure_restores_via_reorder(tmp_path, alerts):
    pl = FakePlaylist(_drifted())
    original = _uris(pl)

    def bad_replace(token, ordered_uris, expected_set):
        raise PlaylistVerifyError("post-replace verify failed")

    pl.replace_with_verify = bad_replace
    changed, reason = _run(pl, tmp_path, apply=True, allow_full_replace=True, max_moves=0)
    assert changed is False and "restored" in reason.lower()
    assert pl.reorder_calls == 1 and _uris(pl) == original
    assert len(alerts) == 1


def test_full_replace_restore_failure_is_critical(tmp_path, alerts):
    pl = FakePlaylist(_drifted())

    def bad_replace(token, ordered_uris, expected_set):
        raise PlaylistVerifyError("post-replace verify failed")

    def bad_reorder(token, ordered_uris):
        pl.reorder_calls += 1
        raise RuntimeError("restore write failed")

    pl.replace_with_verify = bad_replace
    pl.reorder = bad_reorder
    changed, reason = _run(pl, tmp_path, apply=True, allow_full_replace=True, max_moves=0)
    assert changed is False and "FAILED" in reason and pl.reorder_calls == 1
    assert len(alerts) == 1 and "RESTORE FAILED" in alerts[0][0]
    assert "playlist-20260723T104000.json" in alerts[0][1]


# --- restore must itself be verified ------------------------------------- #
def test_moves_restore_acked_but_wrong_order_is_critical(tmp_path, alerts):
    pl = FakePlaylist(_reversed(), move_raises_at=1)    # forward write fails midway
    real_move = pl.move_items
    state = {"restoring": False}

    def silent_move(token, rs, ib, rl, snap):
        if state["restoring"]:                 # acknowledged, but does nothing
            pl.n_moves += 1
            pl.snap += 1
            return f"S{pl.snap}"
        return real_move(token, rs, ib, rl, snap)

    real_fetch = pl.fetch_playlist

    def fetch(token):
        if pl.n_moves >= 2:                    # restore phase begins after the failure
            state["restoring"] = True
        return real_fetch(token)

    pl.move_items = silent_move
    pl.fetch_playlist = fetch
    changed, reason = _run(pl, tmp_path, apply=True)
    assert changed is False and "restore FAILED" in reason
    assert "restored" not in reason.lower().replace("restore failed", "")
    assert len(alerts) == 1 and "RESTORE FAILED" in alerts[0][0]
    assert "order differs from backup" in alerts[0][1]


def test_full_replace_restore_acked_but_wrong_order_is_critical(tmp_path, alerts):
    pl = FakePlaylist(_drifted())

    def bad_replace(token, ordered_uris, expected_set):
        raise PlaylistVerifyError("post-replace verify failed")

    def silent_reorder(token, ordered_uris):   # acknowledged, order left wrong
        pl.reorder_calls += 1
        pl.items = list(reversed(pl.items))

    pl.replace_with_verify = bad_replace
    pl.reorder = silent_reorder
    changed, reason = _run(pl, tmp_path, apply=True, allow_full_replace=True, max_moves=0)
    assert changed is False and "restore FAILED" in reason
    assert len(alerts) == 1 and "RESTORE FAILED" in alerts[0][0]
    assert "order differs from backup" in alerts[0][1]


# --- provisional (edition-dated) reporting -------------------------------- #
class _OrigResolver(_Resolver):
    mode = "original"


def _run_orig(pl, tmp_path, **kw):
    kw.setdefault("dry_run", False)
    return run_reorder(pl, _cfg(), "tok", str(tmp_path / "backups"),
                       now_str="20260723T104000", resolver=_OrigResolver(), **kw)


_PROV = "2 item(s) provisionally ordered by Spotify album date (no original-date record)"


def test_provisional_reported_when_in_order(tmp_path, capsys):
    pl = FakePlaylist([_item("a", 1990, artist="AA", name="one"), _item("b", 2000)])
    changed, reason = _run_orig(pl, tmp_path, apply=True)
    assert changed is False and reason == "In order; " + _PROV
    err = capsys.readouterr().err
    assert "[reorder] provisional date: AA — one (1990)" in err


def test_provisional_appended_to_report_and_applied_reasons(tmp_path):
    pl = FakePlaylist([_item("b", 2000), _item("a", 1990)])
    _c, reason = _run_orig(pl, tmp_path, apply=False)
    assert reason.endswith("; " + _PROV)
    changed, reason = _run_orig(pl, tmp_path, apply=True)
    assert changed is True and reason.endswith("; " + _PROV)


def test_provisional_prints_at_most_20(tmp_path, capsys):
    pl = FakePlaylist([_item(f"u{i:02d}", 1950 + i) for i in range(25)])
    _c, reason = _run_orig(pl, tmp_path, apply=True)
    assert "25 item(s) provisionally" in reason
    assert capsys.readouterr().err.count("[reorder] provisional date:") == 20


def test_no_provisional_note_outside_original_mode(tmp_path):
    pl = FakePlaylist([_item("a", 1990), _item("b", 2000)])
    assert _run(pl, tmp_path, apply=True) == (False, "In order")
