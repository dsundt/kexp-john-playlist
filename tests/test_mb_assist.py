"""MusicBrainz match assist: offline, injected MB client."""
import json
import os
from datetime import datetime, timedelta, timezone

import requests

from kexp.mb_assist import MB_MATCH_CACHE_PATH, MatchAssist
from kexp.release_dates import MusicBrainz
from tests.conftest import FakeResponse, FakeSession


class FakeMB:
    def __init__(self, responses=None, errored_paths=(), raises=False):
        self.responses = responses or {}
        self.errored_paths = set(errored_paths)
        self.raises = raises
        self.errored = False
        self.calls = []

    def _get(self, path, params=None):
        self.calls.append((path, dict(params or {})))
        if self.raises:
            raise RuntimeError("boom")
        if path in self.errored_paths:
            self.errored = True
            return None
        return self.responses.get(path)


def _sakamoto_recording():
    return {
        "id": "rec-1", "title": "Merry Christmas Mr. Lawrence",
        "isrcs": ["JPABC8300001", "JPABC8300001", "JPABC8300002"],
        "artist-credit": [{
            "name": "坂本龍一",
            "artist": {"name": "坂本龍一", "sort-name": "Sakamoto, Ryuichi",
                       "aliases": [{"name": "Ryuichi Sakamoto"}, {"name": "坂本 龍一"},
                                   {"name": "Sakamoto Ryuichi"}, {"name": "R. Sakamoto"}]},
        }],
    }


EMPTY = {"isrcs": [], "aliases": [], "length_ms": None,
         "first_release_date": None, "recording_id": None}


def _assist(tmp_path, mb, **kw):
    return MatchAssist(mb, cache_path=str(tmp_path / "cache.json"), **kw)


def test_cache_path_constant():
    assert MB_MATCH_CACHE_PATH == "data/mb_match_cache.json"


def test_recording_id_path_returns_isrcs_and_aliases(tmp_path):
    mb = FakeMB({"/recording/rec-1": _sakamoto_recording()})
    out = _assist(tmp_path, mb).lookup("坂本龍一", "Merry Christmas Mr. Lawrence",
                                       recording_id="rec-1")
    assert mb.calls == [("/recording/rec-1", {"inc": "isrcs+artist-credits+aliases"})]
    assert out["isrcs"] == ["JPABC8300001", "JPABC8300002"]
    assert "Ryuichi Sakamoto" in out["aliases"]
    assert out["aliases"][0] == "Ryuichi Sakamoto" or out["aliases"][0].isascii()
    assert "坂本龍一" not in out["aliases"]  # the query's own spelling
    assert len(out["aliases"]) <= 3
    # Latin-script names come before non-Latin ones
    latin = [a.isascii() for a in out["aliases"]]
    assert latin == sorted(latin, reverse=True)


def test_sort_name_reversal_without_aliases(tmp_path):
    body = {"isrcs": [], "artist-credit": [
        {"name": "坂本龍一", "artist": {"name": "坂本龍一", "sort-name": "Sakamoto, Ryuichi"}}]}
    mb = FakeMB({"/recording/r": body})
    out = _assist(tmp_path, mb).lookup("坂本龍一", "x", recording_id="r")
    assert out["aliases"] == ["Ryuichi Sakamoto"]


def test_search_path_accepts_title_and_artist_match(tmp_path):
    search = {"recordings": [
        {"id": "other", "title": "Merry Christmas Mr. Lawrence",
         "artist-credit": [{"name": "Some Cover Band", "artist": {"name": "Some Cover Band"}}]},
        {"id": "rec-1", "title": "Merry Christmas Mr. Lawrence",
         "artist-credit": [{"name": "坂本龍一", "artist": {"name": "坂本龍一"}}]},
    ]}
    mb = FakeMB({"/recording": search, "/recording/rec-1": _sakamoto_recording()})
    out = _assist(tmp_path, mb).lookup("坂本龍一", "Merry Christmas Mr. Lawrence")
    assert [c[0] for c in mb.calls] == ["/recording", "/recording/rec-1"]
    q = mb.calls[0][1]
    assert q["limit"] == 5
    assert q["query"] == 'recording:"Merry Christmas Mr. Lawrence" AND artist:"坂本龍一"'
    assert "Ryuichi Sakamoto" in out["aliases"]
    assert out["isrcs"]


