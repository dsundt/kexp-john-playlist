import json
import os
from datetime import datetime, timedelta, timezone

import pytest

from kexp import retry_queue as rq
from kexp.plays import PT
from kexp.retry_queue import RetryQueue

NOW = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)


def fk(artist, song):
    from kexp.matching import fold_key
    return fold_key(artist, song)


def write_nf(path, text):
    path.write_text("timestamp_pt,artist,song,reason\n" + text, encoding="utf-8")


def make(tmp_path, nf_text=""):
    nf = tmp_path / "nf.csv"
    write_nf(nf, nf_text)
    return RetryQueue.load(str(tmp_path / "q.json"), not_found_path=str(nf), now=NOW)


# ---------------------------------------------------------------- backoff

@pytest.mark.parametrize("attempts,days", [(1, 1), (2, 3), (3, 7), (4, 14), (5, 30)])
def test_backoff_table(attempts, days):
    fs = NOW - timedelta(days=2)
    assert rq.next_retry_at(fs, attempts, NOW) == NOW + timedelta(days=days)


def test_monthly_then_yearly_switch():
    fs = NOW - timedelta(days=100)
    assert rq.next_retry_at(fs, 6, NOW) == NOW + timedelta(days=30)
    fs = NOW - timedelta(days=364)
    assert rq.next_retry_at(fs, 9, NOW) == NOW + timedelta(days=30)
    fs = NOW - timedelta(days=365)
    assert rq.next_retry_at(fs, 9, NOW) == NOW + timedelta(days=365)


def test_never_dropped_after_50_attempts(tmp_path):
    q = make(tmp_path)
    q.enqueue("A", "S", now=NOW)
    key = fk("A", "S")
    t = NOW
    for _ in range(50):
        q.record_attempt(key, now=t, status="pending")
        nxt = datetime.fromisoformat(q.entries[key]["next_retry_at"])
        assert nxt > t
        t = nxt
    assert key in q.entries and q.entries[key]["attempts"] == 50


# ---------------------------------------------------------------- reader

def test_read_not_found_rows_legacy_commas(tmp_path):
    p = tmp_path / "nf.csv"
    write_nf(p, '2025-01-01T10:00:00-08:00,Berliner,Symphony no. 35, K. 385 "H": III,not_found\n'
                '2025-01-02T10:00:00-08:00,A,"Quoted, song",not_found\n'
                '\n'
                'bad,row\n'
                '2025-01-03T10:00:00-08:00,,NoArtist,not_found\n')
    rows = rq.read_not_found_rows(str(p))
    assert [r["song"] for r in rows] == ['Symphony no. 35, K. 385 "H": III', "Quoted, song"]
    assert rows[0]["artist"] == "Berliner" and rows[0]["reason"] == "not_found"
    assert rq.read_not_found_rows(str(tmp_path / "missing.csv")) == []


# ---------------------------------------------------------------- seeding

def test_seed_on_missing_file_idempotent_earliest_wins(tmp_path):
    q = make(tmp_path,
             "2025-03-01T10:00:00-08:00,Fiona Apple,The Whole of the Moon,not_found\n"
             "2025-01-01T10:00:00-08:00,fiona apple,the whole of the moon,near_miss\n"
             "2025-02-01 10:00:00,Other,Song,not_found\n")
    assert q.seeded_now and not q.healed and q.meta["seeded"]
    assert len(q.entries) == 2
    e = q.entries[fk("Fiona Apple", "The Whole of the Moon")]
    assert e["first_seen"].startswith("2025-01-01T10:00:00-08:00")
    assert e["source"] == "not_found_csv" and e["next_retry_at"] == NOW.isoformat()
    assert e["airdate"] == e["first_seen"] and e["attempts"] == 0
    naive = q.entries[fk("Other", "Song")]
    assert datetime.fromisoformat(naive["first_seen"]).utcoffset() == PT.utcoffset(
        datetime(2025, 2, 1, 10))
    rows = rq.read_not_found_rows(str(tmp_path / "nf.csv"))
    assert q.seed_from_not_found(rows, now=NOW) == 0
    assert len(q.entries) == 2


def test_unparseable_timestamp_keeps_row(tmp_path):
    q = make(tmp_path, "garbage,Artist,Song,not_found\n")
    e = q.entries[fk("Artist", "Song")]
    assert e["first_seen"] == NOW.isoformat()


def test_existing_valid_file_not_reseeded(tmp_path):
    q = make(tmp_path, "2025-01-01T10:00:00-08:00,A,S,not_found\n")
    q.save(str(tmp_path / "q.json"))
    write_nf(tmp_path / "nf.csv", "2025-01-01T10:00:00-08:00,New,Row,not_found\n")
    q2 = RetryQueue.load(str(tmp_path / "q.json"), not_found_path=str(tmp_path / "nf.csv"),
                         now=NOW)
    assert not q2.seeded_now and not q2.healed
    assert list(q2.entries) == [fk("A", "S")]


@pytest.mark.parametrize("content", ["{not json", "[1,2]", '{"entries": []}',
                                     '{"entries": {"k": 5}}'])
def test_corrupt_self_heals(tmp_path, content, capsys):
    (tmp_path / "q.json").write_text(content)
    write_nf(tmp_path / "nf.csv", "2025-01-01T10:00:00-08:00,A,S,not_found\n")
    q = RetryQueue.load(str(tmp_path / "q.json"), not_found_path=str(tmp_path / "nf.csv"),
                        now=NOW)
    assert q.healed and q.seeded_now
    assert list(q.entries) == [fk("A", "S")]
    assert capsys.readouterr().err


# ---------------------------------------------------------------- enqueue

