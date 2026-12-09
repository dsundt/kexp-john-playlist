import json

import pytest
import requests

from tests.conftest import FakeResponse, FakeSession
from kexp import ordering, release_dates as rd


class Clock:
    def __init__(self):
        self.t = 100.0
        self.sleeps = []

    def now(self):
        return self.t

    def sleep(self, s):
        self.sleeps.append(s)
        self.t += s


def make_mb(session, clock=None, **kw):
    clock = clock or Clock()
    return rd.MusicBrainz(session, sleep=clock.sleep, clock=clock.now, **kw), clock


class RaisingSession(FakeSession):
    def _next(self, method, url, **kw):
        self.calls.append({"method": method, "url": url, **kw})
        item = self.queues[method].pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def ok(body):
    return FakeResponse(200, body)


# ------------------------------------------------------------ MusicBrainz client

def test_every_request_sends_user_agent_and_fmt():
    s = FakeSession()
    s.queue("get", ok({"first-release-date": "1999-01-02"}))
    mb, _ = make_mb(s)
    assert mb.recording_date("rec") == "1999-01-02"
    call = s.calls[0]
    assert call["url"] == rd.MB_BASE + "/recording/rec"
    assert call["headers"]["User-Agent"] == rd.MB_USER_AGENT
    assert "kexp-john-playlist" in call["headers"]["User-Agent"]
    assert call["params"]["fmt"] == "json"
    assert call["timeout"] == 20


def test_empty_ids_make_no_request():
    s = FakeSession()
    mb, _ = make_mb(s)
    assert mb.recording_date("") is None
    assert mb.release_group_date(None) is None
    assert mb.isrc_date("") is None
    assert mb.artist_earliest("") is None
    assert s.calls == []


def test_throttle_sleeps_remaining_interval():
    s = FakeSession()
    s.queue("get", ok({}), ok({}))
    clock = Clock()
    mb, _ = make_mb(s, clock)
    mb.recording_date("a")
    clock.t += 0.2
    mb.recording_date("b")
    assert clock.sleeps == [pytest.approx(0.8)]


def test_throttle_no_sleep_when_far_apart():
    s = FakeSession()
    s.queue("get", ok({}), ok({}))
    clock = Clock()
    mb, _ = make_mb(s, clock)
    mb.recording_date("a")
    clock.t += 5
    mb.recording_date("b")
    assert clock.sleeps == []


def test_503_with_retry_after_then_success():
    s = FakeSession()
    s.queue("get", FakeResponse(503, headers={"Retry-After": "7"}),
            ok({"first-release-date": "2001"}))
    mb, clock = make_mb(s)
    assert mb.recording_date("r") == "2001"
    assert 7 in clock.sleeps
    assert len(s.calls) == 2
    assert not mb.errored
    assert all(c["headers"]["User-Agent"] == rd.MB_USER_AGENT for c in s.calls)


def test_retry_after_is_clamped_and_fallback_backoff():
    s = FakeSession()
    s.queue("get", FakeResponse(429, headers={"Retry-After": "999"}),
            FakeResponse(503), ok({"first-release-date": "2001"}))
    mb, clock = make_mb(s, min_interval=0)
    assert mb.recording_date("r") == "2001"
    assert clock.sleeps == [30.0, 4]  # clamp; then 2*attempt(2)


def test_503_exhausted_sets_errored():
    s = FakeSession()
    s.queue("get", *[FakeResponse(503) for _ in range(3)])
    mb, _ = make_mb(s)
    assert mb.recording_date("r") is None
    assert mb.errored
    assert len(s.calls) == 3


def test_404_is_none_and_not_errored():
    s = FakeSession()
    s.queue("get", FakeResponse(404))
    mb, _ = make_mb(s)
    assert mb.recording_date("r") is None
    assert not mb.errored


def test_other_status_none():
    s = FakeSession()
    s.queue("get", FakeResponse(400))
    mb, _ = make_mb(s)
    assert mb.release_group_date("r") is None
    assert not mb.errored


def test_network_exception_never_raises():
    s = RaisingSession()
    s.queue("get", *[requests.ConnectionError("x") for _ in range(3)])
    mb, _ = make_mb(s)
    assert mb.recording_date("r") is None
    assert mb.errored


def test_bad_json_is_none_and_errored():
    # A malformed 200 is a failure (not cacheable), unlike a definitive 404.
    s = FakeSession()
    s.queue("get", FakeResponse(200, None))
    mb, _ = make_mb(s)
    assert mb.recording_date("r") is None
    assert mb.errored


def test_non_object_json_is_errored():
    s = FakeSession()
    s.queue("get", FakeResponse(200, ["not", "an", "object"]))
    mb, _ = make_mb(s)
    assert mb.recording_date("r") is None
    assert mb.errored


def test_recording_requests_work_rels():
    s = FakeSession()
    s.queue("get", ok({"title": "x"}))
    mb, _ = make_mb(s)
    assert mb.recording("r") == {"title": "x"}
    assert s.calls[0]["params"]["inc"] == "work-rels"


def test_isrc_date_picks_earliest():
    s = FakeSession()
    s.queue("get", ok({"recordings": [
        {"first-release-date": "2005-06-01",
         "releases": [{"date": "2003-02"}, {"date": ""}, {"date": "bad"}]},
        {"first-release-date": "", "releases": [{"date": "2004"}]},
    ]}))
    mb, _ = make_mb(s)
    assert mb.isrc_date("USX") == "2003-02"
    assert s.calls[0]["url"] == rd.MB_BASE + "/isrc/USX"
    assert s.calls[0]["params"]["inc"] == "releases"


