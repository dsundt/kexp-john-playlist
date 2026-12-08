import pytest
import requests

from kexp import spotify_client
from kexp.spotify_client import SpotifyClient
from tests.conftest import FakeResponse


def _cfg():
    from kexp.config import Config
    return Config.from_env({"SPOTIFY_CLIENT_ID": "i", "SPOTIFY_CLIENT_SECRET": "s",
                            "SPOTIFY_REFRESH_TOKEN": "r", "SPOTIFY_PLAYLIST_ID": "pl"})


def _client(fs):
    return SpotifyClient(fs, _cfg(), sleep=lambda *_: None)


def test_default_uses_tracks(fake_session):
    fake_session.queue("post", FakeResponse(201, {"snapshot_id": "S"}))
    _client(fake_session).insert_items("tok", ["u"], 0)
    assert fake_session.calls[0]["url"].endswith("/playlists/pl/tracks")


def test_404_on_tracks_falls_back_to_items_and_retries_once(fake_session, capsys):
    fake_session.queue("post", FakeResponse(404, {"error": {"status": 404}}),
                       FakeResponse(201, {"snapshot_id": "S"}),
                       FakeResponse(201, {"snapshot_id": "S2"}))
    assert _client(fake_session).insert_items("tok", ["u"], 0) == "S"
    urls = [c["url"] for c in fake_session.calls]
    assert len(urls) == 2
    assert urls[0].endswith("/tracks") and urls[1].endswith("/items")
    # Sticky for the rest of the process, including other client instances.
    _client(fake_session).insert_items("tok", ["u"], 0)
    assert fake_session.calls[-1]["url"].endswith("/items")
    assert capsys.readouterr().err.count("switching to") == 1  # warned once


def test_410_and_removed_body_trigger_switch(fake_session):
    fake_session.queue("get", FakeResponse(410, {}),
                       FakeResponse(200, {"items": [], "next": None}))
    _client(fake_session)._page_items("tok")
    assert fake_session.calls[-1]["url"].endswith("/items")

    spotify_client._reset_endpoint_state()
    fake_session.queue("get", FakeResponse(400, text="This endpoint has been removed"),
                       FakeResponse(200, {"items": [], "next": None}))
    _client(fake_session)._page_items("tok")
    assert fake_session.calls[-1]["url"].endswith("/items")


def test_forced_items(fake_session, monkeypatch):
    monkeypatch.setenv("PLAYLIST_ITEMS_ENDPOINT", "items")
    fake_session.queue("put", FakeResponse(200, {"snapshot_id": "S"}))
    _client(fake_session).move_items("tok", 0, 2, 1, "S0")
    assert [c["url"] for c in fake_session.calls] == [
        "https://api.spotify.com/v1/playlists/pl/items"]


def test_forced_tracks_never_switches(fake_session, monkeypatch):
    monkeypatch.setenv("PLAYLIST_ITEMS_ENDPOINT", "tracks")
    fake_session.queue("post", FakeResponse(404, {}))
    with pytest.raises(requests.HTTPError):
        _client(fake_session).insert_items("tok", ["u"], 0)
    assert len(fake_session.calls) == 1


def test_no_infinite_retry_when_items_also_404(fake_session):
    fake_session.queue("delete", FakeResponse(404, {}), FakeResponse(404, {}),
                       FakeResponse(404, {}))
    with pytest.raises(requests.HTTPError):
        _client(fake_session).remove_duplicate_uris(
            "tok", "S", [{"uri": "u", "remove_count": 1, "total_count": 1}])
    assert [c["url"].rsplit("/", 1)[1] for c in fake_session.calls] == ["tracks", "items"]


@pytest.mark.parametrize("status", [400, 401, 403, 429, 500])
def test_non_404_errors_do_not_switch(fake_session, status):
    fake_session.queue("post", *[FakeResponse(status, {"error": "x"}) for _ in range(3)])
    with pytest.raises(requests.HTTPError):
        _client(fake_session).insert_items("tok", ["u"], 0)
    assert all(c["url"].endswith("/tracks") for c in fake_session.calls)
    assert spotify_client._endpoint_state["resolved"] is None


# ------------------------------------------------------------ _page_items parsing

def _trk(i):
    return {"uri": f"spotify:track:{i}", "id": str(i), "name": f"S{i}",
            "artists": [{"name": "X"}], "album": {"release_date": "2020"},
            "external_ids": {"isrc": f"I{i}"}}


def test_page_items_reads_item_key_and_requests_limit_50(fake_session):
    fake_session.queue("get", FakeResponse(200, {"items": [{"item": _trk(1)}, {"item": _trk(2)}],
                                                 "next": None}))
    items = _client(fake_session)._page_items("tok")
    assert [(i["id"], i["position"]) for i in items] == [("1", 0), ("2", 1)]
    assert items[0]["isrc"] == "I1" and items[0]["album_release_date"] == "2020"
    assert fake_session.calls[0]["params"] == {"limit": 50, "offset": 0}


def test_page_items_mixed_track_and_item_and_bad_rows_advance_position(fake_session):
    fake_session.queue("get", FakeResponse(200, {"items": [
        {"track": _trk(1)}, None, {"item": None}, "junk", {"item": "x"},
        {"item": _trk(2)}, {"track": None, "item": None}, {"track": _trk(3)}], "next": None}))
    items = _client(fake_session)._page_items("tok")
    assert [(i["id"], i["position"]) for i in items] == [("1", 0), ("2", 5), ("3", 7)]


def test_page_items_short_page_with_next_uses_returned_row_count_as_offset(fake_session):
    fake_session.queue(
        "get",
        FakeResponse(200, {"items": [{"item": _trk(i)} for i in range(30)], "next": "more"}),
        FakeResponse(200, {"items": [{"item": _trk(i)} for i in range(30, 45)], "next": None}))
    items = _client(fake_session)._page_items("tok")
    assert [c["params"]["offset"] for c in fake_session.calls] == [0, 30]
    assert [i["position"] for i in items] == list(range(45))


def test_page_items_empty_page_with_next_does_not_loop(fake_session):
    fake_session.queue("get", FakeResponse(200, {"items": [], "next": "more"}))
    assert _client(fake_session)._page_items("tok") == []
    assert len(fake_session.calls) == 1