def test_enqueue_new_and_existing(tmp_path):
    q = make(tmp_path)
    assert q.enqueue("A", "S", now=NOW, airdate=NOW, source="sweep") is True
    key = fk("A", "S")
    e = q.entries[key]
    assert e["next_retry_at"] == (NOW + timedelta(days=1)).isoformat()
    assert e["recording_id"] is None and e["source"] == "sweep" and e["status"] == "pending"
    q.record_attempt(key, now=NOW, status="pending", layer="L2")
    later = NOW + timedelta(days=5)
    cand = {"spotify_id": "x", "uri": "u", "name": "n", "artist": "a", "score": 0.8,
            "reason": "r"}
    assert q.enqueue("a", "s", now=later, recording_id="rid", status="review",
                     best_candidate=cand) is False
    e = q.entries[key]
    assert e["first_seen"] == NOW.isoformat() and e["attempts"] == 1
    assert e["recording_id"] == "rid" and e["status"] == "review"
    assert e["best_candidate"] == cand


# ---------------------------------------------------------------- due

def test_due_ordering_limit_gate_force(tmp_path):
    q = make(tmp_path, "2025-01-01T10:00:00-08:00,Hist,One,not_found\n")
    q.enqueue("B", "b", now=NOW - timedelta(days=3))   # due NOW-2d
    q.enqueue("C", "c", now=NOW - timedelta(days=5))   # due NOW-4d
    q.enqueue("D", "d", now=NOW)                       # not due
    kb, kc, kd, kh = fk("B", "b"), fk("C", "c"), fk("D", "d"), fk("Hist", "One")
    keys = [e["key"] for e in q.due(NOW, limit=10)]
    assert keys == [kc, kb, kh]
    assert [e["key"] for e in q.due(NOW, limit=10, include_historic=False)] == [kc, kb]
    assert [e["key"] for e in q.due(NOW, limit=2)] == [kc, kb]
    forced = [e["key"] for e in q.due(NOW, limit=10, force_keys=[kd, kh])]
    assert forced == [kd, kh, kc, kb]
    assert [e["key"] for e in q.due(NOW, limit=1, force_keys=[kd])] == [kd]
    assert [e["key"] for e in q.due(NOW, limit=10, force_keys=["nope"])] == [kc, kb, kh]


def test_record_attempt_and_resolve_and_stats(tmp_path):
    q = make(tmp_path)
    q.enqueue("A", "S", now=NOW)
    q.enqueue("B", "T", now=NOW, status="review")
    k = fk("A", "S")
    q.record_attempt(k, now=NOW, status="review", layer="L3")
    e = q.entries[k]
    assert e["attempts"] == 1 and e["last_tried"] == NOW.isoformat()
    assert e["last_layer_reached"] == "L3" and e["status"] == "review"
    assert e["next_retry_at"] == (NOW + timedelta(days=1)).isoformat()
    st = q.stats(NOW + timedelta(days=2))
    assert st == {"total": 2, "pending": 0, "review": 2, "due": 2, "historic": 0}
    assert q.resolve(k)["key"] == k
    assert q.resolve(k) is None
    assert len(q.entries) == 1


# ---------------------------------------------------------------- save

def test_save_atomic_sorted_roundtrip(tmp_path, monkeypatch):
    q = make(tmp_path)
    q.enqueue("Zed", "z", now=NOW)
    q.enqueue("Abe", "a", now=NOW)
    path = tmp_path / "sub" / "q.json"
    q.save(str(path))
    assert not os.path.exists(str(path) + ".tmp")
    data = json.loads(path.read_text())
    assert list(data["entries"]) == sorted(data["entries"])
    assert data["meta"]["version"] == 1
    assert path.read_text().startswith("{\n ")  # indent=1
    q2 = RetryQueue.load(str(path), not_found_path=str(tmp_path / "none.csv"), now=NOW)
    assert q2.entries == q.entries and not q2.seeded_now

    # a failing write leaves the previous file intact
    before = path.read_text()
    import kexp.retry_queue as mod
    def boom(p, obj, indent=2):
        raise OSError("disk")
    monkeypatch.setattr(mod, "atomic_write_json", boom)
    with pytest.raises(OSError):
        q.save(str(path))
    assert path.read_text() == before


# ---------------------------------------------------------------- overrides

def test_load_overrides(tmp_path):
    p = tmp_path / "o.json"
    p.write_text(json.dumps({
        "Beck & Bat for Lashes|Let's Get Lost": {"accept": "spotify:track:4uLU6hMCjMI75M1A2tKUQC"},
        "Hot Chip|Ready for the Floor": {"accept": "https://open.spotify.com/track/1234567890abcdefghij?si=x"},
        "Fiona Apple|Moon": {"accept": "4uLU6hMCjMI75M1A2tKUQC"},
        "X|Y": {"reject": True},
        "X|Z": {"reject": False},
        "bad": {"reject": True},
        "A|B": {"accept": "not an id!"},
        "A|C": "accept",
        "A|D": {"foo": 1},
    }))
    ov = rq.load_overrides(str(p))
    assert ov == {
        fk("Beck & Bat for Lashes", "Let's Get Lost"): {"accept": "4uLU6hMCjMI75M1A2tKUQC"},
        fk("Hot Chip", "Ready for the Floor"): {"accept": "1234567890abcdefghij"},
        fk("Fiona Apple", "Moon"): {"accept": "4uLU6hMCjMI75M1A2tKUQC"},
        fk("X", "Y"): {"reject": True},
    }


def test_load_overrides_missing_or_corrupt(tmp_path):
    assert rq.load_overrides(str(tmp_path / "nope.json")) == {}
    p = tmp_path / "o.json"
    p.write_text("{oops")
    assert rq.load_overrides(str(p)) == {}
    p.write_text("[1]")
    assert rq.load_overrides(str(p)) == {}