def test_isrc_date_prefers_precise_when_same_year():
    s = FakeSession()
    s.queue("get", ok({"recordings": [
        {"first-release-date": "2003", "releases": [{"date": "2003-09-09"}, {"date": "2003-04"}]},
    ]}))
    mb, _ = make_mb(s)
    assert mb.isrc_date("USX") == "2003-04"


def test_isrc_date_none_when_nothing_valid():
    s = FakeSession()
    s.queue("get", ok({"recordings": [{"first-release-date": ""}]}))
    mb, _ = make_mb(s)
    assert mb.isrc_date("USX") is None


def test_artist_earliest():
    s = FakeSession()
    s.queue("get", ok({"release-groups": [{"first-release-date": "1990"},
                                          {"first-release-date": "1985-02"}, {}, "junk"]}))
    mb, _ = make_mb(s)
    assert mb.artist_earliest("art") == "1985-02"
    assert s.calls[0]["url"] == rd.MB_BASE + "/release-group"
    assert s.calls[0]["params"]["artist"] == "art" and s.calls[0]["params"]["limit"] == 100


# ----------------------------------------------------------- classification

def KIND(**kw):
    return rd.classify_version(**kw)[0]


@pytest.mark.parametrize("song", [
    "Heart Of Glass (Live)", "Song [Acoustic]", "Song (Demo)", "Song (KEXP Session)",
    "Song (Remix)", "Song (Joe Remixed)", "Song (Rmx)", "Song (Reworked)",
    "Song (Cover)", "Song (Unplugged)", "Song (Re-recorded)", "Song (Taylor's Version)",
    "Song - Live at the Roxy", "Song - Acoustic", "Song (Live on KEXP)",
])
def test_distinct_titles(song):
    kind, reason = rd.classify_version(kexp={"song": song})
    assert kind == "distinct_version" and reason.startswith("title:")


@pytest.mark.parametrize("song", [
    "Live Forever", "Cover Me", "Demons", "Live and Let Die", "Song (2011 Remaster)",
    "Song - Remastered 2009", "Song (Deluxe)", "Song (Radio Edit)", "Song (Mono)",
    "Song (feat. Someone)", "Alive", "",
])
def test_original_titles_are_not_false_positives(song):
    assert rd.classify_version(kexp={"song": song}) == ("original", "")
    assert KIND(spotify_name=song) == "original"


def test_reason_strings():
    assert rd.classify_version(kexp={"song": "A (Live)"}) == ("distinct_version", "title:live")
    assert rd.classify_version(kexp={"album": "Live on KEXP"}) == \
        ("distinct_version", "album:live on kexp")
    assert rd.classify_version(kexp={"is_live": True}) == ("distinct_version", "kexp:is_live")
    assert rd.classify_version(mb_recording={"disambiguation": "acoustic version"}) == \
        ("distinct_version", "mb:disambiguation:acoustic")
    rec = {"relations": [{"type": "performance", "attributes": ["Cover"]}]}
    assert rd.classify_version(mb_recording=rec) == ("distinct_version", "mb:rel:cover")


@pytest.mark.parametrize("album", [
    "Live at Leeds", "Live on KEXP", "Live", "Live from Austin", "MTV Unplugged",
    "The Peel Sessions", "Tiny Desk Session", "Demos", "Acoustic Nights",
    "Greatest Remixes", "Album (Live)", "Album - Live in Paris", "KEXP Presents",
])
def test_distinct_albums(album):
    assert KIND(kexp={"album": album}) == "distinct_version"
    assert KIND(spotify_album=album) == "distinct_version"


@pytest.mark.parametrize("album", ["Live Through This", "Alive", "Demon Days",
                                   "Abbey Road (Remastered)", "Nevermind (Deluxe Edition)"])
def test_original_albums(album):
    assert KIND(kexp={"album": album}) == "original"
    assert KIND(spotify_album=album) == "original"


def test_is_live_falsy_values_and_missing():
    for v in (None, False, 0, "", "false", "0"):
        assert KIND(kexp={"is_live": v, "song": "x"}) == "original"
    assert KIND() == "original"


def test_mb_recording_signals():
    assert KIND(mb_recording={"disambiguation": "live, 1999"}) == "distinct_version"
    assert KIND(mb_recording={"title": "Song (Live)"}) == "distinct_version"
    rel = {"type": "performance", "attributes": ["live"]}
    assert KIND(mb_recording={"relations": [rel]}) == "distinct_version"
    plain = {"type": "performance", "attributes": ["instrumental"]}
    other = {"type": "producer", "attributes": ["live"]}
    assert KIND(mb_recording={"disambiguation": "", "relations": [plain, other, "x"]}) == "original"
    assert KIND(mb_recording="junk") == "original"


def test_reason_order_prefers_kexp_then_mb_then_spotify():
    both = dict(kexp={"song": "A (Live)", "album": "Live on KEXP"},
                mb_recording={"disambiguation": "demo"}, spotify_name="A (Acoustic)")
    assert rd.classify_version(**both)[1] == "title:live"
    assert rd.classify_version(kexp={"album": "Live on KEXP"},
                               mb_recording={"disambiguation": "demo"})[1] == "album:live on kexp"
    assert rd.classify_version(mb_recording={"disambiguation": "demo"},
                               spotify_name="A (Acoustic)")[1] == "mb:disambiguation:demo"
    assert rd.classify_version(spotify_name="A (Acoustic)")[0] == "distinct_version"


# ---------------------------------------------------------------- resolver

