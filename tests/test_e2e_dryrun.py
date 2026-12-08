"""Task 12: end-to-end dry-run — DO_SPOTIFY_ADDS=0 mutates nothing.

Drives kexp.pipeline.main() with a URL-routing fake session and a fixed clock
set past the dedupe gate (weekday 10:30 PT) on a playlist that contains a dup.
Asserts: no playlist mutation (no DELETE, no PUT, no POST to the tracks
endpoint) and the heartbeat is still written.
"""
import json
import os

from datetime import datetime
from zoneinfo import ZoneInfo

from kexp.pipeline import main, PLAYLIST_ITEMS_TPL
from tests.conftest import FakeResponse
from tests.test_sweep import world  # noqa: F401  (fixture used by the sweep e2e test)

PT = ZoneInfo("America/Los_Angeles")

_DUP_TRACK = {
    "uri": "spotify:track:a", "id": "a", "name": "Song",
    "artists": [{"name": "X"}], "album": {"release_date": "2020"},
    "external_ids": {"isrc": "I1"},
}


class RoutingSession:
    """Fake session that answers by URL substring, order-independent."""
    def __init__(self):
        self.calls = []

    def _record(self, method, url, **kw):
        self.calls.append({"method": method, "url": url, **kw})

    def post(self, url, **kw):
        self._record("post", url, **kw)
        if "accounts.spotify.com/api/token" in url:
            return FakeResponse(200, {"access_token": "tok"})
        return FakeResponse(201, {})

    def get(self, url, **kw):
        self._record("get", url, **kw)
        if "api.spotify.com/v1/playlists" in url:
            return FakeResponse(200, {"snapshot_id": "S1",
                                      "items": [{"track": _DUP_TRACK}, {"track": _DUP_TRACK}]})
        if "kexp.org" in url:
            return FakeResponse(200, {"results": []})
        return FakeResponse(200, {})

    def put(self, url, **kw):
        self._record("put", url, **kw)
        return FakeResponse(200, {})

    def delete(self, url, **kw):
        self._record("delete", url, **kw)
        return FakeResponse(200, {"snapshot_id": "S2"})


