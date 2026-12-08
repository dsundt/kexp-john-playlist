import importlib.util
import json
import os

import pytest

from tests.conftest import FakeResponse
from kexp import release_dates as rd

_SCRIPT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                       "scripts", "release_date_report.py")
_spec = importlib.util.spec_from_file_location("release_date_report", _SCRIPT)
rep = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(rep)


class MBSession:
    """Fake MusicBrainz session routed by path; unrouted paths are 404."""

    def __init__(self, routes=None):
        self.routes = routes or {}
        self.calls = []

    def get(self, url, **kw):
        path = url[len(rd.MB_BASE):]
        self.calls.append(path)
        body = self.routes.get(path)
        return FakeResponse(200, body) if body is not None else FakeResponse(404)


class ExplodingSession:
    def get(self, *a, **kw):
        raise AssertionError("network used")


@pytest.fixture(autouse=True)
def fast_mb(monkeypatch):
    real = rd.MusicBrainz
    monkeypatch.setattr(rd, "MusicBrainz",
                        lambda session: real(session, sleep=lambda s: None, min_interval=0))


def uri(n):
    return f"spotify:track:sp{n}"


def item(n, name, artist, date, **kw):
    d = {"uri": uri(n), "id": f"sp{n}", "isrc": None, "name": name, "artist": artist,
         "album_release_date": date, "album_release_date_precision": "day" if len(date) == 10 else "year",
         "album_name": "Album", "album_type": "album", "position": n}
    d.update(kw)
    return d


def rec_body(date, title="Song"):
    return {"title": title, "disambiguation": "", "first-release-date": date, "relations": []}


def make_inputs(tmp_path):
    items = [
        item(1, "Remastered Song", "Band A", "2011-03-01", album_name="Album (2011 Remaster)"),
        item(2, "Hit Song", "Band B", "2005-06-06", album_type="compilation"),
        item(3, "Heroes", "Band C", "1977-10-14"),
        # sp4: no metadata at all
        item(5, "Overridden", "Band E", "2010-01-01"),
        item(6, "Plain F", "Band F", "1990-01-01"),
        item(7, "Plain G", "Band G", "1995-05-05"),
        item(8, "Plain H", "Band H", "2001-01-01"),
        item(9, "Plain I", "Band I", "1985"),
        item(10, "Plain J", "Band J", "2020-02-02"),
    ]
    backup = tmp_path / "backup.json"
    backup.write_text(json.dumps({"snapshot_id": "snap1", "uris": [uri(n) for n in range(1, 11)]}))
    cache = tmp_path / "playlist_cache.json"
    cache.write_text(json.dumps({"snapshot_id": "snap1", "items": items}))
    ledger = tmp_path / "ledger.jsonl"
    ledger.write_text("\n".join(json.dumps(e) for e in [
        {"spotify_id": "sp1", "song": "Remastered Song", "recording_id": "rec1",
         "first_aired_at": "2026-12-01T08:00:00-08:00"},
        {"spotify_id": "sp2", "song": "Hit Song", "recording_id": "rec2",
         "first_aired_at": "2026-12-01T08:10:00-08:00"},
        {"spotify_id": "sp3", "song": "Heroes (Live on KEXP)", "album": "Live on KEXP",
         "recording_id": "rec3", "first_aired_at": "2026-12-01T08:20:00-08:00"},
    ]) + "\n")
    (tmp_path / "overrides.json").write_text(json.dumps({"sp5": "1999-09-09"}))
    return {"backup": backup, "cache": cache, "ledger": ledger}


ROUTES = {
    "/recording/rec1": rec_body("1971-11-08"),
    "/recording/rec2": rec_body("1985-01-01"),
    "/recording/rec3": rec_body("2016-05-05", title="Heroes (Live on KEXP)"),
}


def argv(tmp_path, *extra):
    return ["--out-dir", str(tmp_path / "out"),
            "--backup", str(tmp_path / "backup.json"),
            "--playlist-cache", str(tmp_path / "playlist_cache.json"),
            "--ledger", str(tmp_path / "ledger.jsonl"),
            "--cache", str(tmp_path / "rd_cache.json"),
            "--overrides", str(tmp_path / "overrides.json"), *extra]


def snapshot(tmp_path):
    return {str(p): p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()
            and "out" not in p.relative_to(tmp_path).parts[:1]}