class Routed:
    """Fake session routing MusicBrainz GETs by path; unrouted paths are 404."""

    def __init__(self, routes=None):
        self.routes = {k: list(v) if isinstance(v, list) else [v]
                       for k, v in (routes or {}).items()}
        self.calls = []

    def get(self, url, **kw):
        path = url[len(rd.MB_BASE):]
        self.calls.append({"path": path, "url": url, **kw})
        q = self.routes.get(path)
        if q is None:
            return FakeResponse(404)
        r = q.pop(0) if len(q) > 1 else q[0]
        if isinstance(r, Exception):
            raise r
        return r if isinstance(r, FakeResponse) else ok(r)

    def paths(self):
        return [c["path"] for c in self.calls]


def rec_body(date, **kw):
    return dict({"title": "Song", "disambiguation": "", "first-release-date": date,
                 "relations": []}, **kw)


ITEM = {"id": "sp1", "isrc": "ISRC1", "name": "Song", "artist": "Band",
        "album_name": "Album", "album_type": "album",
        "album_release_date": "2010-05-05", "album_release_date_precision": "day"}
KEXP = {"recording_id": "rec", "release_group_id": "rg", "release_date": "2008-01-01",
        "song": "Song", "album": "Album", "artist_ids": ["art1"]}
AIRED = "2026-12-01T08:15:00-08:00"


def resolver(tmp_path, routes=None, mode="original", **kw):
    s = Routed(routes)
    mb, _clock = make_mb(s, min_interval=0)
    r = rd.ReleaseDateResolver(mode=mode, mb=mb, cache_path=str(tmp_path / "rd.json"),
                               overrides_path=str(tmp_path / "ov.json"), **kw)
    return r, s


def test_modes_and_env():
    assert rd.DEFAULT_MODE == "original"
    assert rd.mode_from_env({}) == "original"
    assert rd.mode_from_env({"RELEASE_DATE_SOURCE": "best"}) == "original"
    assert rd.mode_from_env({"RELEASE_DATE_SOURCE": " Spotify_Album "}) == "spotify_album"
    with pytest.raises(ValueError):
        rd.mode_from_env({"RELEASE_DATE_SOURCE": "nope"})
    with pytest.raises(ValueError):
        rd.ReleaseDateResolver(mode="nope", cache_path="x", overrides_path="y")
    r = rd.ReleaseDateResolver(mode="best", cache_path="/nonexistent/c",
                               overrides_path="/nonexistent/o")
    assert r.mode == "original"


def test_spotify_mode_zero_requests_and_no_cache(tmp_path):
    r, s = resolver(tmp_path, mode="spotify_album")
    info = r.resolve(ITEM, KEXP, AIRED)
    assert (info["date"], info["precision"], info["source"]) == ("2010-05-05", "day", "spotify_album")
    r.save()
    assert s.calls == [] and not (tmp_path / "rd.json").exists()
    assert r.info_for(ITEM) == {"date": "2010-05-05", "precision": "day", "source": "spotify_album"}


def test_earliest_wins_over_remaster_with_reissue_reason(tmp_path):
    item = dict(ITEM, album_release_date="2011-03-01", album_name="Album (2011 Remaster)")
    r, s = resolver(tmp_path, {
        "/recording/rec": rec_body("1971-11-08"),
        "/release-group/rg": {"first-release-date": "1971", "title": "Album",
                              "primary-type": "Album", "secondary-types": []},
        "/isrc/ISRC1": {"recordings": [{"id": "r2", "title": "Song", "first-release-date": "",
                                        "releases": [{"date": "2011-03-01"}]}]},
    })
    kexp = dict(KEXP, release_date="1971-11-08")
    info = r.resolve(item, kexp, "2026-12-01T08:00:00-08:00")
    assert (info["date"], info["precision"], info["source"]) == ("1971-11-08", "day", "mb_recording")
    assert info["reason"] == "reissue" and info["version"] == "original"
    assert info["agreement"] == "disagree"  # 1971 vs the 2011 reissue candidates
    rec = r.cache["tracks"]["sp1"]
    assert {c["source"] for c in rec["candidates"]} == {
        "mb_recording", "mb_release_group", "mb_isrc", "kexp", "spotify_album"}


def test_precision_breaks_ties_within_a_year_but_year_wins_first(tmp_path):
    r, _ = resolver(tmp_path, {
        "/recording/rec": rec_body("1999"),
        "/release-group/rg": {"first-release-date": "1999-04-02", "title": "A"},
    })
    info = r.resolve(ITEM, KEXP, AIRED)
    assert info["date"] == "1999-04-02" and info["source"] == "mb_release_group"
    r2, _ = resolver(tmp_path / "x", {"/recording/rec": rec_body("2000-06-06"),
                                      "/release-group/rg": {"first-release-date": "1999", "title": "A"}})
    assert r2.resolve(ITEM, KEXP, AIRED)["date"] == "1999"


def test_tie_goes_to_earlier_source(tmp_path):
    r, _ = resolver(tmp_path, {"/recording/rec": rec_body("2008-01-01"),
                               "/release-group/rg": {"first-release-date": "2008-01-01", "title": "A"}})
    assert r.resolve(ITEM, KEXP, AIRED)["source"] == "mb_recording"


def test_compilation_reason_from_album_type_and_mb_secondary(tmp_path):
    item = dict(ITEM, album_type="compilation", album_release_date="2005")
    r, _ = resolver(tmp_path, {"/recording/rec": rec_body("1985-01-01")})
    assert r.resolve(item, KEXP, AIRED)["reason"] == "compilation"
    r2, _ = resolver(tmp_path / "b", {
        "/recording/rec": rec_body("1985-01-01"),
        "/release-group/rg": {"first-release-date": "2005", "title": "Hits",
                              "secondary-types": ["Compilation"]}})
    assert r2.resolve(dict(ITEM, album_release_date="2005"), KEXP, AIRED)["reason"] == "compilation"


