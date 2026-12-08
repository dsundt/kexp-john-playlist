"""Coverage audit (offline)."""
import json
from datetime import date, timedelta

import pytest

from kexp import alerting, audit
from kexp.config import Config
from kexp.kexp_client import KexpClient
from kexp.plays import play_key
from tests.test_sweep import (BASE_ENV, FakeResponse, World, add_song, at,  # noqa: F401
                              make_play, read_seen, run, world)

WED = date(2026, 7, 22)
WED_S = "2026-07-22"


@pytest.fixture
def config():
    return Config.from_env(dict(BASE_ENV))


@pytest.fixture
def alerts(monkeypatch):
    sent = []
    monkeypatch.setattr(alerting, "send_failure_email",
                        lambda config, *, subject, body, **kw: sent.append((subject, body)))
    return sent


def ten_plays(world):
    for i in range(10):
        world.plays.append(make_play(f"p{i}", f"Art{i}", f"Song{i}", WED_S, 7 + i // 4, (i % 4) * 10))


def keys(world, n):
    return {play_key(p) for p in world.plays[:n]}


def test_audit_day_counts_only_john_window_trackplays(world):
    ten_plays(world)
    world.plays.append(make_play("brk", "Art", "Break", WED_S, 8, 55, play_type="airbreak"))
    world.plays.append(make_play("late", "Late", "Late", WED_S, 10, 0))     # not < 10:00
    world.plays.append(make_play("noart", "", "Nameless", WED_S, 8, 56))     # unusable
    world.plays.append(make_play("sat", "Sat", "Sat", "2026-07-25", 8, 0))    # other day
    kx = KexpClient(world)
    r = audit.audit_day(kx, WED, keys(world, 7), skip_host_check=True)
    assert r["date"] == WED_S
    assert r["plays"] == 10 and r["examined"] == 7 and r["unexamined"] == 3
    assert r["unexamined_pct"] == pytest.approx(0.3)
    assert len(r["missing"]) == 3
    assert r["missing"][0].startswith("Art")
    assert all(" — " in m for m in r["missing"])


def test_audit_host_check_excludes_non_john_shows(world):
    ten_plays(world)
    kx = KexpClient(world)           # World answers show lookups with {} -> not John
    r = audit.audit_day(kx, WED, set(), skip_host_check=False)
    assert r["plays"] == 0 and r["unexamined_pct"] == 0.0


def test_over_ten_percent_unexamined_alerts(world, config, alerts):
    ten_plays(world)
    r = audit.run_coverage_audit(KexpClient(world), config, WED, keys(world, 8),
                                 skip_host_check=True)
    assert r["unexamined"] == 2 and r["unexamined_pct"] == pytest.approx(0.2)
    assert len(alerts) == 1
    subject, body = alerts[0]
    assert "COVERAGE AUDIT" in subject and "20%" in subject
    assert "Art8" in body and "Art9" in body


def test_exactly_ten_percent_does_not_alert(world, config, alerts):
    ten_plays(world)
    r = audit.run_coverage_audit(KexpClient(world), config, WED, keys(world, 9),
                                 skip_host_check=True)
    assert r["unexamined_pct"] == pytest.approx(0.1)
    assert alerts == []
    assert json.load(open("data/coverage.json"))[WED_S]["unexamined"] == 1


def test_kexp_failure_is_caught_and_coverage_written(world, config, alerts):
    ten_plays(world)
    world.kexp_fail = lambda after: True
    r = audit.run_coverage_audit(KexpClient(world), config, WED, set(),
                                 skip_host_check=True)
    assert "error" in r and r["date"] == WED_S
    assert alerts == []
    assert "error" in json.load(open("data/coverage.json"))[WED_S]


def test_sweep_writes_coverage_into_heartbeat(world):
    add_song(world, "w1", "Wed Artist", "Wed Song", WED_S, 8, 0)
    add_song(world, "t1", "Band A", "Thu Song", "2026-07-23", 8, 10)
    run(world, at("2026-07-23", 10, 6))
    hb = json.load(open("data/heartbeat.json"))
    cov = hb["coverage"]
    assert cov["date"] == WED_S
    assert cov["plays"] == 1 and cov["unexamined"] == 1
    assert "jr::t1" in read_seen()["keys"]


def _shows_fail(monkeypatch):
    real_get = World.get

    def get(self, url, **kw):
        if "/v2/shows/" in url:
            self.calls.append({"method": "get", "url": url, **kw})
            return FakeResponse(404, None, text="nope")
        return real_get(self, url, **kw)

    monkeypatch.setattr(World, "get", get)


def test_host_lookup_errors_count_as_unexamined_and_alert(world, config, alerts, monkeypatch):
    ten_plays(world)
    _shows_fail(monkeypatch)
    # Every play examined, but every host lookup errors -> all unknown.
    r = audit.run_coverage_audit(KexpClient(world), config, WED, keys(world, 10),
                                 skip_host_check=False)
    assert r["host_lookup_errors"] == 10
    assert r["plays"] == 10 and r["unexamined"] == 10
    assert r["unexamined_pct"] == pytest.approx(1.0)
    assert len(alerts) == 1
    assert "10 of those had a failed show-host lookup" in alerts[0][1]
    assert json.load(open("data/coverage.json"))[WED_S]["host_lookup_errors"] == 10


def test_successful_non_john_plays_do_not_count(world, config, alerts):
    ten_plays(world)
    r = audit.run_coverage_audit(KexpClient(world), config, WED, set(),
                                 skip_host_check=False)   # lookups succeed -> not John
    assert r["plays"] == 0 and r["host_lookup_errors"] == 0
    assert r["unexamined_pct"] == 0.0
    assert alerts == []


def test_save_result_keeps_only_last_keep_days(tmp_path):
    path = str(tmp_path / "coverage.json")
    start = date(2026, 1, 1)
    n = audit.KEEP_DAYS + 5
    for i in range(n):
        d = (start + timedelta(days=i)).isoformat()
        audit.save_result({"date": d, "plays": i}, path)
    data = json.load(open(path))
    assert len(data) == audit.KEEP_DAYS
    assert min(data) == (start + timedelta(days=5)).isoformat()
    assert max(data) == (start + timedelta(days=n - 1)).isoformat()
    assert audit.latest_coverage(path)["plays"] == n - 1