def test_end_to_end_offline_files(tmp_path, capsys):
    make_inputs(tmp_path)
    backup_bytes = (tmp_path / "backup.json").read_bytes()
    before = snapshot(tmp_path)
    session = MBSession(ROUTES)
    rc = rep.main(argv(tmp_path, "--sample", "50"), env={}, mb_session=session)
    assert rc == 0
    out = tmp_path / "out" / "release_date_comparison.md"
    assert out.exists()
    assert capsys.readouterr().out.strip() == str(out)
    md = out.read_text()

    # nothing written outside out-dir, backup untouched, cache not saved
    assert (tmp_path / "backup.json").read_bytes() == backup_bytes
    assert snapshot(tmp_path) == before
    assert not (tmp_path / "rd_cache.json").exists()
    assert sorted(p.name for p in (tmp_path / "out").iterdir()) == ["release_date_comparison.md"]

    for heading in ("## 1. Summary", "## 2. Largest moves", "## 3. Anomaly classes",
                    "## 4. Examples", "## How this was produced"):
        assert heading in md
    assert "Total URIs in backup: 10" in md
    assert "With metadata: 9" in md
    assert "No metadata: 1" in md
    assert "`spotify:track:sp4`" in md
    assert "Sampled and resolved against all sources: 9" in md
    assert "mb_recording: 3" in md and "override: 1" in md and "spotify_album: 5" in md
    assert "Tracks whose date changes: 4" in md
    assert "Tracks whose YEAR changes: 4" in md
    assert "Tracks whose position changes:" in md and "Position shift: median" in md
    # remaster, compilation, live, override all in the largest moves
    assert "2011-03-01 → 1971-11-08" in md and "| reissue |" in md
    assert "2005-06-06 → 1985-01-01" in md and "| compilation |" in md
    assert "1977-10-14 → 2016-05-05" in md
    assert "2010-01-01 → 1999-09-09" in md and "| override |" in md
    # every anomaly class listed, including zero counts
    for cls in rep.ANOMALY_CLASSES:
        assert f"- {cls}: " in md
    assert "- version_mismatch: 1" in md
    assert "- sources_disagree: 0" in md
    # a single distinct version: explicit statement
    assert "Distinct-version tracks in the sample: 1." in md
    assert "Only 1 distinct version(s) found in the sample" in md
    assert "Band C - Heroes" in md
    # footer
    assert "MusicBrainz requests made: 3" in md
    assert sorted(session.calls) == ["/recording/rec1", "/recording/rec2", "/recording/rec3"]
    assert "Nothing on Spotify was changed" in md
    assert "--sample 50" in md and "Network: on" in md


def test_offline_flag_makes_zero_mb_requests(tmp_path, capsys):
    make_inputs(tmp_path)
    rc = rep.main(argv(tmp_path, "--offline"), env={}, mb_session=ExplodingSession())
    assert rc == 0
    md = (tmp_path / "out" / "release_date_comparison.md").read_text()
    assert "MusicBrainz requests made: 0" in md and "Network: off" in md
    # without MB the remaster keeps its Spotify date; the override applies, and the
    # live version (no credible date) falls back to its first KEXP air date
    assert "Tracks whose date changes: 2" in md
    assert "1977-10-14 → 2026-12-01" in md and "kexp_first_air" in md
    assert not (tmp_path / "rd_cache.json").exists()


def test_save_cache_only_when_asked(tmp_path):
    make_inputs(tmp_path)
    rep.main(argv(tmp_path, "--save-cache"), env={}, mb_session=MBSession(ROUTES))
    data = json.loads((tmp_path / "rd_cache.json").read_text())
    assert data["tracks"]["sp1"]["date"] == "1971-11-08"


def test_offline_with_save_cache_is_rejected_and_writes_nothing(tmp_path):
    make_inputs(tmp_path)
    with pytest.raises(SystemExit) as e:
        rep.main(argv(tmp_path, "--offline", "--save-cache"), env={},
                 mb_session=ExplodingSession())
    assert e.value.code == 2
    assert not (tmp_path / "rd_cache.json").exists()
    assert not (tmp_path / "out").exists()


def test_at_least_five_distinct_versions_in_examples(tmp_path):
    items = {}
    ledger = {}
    uris = []
    for n in range(1, 31):
        it = item(n, f"Song {n}", f"Artist {n}", f"{1990 + n % 5}-01-01")
        items[it["uri"]] = it
        uris.append(it["uri"])
        if n <= 8:
            ledger[it["id"]] = {"spotify_id": it["id"], "song": f"Song {n} (Live)",
                                "first_aired_at": "2026-01-01T08:00:00-08:00"}
    before = rd.ReleaseDateResolver("spotify_album", cache_path=str(tmp_path / "c"),
                                    overrides_path=str(tmp_path / "o"))
    after = rd.ReleaseDateResolver("original", mb=rep.NoMusicBrainz(), cache_path=str(tmp_path / "c"),
                                   overrides_path=str(tmp_path / "o"))
    md = rep.build_report(uris, items, ledger, before, after, {i["id"] for i in items.values()})
    assert "Distinct-version tracks in the sample: 8." in md
    assert "distinct version(s) found" not in md
    examples = md.split("## 4. Examples")[1].split("## How this was produced")[0]
    assert examples.count("distinct_version |") >= 5
    assert "## 4. Examples (25)" in md