def test_search_path_rejects_same_title_different_artist(tmp_path):
    search = {"recordings": [
        {"id": "x", "title": "Heroes",
         "artist-credit": [{"name": "Wallflowers", "artist": {"name": "Wallflowers"}}]}]}
    mb = FakeMB({"/recording": search})
    out = _assist(tmp_path, mb).lookup("David Bowie", "Heroes")
    assert out == dict(EMPTY, requests=1)
    assert len(mb.calls) == 1  # no follow-up recording fetch


def test_search_path_rejects_same_artist_different_title(tmp_path):
    search = {"recordings": [
        {"id": "x", "title": "Low",
         "artist-credit": [{"name": "David Bowie", "artist": {"name": "David Bowie"}}]}]}
    mb = FakeMB({"/recording": search})
    assert _assist(tmp_path, mb).lookup("David Bowie", "Heroes") == dict(EMPTY, requests=1)


def test_search_matches_with_accents_and_curly_quotes(tmp_path):
    search = {"recordings": [
        {"id": "r", "title": "Don’t Look Back",
         "artist-credit": [{"name": "Sinéad O’Connor", "artist": {"name": "Sinéad O’Connor"}}]}]}
    rec = {"isrcs": ["IE1"], "artist-credit": [
        {"name": "Sinéad O’Connor", "artist": {"name": "Sinéad O’Connor"}}]}
    mb = FakeMB({"/recording": search, "/recording/r": rec})
    out = _assist(tmp_path, mb).lookup("Sinead O'Connor", "Don't Look Back")
    assert out["isrcs"] == ["IE1"]


def test_at_most_two_mb_calls_per_lookup(tmp_path):
    search = {"recordings": [
        {"id": "rec-1", "title": "T", "artist-credit": [{"name": "A", "artist": {"name": "A"}}]}]}
    mb = FakeMB({"/recording": search, "/recording/rec-1": {"isrcs": ["X"], "artist-credit": []}})
    _assist(tmp_path, mb).lookup("A", "T")
    assert len(mb.calls) <= 2


def test_cache_hit_makes_no_mb_calls(tmp_path):
    mb = FakeMB({"/recording/rec-1": _sakamoto_recording()})
    a = _assist(tmp_path, mb)
    first = a.lookup("坂本龍一", "S", recording_id="rec-1")
    n = len(mb.calls)
    # only "requests" differs (1 on the real call, 0 on the cache hit)
    assert a.lookup("坂本龍一", "S", recording_id="rec-1") == dict(first, requests=0)
    assert len(mb.calls) == n


def test_search_cache_hit_makes_no_mb_calls(tmp_path):
    mb = FakeMB({"/recording": {"recordings": []}})
    a = _assist(tmp_path, mb)
    a.lookup("Artist", "Song")
    a.lookup("ARTIST", "song")  # same folded key
    assert len(mb.calls) == 1


def test_definitive_empty_result_is_cached(tmp_path):
    mb = FakeMB({})  # 404 -> None, errored stays False
    a = _assist(tmp_path, mb)
    assert a.lookup("A", "S", recording_id="gone") == dict(EMPTY, requests=1)
    assert a.lookup("A", "S", recording_id="gone") == dict(EMPTY, requests=0)
    assert len(mb.calls) == 1
    data = json.load(open(tmp_path / "cache.json", encoding="utf-8"))
    entry = dict(data["rec:gone|a"])
    assert entry.pop("_at") and entry == EMPTY


def test_failure_is_not_cached(tmp_path):
    mb = FakeMB({"/recording/r": _sakamoto_recording()}, errored_paths={"/recording/r"})
    a = _assist(tmp_path, mb)
    assert a.lookup("A", "S", recording_id="r") is None
    assert not os.path.exists(tmp_path / "cache.json")
    mb.errored_paths.clear()
    assert a.lookup("A", "S", recording_id="r") is not None  # retried, then succeeds