def test_spotify_earlier_reason(tmp_path):
    # chosen (credible minimum) can only be later than Spotify when Spotify is not credible
    item = dict(ITEM, name="Song (Live)", album_release_date="1990")
    r, _ = resolver(tmp_path, {"/recording/rec": rec_body("2010")})
    info = r.resolve(item, KEXP, AIRED)
    assert info["date"] == "2008-01-01" and info["reason"] == "spotify_earlier"


def test_no_reason_when_within_one_year_or_spotify_wins(tmp_path):
    item = dict(ITEM, album_release_date="2001")
    r, _ = resolver(tmp_path, {"/recording/rec": rec_body("2009")})
    info = r.resolve(item, dict(KEXP, release_date=""), AIRED)
    assert info["source"] == "spotify_album" and info["reason"] is None


def test_release_group_live_type_not_credible_for_original(tmp_path):
    r, _ = resolver(tmp_path, {"/release-group/rg": {"first-release-date": "1990", "title": "Fine",
                                                     "secondary-types": ["Live"]}})
    info = r.resolve(ITEM, KEXP, AIRED)
    c = [c for c in r.cache["tracks"]["sp1"]["candidates"] if c["source"] == "mb_release_group"][0]
    assert c["credible"] is False and c["why"] == "distinct_version"
    assert c["secondary_types"] == ["Live"]
    assert info["date"] == "2008-01-01"  # kexp, not the live release group


def test_distinct_version_not_collapsed_to_original(tmp_path):
    kexp = dict(KEXP, song="Song (Live on KEXP)", album="Live on KEXP", release_date="2015-03-03")
    r, s = resolver(tmp_path, {
        "/recording/rec": rec_body("2015-03-04", title="Song (Live on KEXP)"),
        "/release-group/rg": {"first-release-date": "2015-03-03", "title": "Live on KEXP"},
        "/isrc/ISRC1": {"recordings": [rec_body("1975-01-01", id="studio")]},
    })
    info = r.resolve(ITEM, kexp, "2015-03-03T09:00:00-08:00")  # Spotify matched studio 2010
    assert info["version"] == "distinct_version"
    assert info["date"] == "2015-03-03" and info["source"] == "mb_release_group"
    rec = r.cache["tracks"]["sp1"]
    by = {}
    for c in rec["candidates"]:
        by.setdefault(c["source"], c)
    assert by["spotify_album"]["credible"] is False
    assert by["mb_isrc"]["credible"] is False  # studio recording sharing the ISRC
    assert "version_mismatch" in info["anomalies"]
    assert rec["version_reason"] == "title:live"
    assert not any(p.startswith("/recording/") and p != "/recording/rec" for p in s.paths())


def test_unreleased_kexp_session_falls_back_to_first_air(tmp_path):
    kexp = {"song": "Song (Session)", "album": "KEXP Sessions"}
    item = dict(ITEM, name="Song (Session)", album_release_date="")
    r, _ = resolver(tmp_path)
    info = r.resolve(item, kexp, "2026-11-20T09:00:00-08:00")
    assert info["date"] == "2026-11-20" and info["source"] == "kexp_first_air"
    assert info["version"] == "distinct_version"
    assert "date_missing" in info["anomalies"]
    assert "after_first_air" not in info["anomalies"]


def test_no_credible_original_falls_back_to_noncredible_then_unknown(tmp_path):
    item = dict(ITEM, name="Song (Live)", album_release_date="1999")
    r, _ = resolver(tmp_path)
    info = r.resolve(item, {"song": "Song"}, AIRED)
    assert info["date"] == "1999" and "date_missing" in info["anomalies"]
    assert "version_mismatch" in info["anomalies"]
    r2, _ = resolver(tmp_path / "u")
    info = r2.resolve({"id": "z", "name": "x"}, {}, None)
    assert info["date"] is None and info["source"] == "unknown"
    assert info["anomalies"] == ["date_missing"]
    assert ordering.sort_key({"artist": "a", "name": "b"}, info)[0] == 9999


def test_artist_debut_makes_early_candidate_non_credible(tmp_path):
    routes = {
        "/recording/rec": rec_body("1950"),
        "/isrc/ISRC1": {"recordings": [rec_body("1990", id="i1")]},
        "/release-group": {"release-groups": [{"first-release-date": "1990"},
                                              {"first-release-date": "1985-02"}, {}]},
    }
    kexp = dict(KEXP, release_date="1995")
    item = dict(ITEM, album_release_date="1996")
    r, s = resolver(tmp_path, routes)
    info = r.resolve(item, kexp, AIRED)
    assert info["date"] == "1990"  # 1950 is before the artist's 1985 debut
    assert "before_artist_debut" in info["anomalies"]
    c = r.cache["tracks"]["sp1"]["candidates"][0]
    assert c["credible"] is False and c["why"] == "before_artist_debut"
    assert r.cache["artists"] == {"art1": "1985-02"}


def test_sources_disagree_without_debut_data(tmp_path):
    r, _ = resolver(tmp_path, {"/recording/rec": rec_body("1950"),
                               "/isrc/ISRC1": {"recordings": [rec_body("1990", id="i1")]}})
    info = r.resolve(dict(ITEM, album_release_date="1996"), dict(KEXP, release_date="1995"), AIRED)
    assert info["date"] == "1950" and "sources_disagree" in info["anomalies"]
    assert info["agreement"] == "disagree"


