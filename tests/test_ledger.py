"""Ledger: schema, tolerant reads, dedupe, atomic writes; save_seen atomicity."""
import json
import os
from datetime import datetime

import pytest

import kexp.pipeline as pipeline
from kexp import ledger
from tests.test_sweep import PT

SCHEMA = {"spotify_id", "isrc", "kexp_track_id", "artist", "song", "first_aired_at",
          "added_via", "release_date", "release_date_source",
          "release_date_precision", "ledger_at", "release_version",
          "kexp_recording_id", "kexp_release_group_id", "kexp_artist_ids"}


def entry(sid, song="S"):
    return {"spotify_id": sid, "artist": "A", "song": song, "added_via": "live"}


def candidate(**over):
    c = {"id": "sp1", "isrc": "ISRC1", "kexp": {"track_id": "k1"},
         "display_artist": "Band", "display_song": "Tune",
         "first_aired_at": "2026-07-23T08:10:00-07:00", "added_via": "sweep",
         "album_release_date": "1999-05-01", "album_release_date_precision": "day"}
    c.update(over)
    return c


def test_append_read_round_trip(tmp_path):
    p = str(tmp_path / "data" / "ledger.jsonl")
    assert ledger.read(p) == []
    assert ledger.append(p, [entry("a"), entry("b")]) == 2
    assert ledger.append(p, [entry("c")]) == 1
    assert [e["spotify_id"] for e in ledger.read(p)] == ["a", "b", "c"]
    assert open(p).read().endswith("\n")


def test_entry_from_candidate_schema():
    now = datetime(2026, 7, 23, 10, 6, tzinfo=PT)
    e = ledger.entry_from_candidate(candidate(), now)
    assert set(e) == SCHEMA
    assert e == {
        "spotify_id": "sp1", "isrc": "ISRC1", "kexp_track_id": "k1",
        "artist": "Band", "song": "Tune",
        "first_aired_at": "2026-07-23T08:10:00-07:00", "added_via": "sweep",
        "release_date": "1999-05-01", "release_date_source": "spotify_album",
        "release_date_precision": "day", "ledger_at": now.isoformat(),
        "release_version": None, "kexp_recording_id": None,
        "kexp_release_group_id": None, "kexp_artist_ids": None}
    assert e["ledger_at"].endswith("-07:00")
    json.dumps(e)


def test_entry_uses_resolved_release_and_extra_kexp_fields():
    now = datetime(2026, 7, 23, 10, 6, tzinfo=PT)
    c = candidate(
        kexp={"track_id": "k1", "recording_id": "rec", "release_group_id": "rg",
              "artist_ids": ["a1"]},
        release={"date": "1971-03", "precision": "month", "source": "mb_recording",
                 "version": "original"})
    e = ledger.entry_from_candidate(c, now)
    assert (e["release_date"], e["release_date_source"], e["release_date_precision"]) == (
        "1971-03", "mb_recording", "month")
    assert e["release_version"] == "original"
    assert (e["kexp_recording_id"], e["kexp_release_group_id"], e["kexp_artist_ids"]) == (
        "rec", "rg", ["a1"])


def test_entry_without_release_date_and_precision_inference():
    now = datetime(2026, 7, 23, 10, 6, tzinfo=PT)
    e = ledger.entry_from_candidate(
        candidate(album_release_date="", album_release_date_precision=None), now)
    assert set(e) == SCHEMA
    assert e["release_date"] is None and e["release_date_source"] is None
    assert e["release_date_precision"] is None
    e = ledger.entry_from_candidate(
        candidate(album_release_date="1999", album_release_date_precision=None), now)
    assert e["release_date_precision"] == "year"


def test_truncated_final_line_tolerated_and_dropped_on_append(tmp_path):
    p = str(tmp_path / "ledger.jsonl")
    good = [json.dumps(entry("a")), json.dumps(entry("b"))]
    with open(p, "w") as f:
        f.write("\n".join(good) + '\n{"spotify_id": "c", "art')   # no newline
    assert [e["spotify_id"] for e in ledger.read(p)] == ["a", "b"]

    assert ledger.append(p, [entry("d")]) == 1
    text = open(p).read()
    lines = text.splitlines()
    assert [json.loads(ln)["spotify_id"] for ln in lines] == ["a", "b", "d"]
    assert text.endswith("\n")


def test_duplicate_spotify_id_read_keeps_first_and_append_skips(tmp_path):
    p = str(tmp_path / "ledger.jsonl")
    with open(p, "w") as f:
        f.write(json.dumps(entry("a", "first")) + "\n")
        f.write(json.dumps(entry("a", "second")) + "\n")
        f.write(json.dumps(entry("b")) + "\n")
    got = ledger.read(p)
    assert [(e["spotify_id"], e["song"]) for e in got] == [("a", "first"), ("b", "S")]

    before = open(p).read()
    assert ledger.append(p, [entry("a", "third"), entry("b")]) == 0
    assert open(p).read() == before                 # nothing to add -> untouched
    assert ledger.append(p, [entry("a"), entry("c"), entry("c")]) == 1
    assert [e["spotify_id"] for e in ledger.read(p)] == ["a", "b", "c"]


def test_append_is_atomic_when_replace_fails(tmp_path, monkeypatch):
    p = str(tmp_path / "ledger.jsonl")
    ledger.append(p, [entry("a")])
    before = open(p).read()

    def boom(*a, **k):
        raise OSError("disk gone")
    with monkeypatch.context() as m:
        m.setattr(os, "replace", boom)
        with pytest.raises(OSError):
            ledger.append(p, [entry("b")])
    assert open(p).read() == before
    assert [e["spotify_id"] for e in ledger.read(p)] == ["a"]


def test_save_seen_is_atomic(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    os.makedirs("data")
    pipeline.save_seen({"keys": ["jr::old"], "flags": {}})
    before = open("data/seen.json").read()

    def boom(*a, **k):
        raise OSError("disk gone")
    with monkeypatch.context() as m:
        m.setattr(os, "replace", boom)
        with pytest.raises(OSError):
            pipeline.save_seen({"keys": ["jr::old", "jr::new"], "flags": {"x": True}})
    assert open("data/seen.json").read() == before
    assert json.load(open("data/seen.json"))["keys"] == ["jr::old"]