def test_persist_false_never_writes(tmp_path):
    mb = FakeMB({"/recording/r": _sakamoto_recording()})
    a = _assist(tmp_path, mb, persist=False)
    assert a.lookup("A", "S", recording_id="r") is not None
    assert list(tmp_path.iterdir()) == []
    a.lookup("A", "S", recording_id="r")
    assert len(mb.calls) == 1  # still cached in memory


def test_exception_returns_none(tmp_path):
    a = _assist(tmp_path, FakeMB(raises=True))
    assert a.lookup("A", "S", recording_id="r") is None


def test_outage_disables_after_two_consecutive_failures(tmp_path):
    mb = FakeMB(errored_paths={"/recording/r1", "/recording/r2", "/recording/r3"})
    a = _assist(tmp_path, mb)
    assert a.lookup("A", "S", recording_id="r1") is None
    assert a.lookup("A", "S", recording_id="r2") is None
    n = len(mb.calls)
    assert a.lookup("A", "S", recording_id="r3") is None
    assert a.lookup("B", "T") is None
    assert len(mb.calls) == n  # no further MB calls this run


def test_exceptions_also_count_toward_disable(tmp_path):
    mb = FakeMB(raises=True)
    a = _assist(tmp_path, mb)
    a.lookup("A", "S", recording_id="r1")
    a.lookup("A", "S", recording_id="r2")
    n = len(mb.calls)
    a.lookup("A", "S", recording_id="r3")
    assert len(mb.calls) == n == 2


def test_success_resets_consecutive_failures(tmp_path):
    mb = FakeMB({"/recording/ok": _sakamoto_recording()}, errored_paths={"/recording/bad"})
    a = _assist(tmp_path, mb)
    assert a.lookup("A", "S", recording_id="bad") is None
    assert a.lookup("A", "S", recording_id="ok") is not None
    assert a.lookup("A", "S", recording_id="bad") is None
    out = a.lookup("A", "S", recording_id="ok2")  # 404 -> definitive empty, still called
    assert out is not None and out["isrcs"] == [] and out["aliases"] == []
    assert not a.disabled
    assert len(mb.calls) == 4


def test_cache_written_atomically_and_reloaded(tmp_path):
    path = tmp_path / "sub" / "cache.json"
    mb = FakeMB({"/recording/rec-1": _sakamoto_recording()})
    a = MatchAssist(mb, cache_path=str(path))
    first = a.lookup("坂本龍一", "S", recording_id="rec-1")
    assert path.exists() and not os.path.exists(str(path) + ".tmp")
    cached = {k: v for k, v in first.items() if k != "requests"}
    stored = dict(json.load(open(path, encoding="utf-8"))["rec:rec-1|坂本龍一"])
    assert stored.pop("_at") and stored == cached
    mb2 = FakeMB()
    b = MatchAssist(mb2, cache_path=str(path))
    assert b.lookup("坂本龍一", "S", recording_id="rec-1") == dict(cached, requests=0)
    assert mb2.calls == []


def test_corrupt_cache_self_heals(tmp_path):
    (tmp_path / "cache.json").write_text("{not json", encoding="utf-8")
    mb = FakeMB({"/recording/r": _sakamoto_recording()})
    assert _assist(tmp_path, mb).lookup("A", "S", recording_id="r") is not None


def _rec_body(**extra):
    body = {"id": "rec-1", "isrcs": ["I1"], "length": 245000, "first-release-date": "1983-05-01",
            "artist-credit": [{"name": "A", "artist": {"name": "A"}}]}
    body.update(extra)
    return body


def test_new_fields_from_recording(tmp_path):
    mb = FakeMB({"/recording/rec-1": _rec_body()})
    out = _assist(tmp_path, mb).lookup("A", "S", recording_id="rec-1")
    assert out["length_ms"] == 245000
    assert out["first_release_date"] == "1983-05-01"
    assert out["recording_id"] == "rec-1"
    assert out["requests"] == 1


def test_new_fields_default_to_none(tmp_path):
    mb = FakeMB({"/recording/r": {"isrcs": [], "artist-credit": []}})
    out = _assist(tmp_path, mb).lookup("A", "S", recording_id="r")
    assert out["length_ms"] is None and out["first_release_date"] is None