def test_sample_is_deterministic_and_evenly_spaced():
    assert rep.sample_indices(10, 5) == [0, 2, 4, 6, 8]
    assert rep.sample_indices(3, 10) == [0, 1, 2]
    assert rep.sample_indices(10, 0) == []
    assert rep.sample_indices(1000, 150) == rep.sample_indices(1000, 150)
    assert len(rep.sample_indices(1000, 150)) == 150


def test_exit_2_when_metadata_unavailable(tmp_path, capsys):
    make_inputs(tmp_path)
    (tmp_path / "playlist_cache.json").unlink()
    rc = rep.main(argv(tmp_path), env={}, mb_session=ExplodingSession())
    assert rc == 2
    err = capsys.readouterr().err
    assert "playlist_cache.json" in err and "SPOTIFY_REFRESH_TOKEN" in err
    assert not (tmp_path / "out").exists()


def test_exit_2_when_backup_missing(tmp_path, capsys):
    make_inputs(tmp_path)
    (tmp_path / "backup.json").unlink()
    assert rep.main(argv(tmp_path), env={}) == 2
    assert "backup" in capsys.readouterr().err


def test_reads_playlist_read_only_when_cache_missing_and_env_set(tmp_path):
    make_inputs(tmp_path)
    items = json.loads((tmp_path / "playlist_cache.json").read_text())["items"]
    (tmp_path / "playlist_cache.json").unlink()
    calls = []

    class Client:
        def __init__(self, cfg):
            assert cfg.playlist_id == "pl"

        def refresh_token(self):
            calls.append("refresh")
            return "tok"

        def fetch_playlist(self, token):
            calls.append(("fetch", token))
            return "snap1", items

    env = {"SPOTIFY_CLIENT_ID": "a", "SPOTIFY_CLIENT_SECRET": "b",
           "SPOTIFY_REFRESH_TOKEN": "c", "SPOTIFY_PLAYLIST_ID": "pl"}
    rc = rep.main(argv(tmp_path, "--offline"), env=env, client_factory=Client)
    assert rc == 0
    assert calls == ["refresh", ("fetch", "tok")]
    assert "With metadata: 9" in (tmp_path / "out" / "release_date_comparison.md").read_text()


def _production_ledger_entry():
    from datetime import datetime
    from kexp import ledger as ledger_mod
    c = {"id": "sp1", "display_artist": "Artist", "display_song": "Song",
         "first_aired_at": "2026-01-02T03:04:05Z",
         "kexp": {"recording_id": "rec-1", "release_group_id": "rg-1",
                  "artist_ids": ["art-1"]}}
    return ledger_mod.entry_from_candidate(c, datetime(2026, 1, 3))


def test_kexp_context_maps_production_ledger_prefixed_keys():
    kexp, aired = rep._kexp_context(_production_ledger_entry())
    assert kexp["recording_id"] == "rec-1"
    assert kexp["release_group_id"] == "rg-1"
    assert kexp["artist_ids"] == ["art-1"]
    assert kexp["song"] == "Song" and kexp["artist"] == "Artist"
    assert aired == "2026-01-02T03:04:05Z"


def test_kexp_context_prefers_prefixed_and_falls_back_to_unprefixed():
    kexp, _ = rep._kexp_context({"kexp_recording_id": "new", "recording_id": "old",
                                 "release_group_id": "rg-old"})
    assert kexp["recording_id"] == "new"
    assert kexp["release_group_id"] == "rg-old"


def test_analyze_passes_ledger_recording_id_to_resolver():
    seen = {}

    class FakeAfter:
        def resolve(self, item, kexp, aired):
            seen["kexp"] = kexp
            return {"date": "1999", "precision": "year", "source": "x"}

        def info_for(self, item):
            return {"date": "1999", "precision": "year", "source": "x"}

    class FakeBefore:
        def spotify_info(self, item):
            return {"date": "2020", "precision": "year", "source": "spotify_album"}

    item = {"id": "sp1", "uri": "u1", "name": "Song"}
    try:
        rep.analyze(["u1"], {"u1": item}, {"sp1": _production_ledger_entry()},
                    FakeBefore(), FakeAfter(), {"sp1"})
    except Exception:
        pass  # downstream report shaping is irrelevant; resolve() was reached
    assert seen["kexp"]["recording_id"] == "rec-1"
