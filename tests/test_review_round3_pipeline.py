"""Review round 3: gapped-playlist reorder, confirmed pending entries, host-lookup errors."""
import pytest

import kexp.pipeline as pipeline
from kexp import ledger as ledger_mod
from kexp import pending as pending_mod
from tests.conftest import FakeResponse
from tests.test_insertion import NOW, cand, env  # noqa: F401  (env is a fixture)
from tests.test_recovery import DAYS, NOW as RNOW
from tests.test_reorder_repair import FakePlaylist, _item, _run
from tests.test_sweep import (  # noqa: F401  (world is a fixture)
    World, add_song, read_seen, run, world)


# --------------------------------------------------------------------------- #
# A) reorder never applies logical moves to a playlist with skipped null rows
# --------------------------------------------------------------------------- #
class GappedPlaylist(FakePlaylist):
    """Physical rows [A, B, null, C]: the reader skips the null row."""
    def _view(self):
        v = super()._view()
        return [dict(it, position=i if i < 2 else i + 1) for i, it in enumerate(v)]


def test_reorder_with_null_row_gap_is_report_only(tmp_path):
    pl = GappedPlaylist([_item("A", 2000), _item("B", 1980), _item("C", 1990)])
    changed, reason = _run(pl, tmp_path, apply=True)
    assert changed is False and reason.startswith("[report-only]")
    assert "null" in reason
    assert pl.calls == []


def test_restore_via_moves_refuses_gapped_playlist():
    pl = GappedPlaylist([_item("A", 2000), _item("B", 1980), _item("C", 1990)])
    with pytest.raises(RuntimeError, match="null"):
        pipeline._restore_via_moves(pl, "tok", ["B", "A", "C"])
    assert pl.calls == []


def test_reorder_without_gaps_still_applies(tmp_path):
    pl = FakePlaylist([_item("A", 2000), _item("B", 1980), _item("C", 1990)])
    changed, _reason = _run(pl, tmp_path, apply=True)
    assert changed is True
    assert [it["uri"] for it in pl.items] == ["B", "C", "A"]


# --------------------------------------------------------------------------- #
# B) an entry confirmed by a recovery reconcile keeps its owed outputs
# --------------------------------------------------------------------------- #
def test_recovery_confirmed_entry_gets_outputs_even_if_later_removed(env):
    c = cand("n1", "Zzz", "Late", "2015-01-01")
    c.update(sinks={"feed": True, "daily_csv": True},
             day=NOW.date().isoformat(), now=NOW.isoformat())
    pending_mod.save(pipeline.PENDING_PATH, [c])

    pipeline.reconcile_pending(["spotify:track:n1"], set(), config=env, now_pt=NOW,
                               allow_feed=False, allow_daily_csv=False)
    assert len(ledger_mod.read(ledger_mod.LEDGER_PATH)) == 1

    # Track removed before the next live run: outputs are still completed.
    n = pipeline.reconcile_pending([], set(), config=env, now_pt=NOW)
    assert n == 1
    with open(pipeline.FEED_PATH, encoding="utf-8") as f:
        assert f.read().count('<guid isPermaLink="false">n1</guid>') == 1
    assert [r["spotify_id"] for r in pipeline.read_daily_rows(NOW.date())] == ["n1"]
    assert len(ledger_mod.read(ledger_mod.LEDGER_PATH)) == 1
    assert pending_mod.load(pipeline.PENDING_PATH) == []


# --------------------------------------------------------------------------- #
# C) a failed host lookup keeps the recovery day open
# --------------------------------------------------------------------------- #
def test_failed_host_lookup_keeps_recovery_day_open(world, monkeypatch):
    add_song(world, "tA", "Good Artist", "Good Tune", DAYS[0], 8, 30)
    real_get = World.get

    def get(self, url, **kw):
        if "/v2/shows/" in url:
            self.calls.append({"method": "get", "url": url, **kw})
            return FakeResponse(502, None, text="bad gateway")
        return real_get(self, url, **kw)

    monkeypatch.setattr(World, "get", get)
    one_day = {"RECOVER_FROM": DAYS[0], "RECOVER_TO": DAYS[0], "JR_SKIP_HOST_CHECK": "0"}
    run(world, RNOW, **one_day)
    assert not read_seen()["flags"].get(f"recover_done_{DAYS[0]}")
    assert world.playlist == []