def test_requests_counter_search_id_and_cache(tmp_path):
    search = {"recordings": [
        {"id": "rec-1", "title": "S", "artist-credit": [{"name": "A", "artist": {"name": "A"}}]}]}
    mb = FakeMB({"/recording": search, "/recording/rec-1": _rec_body()})
    a = _assist(tmp_path, mb)
    assert a.lookup("A", "S")["requests"] == 2  # search + id
    assert a.lookup("A", "S")["requests"] == 0  # search-key cache hit
    assert a.lookup("A", "S", recording_id="rec-1")["requests"] == 0  # id cached by the search
    assert a.lookup("A", "S2", recording_id="rec-9")["requests"] == 1  # id only (404 -> empty)
    assert len(mb.calls) == 3


def test_requests_not_in_cache_and_results_are_copies(tmp_path):
    mb = FakeMB({"/recording/rec-1": _rec_body()})
    a = _assist(tmp_path, mb)
    out = a.lookup("A", "S", recording_id="rec-1")
    out["isrcs"].append("MUTATED")
    out["aliases"].append("MUTATED")
    out["length_ms"] = 1
    data = json.load(open(tmp_path / "cache.json", encoding="utf-8"))
    assert "requests" not in data["rec:rec-1|a"]
    again = a.lookup("A", "S", recording_id="rec-1")
    assert again["isrcs"] == ["I1"] and again["aliases"] == [] and again["length_ms"] == 245000


def test_old_format_cache_entry_loads_with_none_fill(tmp_path):
    now = datetime(2026, 12, 8, tzinfo=timezone.utc)
    (tmp_path / "cache.json").write_text(
        json.dumps({"rec:old|a": {"isrcs": ["X1"], "aliases": ["Al"], "_at": now.isoformat()},
                    "q:a|s": {"isrcs": [], "aliases": [], "_at": now.isoformat()}}),
        encoding="utf-8")
    mb = FakeMB()
    a = _assist(tmp_path, mb, now=lambda: now)
    assert a.lookup("A", "S", recording_id="old") == {
        "isrcs": ["X1"], "aliases": ["Al"], "length_ms": None,
        "first_release_date": None, "recording_id": None, "requests": 0}
    assert a.lookup("A", "S") == dict(EMPTY, requests=0)
    assert mb.calls == []


def test_entries_without_timestamp_or_old_rec_key_are_reasked(tmp_path):
    # Pre-TTL entries and artist-independent "rec:<id>" keys are never reused.
    (tmp_path / "cache.json").write_text(
        json.dumps({"rec:old": {"isrcs": ["X1"], "aliases": ["Al"]},
                    "rec:old|a": {"isrcs": ["X1"], "aliases": ["Al"]},
                    "q:a|s": {"isrcs": [], "aliases": []}}), encoding="utf-8")
    mb = FakeMB({"/recording/old": _rec_body(id="old")})
    a = _assist(tmp_path, mb)
    assert a.lookup("A", "S", recording_id="old")["isrcs"] == ["I1"]
    a.lookup("A", "S")
    assert [c[0] for c in mb.calls] == ["/recording/old", "/recording"]


def test_lazy_factory_not_resolved_on_cache_hit(tmp_path):
    (tmp_path / "cache.json").write_text(
        json.dumps({"rec:r|a": dict(EMPTY, isrcs=["X"],
                                    _at=datetime.now(timezone.utc).isoformat())}),
        encoding="utf-8")
    built = []

    def factory():
        built.append(1)
        return FakeMB({"/recording/new": _rec_body()})

    a = _assist(tmp_path, factory)
    assert built == []  # construction does not resolve
    assert a.lookup("A", "S", recording_id="r")["isrcs"] == ["X"]
    assert built == []  # cache hit does not resolve
    assert a.lookup("A", "S", recording_id="new")["isrcs"] == ["I1"]
    assert a.lookup("A", "S", recording_id="new2")["requests"] == 1
    assert built == [1]  # resolved exactly once


def test_factory_that_raises_is_a_failure(tmp_path):
    def factory():
        raise RuntimeError("no client")

    a = _assist(tmp_path, factory)
    assert a.lookup("A", "S", recording_id="r") is None
    assert not os.path.exists(tmp_path / "cache.json")