def test_e2e_dry_run_no_mutations(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    # Skip the one-time backfill so the run only exercises live + gates.
    os.makedirs("data", exist_ok=True)
    with open("data/seen.json", "w") as f:
        json.dump({"keys": [], "flags": {"backfill_done_range": True}}, f)

    env = {
        "SPOTIFY_CLIENT_ID": "i", "SPOTIFY_CLIENT_SECRET": "s",
        "SPOTIFY_REFRESH_TOKEN": "r", "SPOTIFY_PLAYLIST_ID": "pl",
        "DO_SPOTIFY_ADDS": "0",   # dry-run
        "DO_EMAIL": "0",          # keep SMTP out of the test entirely
    }
    now = datetime(2026, 7, 23, 10, 30, tzinfo=PT)  # Thursday, past dedupe gate

    session = RoutingSession()
    main(session=session, env=env, now=now)

    playlist_url = PLAYLIST_ITEMS_TPL.format(playlist_id="pl")
    # No mutating playlist calls whatsoever.
    assert not any(c["method"] == "delete" for c in session.calls)
    assert not any(c["method"] == "put" for c in session.calls)
    assert not any(c["method"] == "post" and c["url"] == playlist_url
                   for c in session.calls), "dry-run must not POST adds/reorder to the playlist"

    # Heartbeat still written despite zero mutations.
    assert os.path.exists("data/heartbeat.json")
    hb = json.load(open("data/heartbeat.json"))
    assert "timestamp" in hb and "counts" in hb


# --------------------------------------------------------------------------- #
# Sweep + sorted insertion + recovery dry run, end to end (fakes only).
# --------------------------------------------------------------------------- #
def _dated_track(ts, tid, artist, song, release_date):
    t = ts.make_track(tid, artist, song)
    t["album"] = {"release_date": release_date, "release_date_precision": "day"}
    return t


def _snapshot_files():
    out = {}
    for root, _dirs, files in os.walk("."):
        for name in files:
            path = os.path.join(root, name)
            with open(path, "rb") as f:
                out[path] = f.read()
    return out


def test_e2e_sweep_insertion_recovery(world, capsys):
    from kexp import ledger
    from tests import test_sweep as ts

    def say(msg):
        with capsys.disabled():
            print(f"[e2e] {msg}")

    D = ts.THU   # a Thursday show day
    base = [("a", "Old Band", "Oldie", "1970-01-01"), ("b", "Mid Band", "Middie", "1985-01-01"),
            ("c", "Nineties", "Grunge", "1995-01-01"), ("d", "Naughties", "Emo", "2005-01-01"),
            ("e", "Recent", "Newish", "2015-01-01")]
    world.playlist = [_dated_track(ts, f"pl{k}", a, s, d) for k, a, s, d in base]
    names = {t["uri"]: t["name"] for t in world.playlist}

    # P (aired 07:20, released 1990) is outside a 08:40 live lookback; L (08:30, 2010) is inside.
    ts.add_song(world, "tp", "Missed Band", "Missed Song", D, 7, 20, in_catalog=False)
    ts.add_song(world, "tl", "Live Band", "Live Song", D, 8, 30, in_catalog=False)
    world.catalog.append(_dated_track(ts, "spP", "Missed Band", "Missed Song", "1990-06-01"))
    world.catalog.append(_dated_track(ts, "spL", "Live Band", "Live Song", "2010-06-01"))
    for t in world.catalog:
        names[t["uri"]] = t["name"]

    def order():
        return [names.get(t["uri"], t["uri"]) for t in world.playlist]

    env_real = {"RELEASE_DATE_SOURCE": "spotify_album"}
    env_dry = {"DO_SPOTIFY_ADDS": "0", "RECOVER_FROM": D, "RECOVER_TO": D,
               "RELEASE_DATE_SOURCE": "spotify_album"}

    # (a) live tick at 08:40
    ts.run(world, ts.at(D, 8, 40), **env_real)
    assert order() == ["Oldie", "Middie", "Grunge", "Emo", "Live Song", "Newish"]
    assert "jr::tp" not in ts.read_seen()["keys"]
    say(f"{D} 08:40 live tick: missed 'Missed Song' (aired 07:20, outside the 30-min "
        f"lookback); added 'Live Song' (aired 08:30) at position 4")
    say(f"playlist now: {order()}")

    # (b) recovery dry run mutates nothing
    before = _snapshot_files()
    n_calls = len(world.calls)
    ts.run(world, ts.at(D, 8, 50), **env_dry)
    after = _snapshot_files()
    with open("data/recovery_plan.json") as f:
        plan = json.load(f)
    assert plan["dry_run"] is True
    assert plan["counts"]["new_songs"] == 1
    assert [s["song"] for s in plan["songs"]] == ["Missed Song"]
    assert plan["songs"][0]["planned_position"] == 2
    changed = {p for p in set(before) | set(after) if before.get(p) != after.get(p)}
    assert changed - {"./data/recovery_plan.json", "./data/playlist_cache.json"} == set()
    mutating = [c for c in world.calls[n_calls:]
                if c["method"] in ("put", "delete")
                or (c["method"] == "post" and "/tracks" in c["url"])]
    assert mutating == []
    say(f"recovery dry run: plan counts {plan['counts']['new_songs']} new song "
        f"({plan['songs'][0]['artist']} — {plan['songs'][0]['song']}), planned position "
        f"{plan['songs'][0]['planned_position']}; no POST/PUT/DELETE, feed/seen unchanged")

    # (c) 10:06 tick: the sweep finds P and inserts it at its sorted position
    n_posts = len(world.playlist_posts())
    ts.run(world, ts.at(D, 10, 6), **env_real)
    posts = world.playlist_posts()[n_posts:]
    assert len(posts) == 1 and posts[0]["json"]["position"] == 2
    assert order() == ["Oldie", "Middie", "Missed Song", "Grunge", "Emo", "Live Song", "Newish"]
    assert "jr::tp" in ts.read_seen()["keys"]
    assert ts.read_seen()["flags"][f"sweep_done_{D}"] is True
    via = {e["song"]: e["added_via"] for e in ledger.read("data/ledger.jsonl")}
    assert via == {"Live Song": "live", "Missed Song": "sweep"}
    say("10:06 sweep found 'Missed Song' and inserted it at position 2 "
        "(release 1990, between 1985 and 1995)")
    say(f"playlist now: {order()}")

    # (d) a second recovery dry run has nothing left to add
    ts.run(world, ts.at(D, 10, 20), **env_dry)
    with open("data/recovery_plan.json") as f:
        plan2 = json.load(f)
    assert plan2["counts"]["new_songs"] == 0 and plan2["songs"] == []
    say(f"second recovery dry run: {plan2['counts']['new_songs']} new songs "
        f"(counts: {plan2['counts']})")


def test_sweep_kexp_502_then_200_is_retried_and_play_processed(world):
    """KEXP answers 502 once for the sweep window, then 200: retried, added, then seen."""
    from kexp import ledger
    from tests import test_sweep as ts

    D = ts.THU
    ts.add_song(world, "t1", "Band A", "Early Song", D, 8, 10)
    sweep_start = ts.at(D, 7).isoformat()
    failures = []

    def flaky(after):
        if after == sweep_start and not failures:
            failures.append(after)
            return True
        return False

    world.kexp_fail = flaky
    ts.run(world, ts.at(D, 10, 6))

    assert failures == [sweep_start]                          # the 502 really happened
    assert world.window_starts().count(sweep_start) == 2      # ...and was retried
    assert "jr::t1" in ts.read_seen()["keys"]
    assert ts.read_seen()["flags"][f"sweep_done_{D}"] is True
    assert [e["song"] for e in ledger.read("data/ledger.jsonl")] == ["Early Song"]
    assert len(world.playlist) == 1