def test_artist_lookup_only_on_disagreement_and_cached(tmp_path):
    r, s = resolver(tmp_path, {"/recording/rec": rec_body("2000-01-01"),
                               "/isrc/ISRC1": {"recordings": [rec_body("2004", id="i1")]}})
    r.resolve(ITEM, KEXP, AIRED)  # song-level 2000 vs 2004 -> debut lookup
    assert s.paths().count("/release-group") == 1
    r.resolve(dict(ITEM, id="sp2"), KEXP, AIRED)
    assert s.paths().count("/release-group") == 1  # cached, even as null
    assert r.cache["artists"] == {"art1": None}
    r2, s2 = resolver(tmp_path / "c", {"/recording/rec": rec_body("2009-01-01")})
    r2.resolve(ITEM, dict(KEXP, release_date="2009"), AIRED)  # all within 1 year
    assert "/release-group" not in s2.paths()


def test_artist_lookup_outage_is_not_cached(tmp_path):
    r, s = resolver(tmp_path, {"/recording/rec": rec_body("1950"),
                               "/isrc/ISRC1": {"recordings": [rec_body("2004", id="i1")]},
                               "/release-group": [FakeResponse(503)]})
    info = r.resolve(ITEM, KEXP, AIRED)
    assert "/release-group" in s.paths()  # the artist lookup really ran and failed
    assert r.cache["artists"] == {}
    assert info["date"] == "1950"
    assert r.cache["tracks"]["sp1"]["retry"] is True  # an MB lookup failed: re-check later


def test_agreement_values(tmp_path):
    r, _ = resolver(tmp_path, {"/recording/rec": rec_body("2009-05-05")})
    assert r.resolve(ITEM, dict(KEXP, release_date="2009"), AIRED)["agreement"] == "agree"
    r2, _ = resolver(tmp_path / "s")
    one = r2.resolve({"id": "o", "album_release_date": "2000"}, {}, AIRED)
    assert one["agreement"] == "single_source"


def test_after_first_air_and_mb_kexp_conflict(tmp_path):
    r, _ = resolver(tmp_path, {"/recording/rec": rec_body("2020-05-05")})
    kexp = dict(KEXP, release_date="2020-05-05")
    info = r.resolve(dict(ITEM, album_release_date="2020-05-05"), kexp, "2019-01-01T08:00:00-08:00")
    assert "after_first_air" in info["anomalies"]
    # precision-aware: a year-only date is not after a later air date in that year
    r2, _ = resolver(tmp_path / "p", {"/recording/rec": rec_body("2019")})
    info = r2.resolve(dict(ITEM, album_release_date="2019"), dict(KEXP, release_date="2019"),
                      "2019-12-30T08:00:00-08:00")
    assert "after_first_air" not in info["anomalies"]
    # KEXP earlier than the song-level MB date by > 1 year
    r3, _ = resolver(tmp_path / "k", {"/recording/rec": rec_body("2005")})
    info = r3.resolve(dict(ITEM, album_release_date="2005"), dict(KEXP, release_date="2001"), AIRED)
    assert "mb_kexp_conflict" in info["anomalies"]


def test_mb_kexp_conflict_kexp_vs_release_group(tmp_path):
    r, _ = resolver(tmp_path, {"/release-group/rg": {"first-release-date": "2012", "title": "A"}})
    info = r.resolve(dict(ITEM, album_release_date="2012"), dict(KEXP, release_date="2008"), AIRED)
    assert "mb_kexp_conflict" in info["anomalies"]
    r2, _ = resolver(tmp_path / "ok", {"/release-group/rg": {"first-release-date": "2009", "title": "A"}})
    info = r2.resolve(dict(ITEM, album_release_date="2009"), dict(KEXP, release_date="2008"), AIRED)
    assert "mb_kexp_conflict" not in info["anomalies"]


def test_remaster_and_compilation_raise_no_disagreement_or_artist_request(tmp_path):
    kexp = dict(KEXP, release_date="1999-05-05")  # KEXP's edition is a 1999 reissue
    routes = {"/recording/rec": rec_body("1971-11-08"),
              "/isrc/ISRC1": {"recordings": [rec_body("1971-11-08", id="i1")]},
              "/release-group/rg": {"first-release-date": "1999", "title": "Album (Remastered)",
                                    "secondary-types": ["Compilation"]}}
    item = dict(ITEM, album_type="compilation", album_release_date="2011-03-01")
    r, s = resolver(tmp_path, routes)
    info = r.resolve(item, kexp, AIRED)
    assert info["date"] == "1971-11-08" and info["reason"] == "compilation"
    assert "sources_disagree" not in info["anomalies"]
    assert "mb_kexp_conflict" not in info["anomalies"]
    assert "/release-group" not in s.paths()
    assert r.cache["artists"] == {}
    assert info["agreement"] == "disagree"  # agreement keeps its literal meaning


def test_edition_earlier_than_song_level_date_flags_sources_disagree(tmp_path):
    r, s = resolver(tmp_path, {"/recording/rec": rec_body("2000"),
                               "/release-group/rg": {"first-release-date": "1990", "title": "A"}})
    info = r.resolve(dict(ITEM, album_release_date="2000"), dict(KEXP, release_date="1990"), AIRED)
    assert "sources_disagree" in info["anomalies"]
    assert "/release-group" in s.paths()  # debut lookup is gated on the same condition
    assert info["date"] == "1990"
    # an edition only 2 years earlier is tolerated
    r2, _ = resolver(tmp_path / "t", {"/recording/rec": rec_body("2000")})
    info = r2.resolve(dict(ITEM, album_release_date="1998"), dict(KEXP, release_date="1998"), AIRED)
    assert "sources_disagree" not in info["anomalies"]