def test_object_with_get_is_not_treated_as_factory(tmp_path):
    class CallableMB(FakeMB):
        def __call__(self):  # would be wrong to call
            raise AssertionError("treated as factory")

    mb = CallableMB({"/recording/r": _rec_body()})
    assert _assist(tmp_path, mb).lookup("A", "S", recording_id="r")["isrcs"] == ["I1"]


def test_search_title_decorations_and_the_prefix(tmp_path):
    search = {"recordings": [
        {"id": "rec-1", "title": "Song (2012 Remaster)",
         "artist-credit": [{"name": "Beatles", "artist": {"name": "Beatles"}}]}]}
    mb = FakeMB({"/recording": search, "/recording/rec-1": _rec_body()})
    out = _assist(tmp_path, mb).lookup("The Beatles", "Song")
    assert out["isrcs"] == ["I1"]


class _Resp:
    def __init__(self, code=200, body=None):
        self.status_code = code
        self._body = body
        self.headers = {}

    def json(self):
        return self._body


class _Session:
    def __init__(self, clock):
        self.clock = clock
        self.times = []

    def get(self, url, **kw):
        self.times.append(self.clock.t)
        if url.endswith("/recording"):
            return _Resp(200, {"recordings": [
                {"id": "rec-1", "title": "S",
                 "artist-credit": [{"name": "A", "artist": {"name": "A"}}]}]})
        return _Resp(200, {"isrcs": ["I1"], "artist-credit": [
            {"name": "A", "artist": {"name": "A", "aliases": [{"name": "Alias A"}]}}]})


class _Clock:
    def __init__(self):
        self.t = 100.0

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.t += s


def test_real_musicbrainz_client_is_throttled_to_one_request_per_second(tmp_path):
    clock = _Clock()
    session = _Session(clock)
    mb = MusicBrainz(session, sleep=clock.sleep, clock=clock)
    a = _assist(tmp_path, mb)
    out = a.lookup("A", "S")
    assert out == {"isrcs": ["I1"], "aliases": ["Alias A"], "length_ms": None,
                   "first_release_date": None, "recording_id": "rec-1", "requests": 2}
    assert len(session.times) == 2
    assert session.times[1] - session.times[0] >= 1.0


# ------------------------------------------------- PR #9 review (CodeRabbit)

class _UtcClock:
    def __init__(self):
        self.t = datetime(2026, 12, 8, tzinfo=timezone.utc)

    def __call__(self):
        return self.t


def _real_mb(session):
    return MusicBrainz(session, sleep=lambda s: None, clock=lambda: 0.0, min_interval=0)


def test_malformed_200_is_a_failure_and_not_cached(tmp_path):
    """4850240793: a 200 with bad JSON / a non-object body is not "nothing found"."""
    s = FakeSession()
    s.queue("get", FakeResponse(200, None), FakeResponse(200, ["x"]),
            FakeResponse(200, _rec_body()))
    a = _assist(tmp_path, _real_mb(s), max_failures=5)
    assert a.lookup("A", "S", recording_id="rec-1") is None      # bad JSON
    assert a.lookup("A", "S", recording_id="rec-1") is None      # JSON list
    assert not os.path.exists(tmp_path / "cache.json")           # nothing cached
    assert a.lookup("A", "S", recording_id="rec-1")["isrcs"] == ["I1"]
    assert len(s.calls) == 3


def test_404_stays_a_cacheable_definitive_absence(tmp_path):
    s = FakeSession()
    s.queue("get", FakeResponse(404))
    a = _assist(tmp_path, _real_mb(s))
    assert a.lookup("A", "S", recording_id="gone") == dict(EMPTY, requests=1)
    assert a.lookup("A", "S", recording_id="gone") == dict(EMPTY, requests=0)
    assert len(s.calls) == 1