def test_no_song_level_candidates_never_flags_sources_disagree(tmp_path):
    r, s = resolver(tmp_path)
    info = r.resolve(dict(ITEM, album_release_date="2020"), dict(KEXP, release_date="1980"), AIRED)
    assert "sources_disagree" not in info["anomalies"]
    assert "/release-group" not in s.paths()


HEROES = dict(KEXP, song="Heroes (Live on KEXP)", album="Heroes", release_date="1977-10-14")
HEROES_RG = {"first-release-date": "1977-10-14", "title": "Heroes", "secondary-types": []}


def test_heroes_live_with_mb_live_recording(tmp_path):
    r, _ = resolver(tmp_path, {
        "/recording/rec": rec_body("2016-05-05", title="Heroes (Live on KEXP)"),
        "/release-group/rg": HEROES_RG})
    info = r.resolve(dict(ITEM, name="Heroes", album_release_date="1977-10-14"), HEROES,
                     "2016-05-05T09:00:00-07:00")
    assert info["version"] == "distinct_version"
    assert info["date"] == "2016-05-05" and info["source"] == "mb_recording"
    by = {c["source"]: c for c in r.cache["tracks"]["sp1"]["candidates"]}
    for src in ("mb_release_group", "kexp"):
        assert by[src]["credible"] is False and by[src]["why"] == "original_edition"


def test_heroes_live_without_mb_recording_falls_back_to_first_air(tmp_path):
    r, _ = resolver(tmp_path, {"/release-group/rg": HEROES_RG})
    info = r.resolve(dict(ITEM, name="Heroes", album_release_date="1977-10-14"), HEROES,
                     "2016-05-05T09:00:00-07:00")
    assert info["date"] == "2016-05-05" and info["source"] == "kexp_first_air"
    assert "date_missing" in info["anomalies"]


def test_distinct_edition_credible_when_it_is_itself_distinct(tmp_path):
    kexp = dict(HEROES, album="Live on KEXP", release_date="2016-05-05")
    r, _ = resolver(tmp_path, {"/release-group/rg": {"first-release-date": "2016",
                                                     "title": "Heroes", "secondary-types": ["Live"]}})
    info = r.resolve(dict(ITEM, album_release_date="1977"), kexp, "2016-05-05T09:00:00-07:00")
    by = {c["source"]: c for c in r.cache["tracks"]["sp1"]["candidates"]}
    assert by["mb_release_group"]["credible"] and by["kexp"]["credible"]
    assert info["date"] == "2016-05-05"  # same year, the more precise date wins
    # KEXP credible via a distinct release group even though its album text is plain
    r2, _ = resolver(tmp_path / "b", {"/release-group/rg": {"first-release-date": "2016",
                                                            "title": "Heroes", "secondary-types": ["Live"]}})
    r2.resolve(dict(ITEM, album_release_date="1977"), dict(HEROES, release_date="2016-05-05"),
               "2016-05-05T09:00:00-07:00")
    by = {c["source"]: c for c in r2.cache["tracks"]["sp1"]["candidates"]}
    assert by["kexp"]["credible"]


def test_new_anomalies_collected_and_recorded(tmp_path):
    r, _ = resolver(tmp_path)
    r.resolve({"id": "z", "name": "x", "artist": "A"}, {"song": "X"}, AIRED)
    r.resolve(ITEM, KEXP, AIRED)  # kexp 2008 vs spotify 2010 -> no anomalies
    assert [e["spotify_id"] for e in r.new_anomalies] == ["z"]
    e = r.new_anomalies[0]
    assert e["anomalies"] == ["date_missing"] and e["artist"] == "A" and e["song"] == "X"
    assert e["first_aired_at"] == AIRED and "logged_at" in e and "candidates" in e
    assert "date" in e and "source" in e
    path = tmp_path / "an.jsonl"
    assert rd.record_anomalies(str(path), r.new_anomalies) == 1
    assert rd.record_anomalies(str(path), r.new_anomalies) == 0  # one per spotify_id
    path.write_text(path.read_text() + '{"spotify_id": "tru')  # truncated line
    assert rd.record_anomalies(str(path), [dict(e, spotify_id="y")]) == 1
    assert rd.record_anomalies(str(path), []) == 0
    lines = [ln for ln in path.read_text().splitlines() if ln.startswith("{") and ln.endswith("}")]
    assert [json.loads(ln)["spotify_id"] for ln in lines] == ["z", "y"]
    assert rd.ANOMALIES_PATH == "data/release_anomalies.jsonl"


# ---------------------------------------------------------------- overrides

def write_overrides(tmp_path, data):
    (tmp_path / "ov.json").write_text(json.dumps(data))


@pytest.mark.parametrize("mode", ["original", "spotify_album"])
def test_override_wins_in_both_modes(tmp_path, mode):
    write_overrides(tmp_path, {"sp1": "1969-09", "sp2": {"date": "1970-01-01", "note": "n"},
                               "bad": "junk"})
    r, s = resolver(tmp_path, {"/recording/rec": rec_body("1999")}, mode=mode)
    info = r.resolve(ITEM, KEXP, AIRED)
    assert (info["date"], info["precision"], info["source"]) == ("1969-09", "month", "override")
    assert r.info_for(ITEM) == {"date": "1969-09", "precision": "month", "source": "override"}
    assert r.resolve(dict(ITEM, id="sp2"), KEXP, AIRED)["date"] == "1970-01-01"
    assert s.calls == [] and r.cache["tracks"] == {} and r.new_anomalies == []
    assert "bad" not in r.overrides


def test_override_beats_cached_record(tmp_path):
    r, _ = resolver(tmp_path, {"/recording/rec": rec_body("1999")})
    r.resolve(ITEM, KEXP, AIRED)
    r.save()
    write_overrides(tmp_path, {"sp1": "1960"})
    r2, s2 = resolver(tmp_path)
    assert r2.info_for(ITEM)["date"] == "1960"
    assert r2.resolve(ITEM, KEXP, AIRED)["source"] == "override"
    assert s2.calls == []


def test_corrupt_or_wrong_type_overrides_are_empty(tmp_path, capsys):
    (tmp_path / "ov.json").write_text("{nope")
    assert resolver(tmp_path)[0].overrides == {}
    assert "warning" in capsys.readouterr().err
    write_overrides(tmp_path, [1])
    assert resolver(tmp_path)[0].overrides == {}


# -------------------------------------------------------- outage and fallback

def test_outage_falls_through_to_kexp_and_sets_retry(tmp_path):
    r, s = resolver(tmp_path, {"/recording/rec": [FakeResponse(503)],
                               "/release-group/rg": [FakeResponse(503)],
                               "/isrc/ISRC1": [requests.ConnectionError("x")]})
    info = r.resolve(ITEM, dict(KEXP, release_date="2009-01-01"), AIRED)
    assert info["source"] == "kexp" and info["date"] == "2009-01-01"
    assert r.cache["tracks"]["sp1"]["retry"] is True
    assert len(s.calls) == 9
    assert r.mb.errored


def test_outage_falls_through_to_spotify(tmp_path):
    r, _ = resolver(tmp_path, {"/recording/rec": [FakeResponse(503)]})
    info = r.resolve(ITEM, {"recording_id": "rec"}, AIRED)
    assert info["source"] == "spotify_album" and info["date"] == "2010-05-05"
    assert r.cache["tracks"]["sp1"]["retry"] is True


def test_not_found_is_not_an_outage(tmp_path):
    r, _ = resolver(tmp_path)
    r.resolve(ITEM, KEXP, AIRED)
    assert "retry" not in r.cache["tracks"]["sp1"]


def test_retry_once_per_lifetime_then_resolved(tmp_path):
    r, s = resolver(tmp_path, {"/recording/rec": [FakeResponse(503)]})
    r.resolve(ITEM, KEXP, AIRED)
    r.save()
    r2, s2 = resolver(tmp_path, {"/recording/rec": rec_body("1999-09-09")})
    assert r2.resolve(ITEM, KEXP, AIRED)["source"] == "mb_recording"
    assert "retry" not in r2.cache["tracks"]["sp1"]
    n = len(s2.calls)
    r2.resolve(ITEM, KEXP, AIRED)
    assert len(s2.calls) == n

    r3, s3 = resolver(tmp_path / "t", {"/recording/rec": [FakeResponse(503)]})
    r3.resolve(ITEM, KEXP, AIRED)
    n = len(s3.calls)
    r3.resolve(ITEM, KEXP, AIRED)  # same lifetime: no second attempt
    assert len(s3.calls) == n
    assert r3.cache["tracks"]["sp1"]["retry"] is True


def test_missing_ids_skip_requests_and_no_client_built(tmp_path):
    r = rd.ReleaseDateResolver(cache_path=str(tmp_path / "c.json"),
                               overrides_path=str(tmp_path / "o.json"))
    info = r.resolve({"id": "x", "album_release_date": "2011"}, None)
    assert info["source"] == "spotify_album" and r.mb is None


def test_cache_hit_makes_zero_requests_and_info_for_uses_it(tmp_path):
    r, s = resolver(tmp_path, {"/recording/rec": rec_body("1980")})
    first = r.resolve(ITEM, KEXP, AIRED)
    r.save()
    r2, s2 = resolver(tmp_path)
    assert r2.resolve(ITEM, KEXP, AIRED) == first
    assert r2.info_for(ITEM) == {"date": "1980", "precision": "year", "source": "mb_recording"}
    assert s2.calls == [] and r2.lookups == 0
    assert r2.new_anomalies == []


def test_info_for_without_cache_uses_spotify_and_spotify_mode_ignores_cache(tmp_path):
    r, s = resolver(tmp_path)
    assert r.info_for(ITEM)["source"] == "spotify_album" and s.calls == []
    r.resolve(ITEM, KEXP, AIRED)
    r.save()
    r2, _ = resolver(tmp_path, mode="spotify_album")
    assert r2.info_for(ITEM)["source"] == "spotify_album"


# --------------------------------------------------------------------- cache

EMPTY = {"version": 2, "tracks": {}, "artists": {}}


@pytest.mark.parametrize("text", ["{not json", "[1, 2]", '{"sp1": {"date": "1980"}}',
                                  '{"version": 1, "tracks": {}}',
                                  '{"version": 2, "tracks": []}'])
def test_bad_cache_self_heals(tmp_path, capsys, text):
    cache = tmp_path / "rd.json"
    cache.write_text(text)
    r, _ = resolver(tmp_path)
    assert r.cache == EMPTY
    assert "warning" in capsys.readouterr().err
    r.save()
    assert json.loads(cache.read_text()) == EMPTY


def test_save_only_when_changed_and_atomic(tmp_path):
    cache = tmp_path / "sub" / "rd.json"
    mb, _ = make_mb(Routed({"/recording/rec": rec_body("1999")}), min_interval=0)
    r = rd.ReleaseDateResolver(mb=mb, cache_path=str(cache),
                               overrides_path=str(tmp_path / "o.json"))
    r.save()
    assert not cache.exists()
    r.resolve(ITEM, KEXP, AIRED)
    r.save()
    data = json.loads(cache.read_text())
    assert data["version"] == 2 and data["tracks"]["sp1"]["source"] == "mb_recording"
    for k in ("date", "precision", "source", "version", "version_reason", "agreement",
              "reason", "anomalies", "candidates"):
        assert k in data["tracks"]["sp1"]
    assert not (tmp_path / "sub" / "rd.json.tmp").exists()
    cache.unlink()
    r.save()  # unchanged -> no rewrite
    assert not cache.exists()