def test_cached_answers_expire_so_long_lived_retries_can_recover(tmp_path):
    """4850240801: "nothing found" and recording answers are refreshed after their TTL."""
    import kexp.mb_assist as mba
    clock = _UtcClock()
    search_hit = {"recordings": [
        {"id": "rec-1", "title": "S", "artist-credit": [{"name": "A", "artist": {"name": "A"}}]}]}
    mb = FakeMB({"/recording": {"recordings": []}})
    a = _assist(tmp_path, mb, now=clock)
    assert a.lookup("A", "S")["isrcs"] == []
    clock.t += timedelta(days=mba.NEGATIVE_TTL_DAYS - 1)
    assert a.lookup("A", "S")["requests"] == 0                   # fresh: no request
    clock.t += timedelta(days=2)                                 # past the negative TTL
    mb.responses.update({"/recording": search_hit, "/recording/rec-1": _rec_body()})
    assert a.lookup("A", "S")["isrcs"] == ["I1"]                 # MB now knows it
    n = len(mb.calls)
    clock.t += timedelta(days=mba.POSITIVE_TTL_DAYS - 1)
    assert a.lookup("A", "S")["requests"] == 0
    assert a.lookup("A", "S", recording_id="rec-1")["requests"] == 0
    clock.t += timedelta(days=2)                                 # past the positive TTL
    mb.responses["/recording/rec-1"] = _rec_body(isrcs=["I1", "I2"])
    assert a.lookup("A", "S", recording_id="rec-1")["isrcs"] == ["I1", "I2"]
    assert len(mb.calls) == n + 1


def test_title_search_requires_every_co_artist(tmp_path):
    """4850240811: a solo-A recording is not the identity of "A with B"."""
    search = {"recordings": [
        {"id": "solo", "title": "Song", "artist-credit": [{"name": "A", "artist": {"name": "A"}}]},
        {"id": "duet", "title": "Song", "artist-credit": [
            {"name": "A", "artist": {"name": "A"}, "joinphrase": " & "},
            {"name": "B", "artist": {"name": "B"}}]}]}
    mb = FakeMB({"/recording": search,
                 "/recording/solo": _rec_body(id="solo", isrcs=["SOLO1"]),
                 "/recording/duet": _rec_body(id="duet", isrcs=["DUET1"])})
    out = _assist(tmp_path, mb).lookup("A with B", "Song")
    assert out["recording_id"] == "duet" and out["isrcs"] == ["DUET1"]

    mb2 = FakeMB({"/recording": {"recordings": search["recordings"][:1]},
                  "/recording/solo": _rec_body(id="solo", isrcs=["SOLO1"])})
    out2 = _assist(tmp_path / "x", mb2).lookup("A with B", "Song")
    assert out2["isrcs"] == [] and out2["recording_id"] is None
    assert [c[0] for c in mb2.calls] == ["/recording"]           # solo never fetched


def test_title_search_without_co_artists_still_accepts_the_primary(tmp_path):
    search = {"recordings": [
        {"id": "rec-1", "title": "Song", "artist-credit": [{"name": "The A", "artist": {"name": "The A"}}]}]}
    mb = FakeMB({"/recording": search, "/recording/rec-1": _rec_body()})
    assert _assist(tmp_path, mb).lookup("A", "Song")["recording_id"] == "rec-1"


def test_supplied_recording_id_is_still_trusted_for_collaborations(tmp_path):
    mb = FakeMB({"/recording/solo": _rec_body(id="solo", isrcs=["SOLO1"])})
    out = _assist(tmp_path, mb).lookup("A with B", "Song", recording_id="solo")
    assert out["isrcs"] == ["SOLO1"] and out["recording_id"] == "solo"


def test_recording_cache_is_per_primary_artist(tmp_path):
    """4850240817: B must not inherit the aliases extracted for A."""
    body = {"id": "r", "isrcs": [], "artist-credit": [
        {"name": "A", "artist": {"name": "A", "aliases": [{"name": "A Official"}]},
         "joinphrase": " & "},
        {"name": "B", "artist": {"name": "B", "aliases": [{"name": "B Alias"}]}}]}
    mb = FakeMB({"/recording/r": body})
    a = _assist(tmp_path, mb)
    assert a.lookup("A", "S", recording_id="r")["aliases"] == ["A Official"]
    assert a.lookup("B", "S", recording_id="r")["aliases"] == ["B Alias"]
    assert len(mb.calls) == 2
    # and a fresh process reading the persisted cache keeps them apart
    b = _assist(tmp_path, FakeMB())
    assert b.lookup("B", "S", recording_id="r")["aliases"] == ["B Alias"]
    assert b.lookup("A", "S", recording_id="r")["aliases"] == ["A Official"]