def test_max_lookups_budget(tmp_path):
    r, s = resolver(tmp_path, {"/recording/rec": rec_body("1999")}, max_lookups=1)
    a = r.resolve(ITEM, KEXP, AIRED)
    n = len(s.calls)
    b = r.resolve(dict(ITEM, id="sp2"), KEXP, AIRED)
    assert a["source"] == "mb_recording"
    assert b["source"] == "spotify_album" and b["version"] == "original"
    assert "sp2" not in r.cache["tracks"]
    assert len(s.calls) == n


def test_items_without_id_not_cached_or_logged(tmp_path):
    r, _ = resolver(tmp_path, {"/recording/rec": rec_body("1999")})
    info = r.resolve({"album_release_date": "2011"}, KEXP, AIRED)
    assert info["source"] == "mb_recording"
    assert r.cache["tracks"] == {} and r.new_anomalies == []


def test_first_aired_at_taken_from_kexp_dict(tmp_path):
    r, _ = resolver(tmp_path)
    info = r.resolve({"id": "q", "name": "S (Demo)"},
                     {"song": "S (Demo)", "first_aired_at": "2026-02-02T08:00:00-08:00"})
    assert info["date"] == "2026-02-02" and info["source"] == "kexp_first_air"


# ------------------------------------------- retry on any failed MB source

RG2008 = {"first-release-date": "2008", "title": "Album", "secondary-types": []}


def test_recording_outage_with_release_group_winner_is_retried_not_final(tmp_path):
    kexp = {k: v for k, v in KEXP.items() if k != "release_date"}
    r, _ = resolver(tmp_path, {"/recording/rec": [FakeResponse(503)],
                               "/release-group/rg": RG2008})
    info = r.resolve(ITEM, kexp, AIRED)
    assert info["source"] == "mb_release_group" and info["date"] == "2008"
    assert r.cache["tracks"]["sp1"]["retry"] is True
    r.save()
    # a fresh resolver over the same cache re-queries the recording
    r2, s2 = resolver(tmp_path, {"/recording/rec": rec_body("1970"),
                                 "/release-group/rg": RG2008})
    info2 = r2.resolve(ITEM, kexp, AIRED)
    assert "/recording/rec" in s2.paths()
    assert info2["date"] == "1970" and info2["source"] == "mb_recording"
    assert "retry" not in r2.cache["tracks"]["sp1"]


def test_recording_404_with_release_group_caches_without_retry(tmp_path):
    kexp = {k: v for k, v in KEXP.items() if k != "release_date"}
    r, _ = resolver(tmp_path, {"/release-group/rg": RG2008})
    info = r.resolve(ITEM, kexp, AIRED)
    assert info["source"] == "mb_release_group"
    assert "retry" not in r.cache["tracks"]["sp1"]


# ------------------------------------------- distinct-version identity

LIVE_KEXP = dict(KEXP, song="Song (Live on KEXP)", release_date="2020-01-01")
LIVE_ITEM = dict(ITEM, name="Song (Live)", album_release_date="2005-01-01")
LIVE_AIRED = "2020-03-03T09:00:00-08:00"


def _cands(r):
    by = {}
    for c in r.cache["tracks"]["sp1"]["candidates"]:
        by.setdefault(c["source"], c)
    return by


def test_distinct_play_ignores_other_distinct_recording_and_spotify_match(tmp_path):
    r, _ = resolver(tmp_path, {
        "/recording/rec": rec_body("2020", title="Song (Live on KEXP)", id="rec"),
        "/isrc/ISRC1": {"recordings": [rec_body("2005", id="other", title="Song (Live)")]},
    })
    info = r.resolve(LIVE_ITEM, LIVE_KEXP, LIVE_AIRED)
    assert info["version"] == "distinct_version"
    assert info["date"] == "2020" and info["source"] == "mb_recording"
    by = _cands(r)
    assert by["mb_isrc"]["credible"] is False and by["mb_isrc"]["why"] == "different_recording"
    assert by["spotify_album"]["credible"] is False
    assert by["spotify_album"]["why"] == "different_recording"


def test_distinct_play_spotify_credible_when_isrc_maps_to_played_recording(tmp_path):
    r, _ = resolver(tmp_path, {
        "/recording/rec": rec_body("2020", title="Song (Live on KEXP)", id="rec"),
        "/isrc/ISRC1": {"recordings": [rec_body("2020-02-02", id="rec",
                                                title="Song (Live on KEXP)")]},
    })
    r.resolve(dict(LIVE_ITEM, album_release_date="2020-06-06"), LIVE_KEXP, LIVE_AIRED)
    by = _cands(r)
    assert by["spotify_album"]["credible"] is True
    assert by["mb_isrc"]["credible"] is True


def test_distinct_play_without_recording_id_keeps_old_behaviour(tmp_path):
    kexp = {k: v for k, v in LIVE_KEXP.items() if k != "recording_id"}
    r, _ = resolver(tmp_path, {
        "/isrc/ISRC1": {"recordings": [rec_body("2005", id="other", title="Song (Live)")]},
    })
    info = r.resolve(LIVE_ITEM, kexp, LIVE_AIRED)
    by = _cands(r)
    assert by["mb_isrc"]["credible"] is True and by["spotify_album"]["credible"] is True
    assert info["date"].startswith("2005")
