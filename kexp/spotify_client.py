"""Spotify client: auth, ISRC-aware read, snapshot-guarded safe DELETE, verified reorder.

Playlist mutations are intentionally NOT full-replace for dedupe:
`remove_duplicate_uris` issues uri-based DELETEs (batched, all carrying the SAME
snapshot_id). Spotify's `DELETE /playlists/{id}/tracks` no longer honors a per-uri
`positions` array — supplying a `uri` removes ALL of its occurrences — so dedupe
deletes each duplicated uri outright and, for the rare same-uri exact dup, re-adds
the copies it means to keep. Only uris that appear in the removal set are ever
touched, so this can never truncate the playlist to whatever page happened to be
read. `replace_with_verify` is for reorder only, and re-fetches + compares the
resulting URI set before returning success — callers must back up first and restore
from that backup if `PlaylistVerifyError` is raised.
"""
import json
import os
import re
import sys
import time

import requests

from kexp.fileutil import atomic_write_json
from kexp.http import request_json

TOKEN_URL = "https://accounts.spotify.com/api/token"
PLAYLIST_ITEMS_TPL = "https://api.spotify.com/v1/playlists/{playlist_id}/tracks"
PLAYLIST_ITEMS_NEW_TPL = "https://api.spotify.com/v1/playlists/{playlist_id}/items"
PLAYLIST_OBJECT_TPL = "https://api.spotify.com/v1/playlists/{playlist_id}"
PLAYLIST_CACHE_PATH = "data/playlist_cache.json"

# Process-wide endpoint choice for playlist-item calls. None = undecided (use
# /tracks); "items" once Spotify has been seen to remove /tracks.
_endpoint_state = {"resolved": None}
_REMOVED_BODY_RE = re.compile(
    r"(endpoint|resource|api).{0,60}(removed|deprecated|no longer)"
    r"|no longer (available|supported)", re.I | re.S)


def _reset_endpoint_state():
    """Forget a runtime fallback to /items (used by tests)."""
    _endpoint_state["resolved"] = None


def _endpoint_mode() -> str:
    mode = (os.environ.get("PLAYLIST_ITEMS_ENDPOINT") or "auto").strip().lower()
    return mode if mode in ("tracks", "items", "auto") else "auto"


def _looks_removed(exc) -> bool:
    r = getattr(exc, "response", None)
    if r is None:
        return False
    if r.status_code in (404, 410):
        return True
    return 400 <= r.status_code < 500 and bool(_REMOVED_BODY_RE.search(r.text or ""))


class PlaylistVerifyError(RuntimeError):
    """Raised when a post-replace re-fetch's URI set doesn't match what was written."""


class SpotifyClient:
    def __init__(self, session, config, sleep=time.sleep):
        self.session = session
        self.config = config
        self.sleep = sleep

    def _playlist_items_url(self):
        mode = _endpoint_mode()
        use_items = mode == "items" or (mode == "auto" and _endpoint_state["resolved"] == "items")
        tpl = PLAYLIST_ITEMS_NEW_TPL if use_items else PLAYLIST_ITEMS_TPL
        return tpl.format(playlist_id=self.config.playlist_id)

    def _items_request(self, method, **kw):
        """Single resolver for every playlist-items call (get/post/put/delete).

        Uses /tracks by default. In auto mode, a 404/410 (or a 4xx whose body says
        the endpoint was removed) switches the whole client to /items for the rest
        of the process and retries exactly once. Other errors propagate unchanged.
        """
        try:
            return request_json(self.session, method, self._playlist_items_url(),
                                sleep=self.sleep, **kw)
        except requests.HTTPError as e:
            if (_endpoint_mode() != "auto" or _endpoint_state["resolved"] == "items"
                    or not _looks_removed(e)):
                raise
            _endpoint_state["resolved"] = "items"
            print("[spotify] WARNING: /playlists/{id}/tracks appears to be removed "
                  f"(HTTP {e.response.status_code}); switching to /playlists/{{id}}/items "
                  "for the rest of this process", file=sys.stderr)
            return request_json(self.session, method, self._playlist_items_url(),
                                sleep=self.sleep, **kw)

    def _auth_headers(self, token):
        return {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}

    def refresh_token(self) -> str:
        """Exchange the refresh token for an access token.

        Retries network errors and 5xx (mirrors kexp.http.request_json's backoff).
        Logs Spotify's error body on failure but NEVER the secret values
        themselves (lengths only). 4xx (invalid_grant/invalid_client) fails fast.
        """
        data = {"grant_type": "refresh_token", "refresh_token": self.config.refresh_token}
        auth = (self.config.client_id, self.config.client_secret)
        last_exc = None
        for attempt in range(3):
            try:
                r = self.session.post(TOKEN_URL, data=data, auth=auth, timeout=20)
            except requests.RequestException as e:
                last_exc = e
                print(f"[token-refresh] network error (attempt {attempt + 1}/3): {e}", file=sys.stderr)
                self.sleep(2 * (attempt + 1))
                continue
            if r.status_code == 200:
                return r.json()["access_token"]
            print(
                f"[token-refresh] status={r.status_code} body={r.text} "
                f"(client_id_len={len(self.config.client_id or '')} "
                f"secret_len={len(self.config.client_secret or '')} "
                f"refresh_len={len(self.config.refresh_token or '')})",
                file=sys.stderr,
            )
            if 400 <= r.status_code < 500:
                r.raise_for_status()
            last_exc = requests.HTTPError(f"{r.status_code} on token refresh", response=r)
            self.sleep(2 * (attempt + 1))
        raise last_exc

    def get_snapshot_id(self, token):
        """Single `GET .../playlists/{id}?fields=snapshot_id` call."""
        obj_url = PLAYLIST_OBJECT_TPL.format(playlist_id=self.config.playlist_id)
        obj_r = request_json(
            self.session, "get", obj_url, expect=200, sleep=self.sleep,
            headers={"Authorization": f"Bearer {token}"},
            params={"fields": "snapshot_id"}, timeout=30,
        )
        return obj_r.json().get("snapshot_id")

    def fetch_playlist_cached(self, token, cache_path=PLAYLIST_CACHE_PATH):
        """Return (snapshot_id, items), paging only when the snapshot changed.

        Reads the snapshot id first (one call). If `cache_path` holds the same
        snapshot_id its items are returned with no paging; otherwise (changed,
        missing or corrupt cache) the playlist is paged and the cache rewritten
        atomically.
        """
        snapshot_id = self.get_snapshot_id(token)
        if snapshot_id:
            try:
                with open(cache_path, encoding="utf-8") as f:
                    cached = json.load(f)
                if (isinstance(cached, dict) and cached.get("snapshot_id") == snapshot_id
                        and isinstance(cached.get("items"), list)):
                    return snapshot_id, cached["items"]
            except FileNotFoundError:
                pass
            except (OSError, ValueError) as e:
                print(f"[playlist-cache] unreadable {cache_path}: {e}; re-paging",
                      file=sys.stderr)
        items = self._page_items(token)
        if snapshot_id:
            try:
                atomic_write_json(cache_path, {"snapshot_id": snapshot_id, "items": items},
                                  indent=None)
            except OSError as e:
                print(f"[playlist-cache] could not write {cache_path}: {e}", file=sys.stderr)
        return snapshot_id, items

    def fetch_playlist(self, token):
        """Return (snapshot_id, items), always a full uncached read.

        Item keys: uri,id,isrc,name,artist,album_release_date,album_name,
        album_type,album_release_date_precision,position.

        `snapshot_id` is NOT present on the `GET .../tracks` paging response
        (only `items`/`next`) -- it lives on the playlist object itself, so
        it's fetched with a separate `GET .../playlists/{id}?fields=snapshot_id`.
        """
        snapshot_id = self.get_snapshot_id(token)
        return snapshot_id, self._page_items(token)

    def _page_items(self, token):
        items = []
        headers = {"Authorization": f"Bearer {token}"}

        limit = 50
        offset = 0
        position = 0
        while True:
            r = self._items_request(
                "get", expect=200,
                headers=headers, params={"limit": limit, "offset": offset}, timeout=30,
            )
            data = r.json()
            rows = data.get("items") or []
            for it in rows:
                tr = it.get("item") or it.get("track") if isinstance(it, dict) else None
                if not isinstance(tr, dict) or not tr:
                    position += 1
                    continue
                album = tr.get("album") or {}
                external_ids = tr.get("external_ids") or {}
                items.append({
                    "uri": tr.get("uri"),
                    "id": tr.get("id"),
                    "isrc": external_ids.get("isrc"),
                    "name": tr.get("name"),
                    "artist": ", ".join([a.get("name", "") for a in (tr.get("artists") or [])]),
                    "album_release_date": album.get("release_date") or "",
                    "album_name": album.get("name") or "",
                    "album_type": album.get("album_type") or "",
                    "album_release_date_precision": album.get("release_date_precision") or "",
                    "position": position,
                })
                position += 1
            if data.get("next") and rows:
                offset += len(rows)
            else:
                break
        return items

    def insert_items(self, token, uris, position):
        """Insert `uris` at `position` (POST, <=100 uris). Returns new snapshot_id."""
        if len(uris) > 100:
            raise ValueError("insert_items takes at most 100 uris per call")
        r = self._items_request(
            "post", expect=201,
            headers=self._auth_headers(token),
            json={"uris": list(uris), "position": position}, timeout=30,
        )
        return r.json().get("snapshot_id")

    def move_items(self, token, range_start, insert_before, range_length, snapshot_id):
        """Reorder in place (PUT range_start/insert_before/range_length). Returns new snapshot_id."""
        r = self._items_request(
            "put", expect=200,
            headers=self._auth_headers(token),
            json={"range_start": range_start, "insert_before": insert_before,
                  "range_length": range_length, "snapshot_id": snapshot_id},
            timeout=30,
        )
        return r.json().get("snapshot_id")

    def remove_duplicate_uris(self, token, snapshot_id, removals) -> None:
        """Remove duplicate occurrences of uris, uri-based (NOT positional).

        `removals` is a list of dicts, one per distinct uri to touch::

            {"uri": str, "remove_count": int, "total_count": int}

        `total_count` is how many times that uri occurs in the playlist and
        `remove_count` how many of those to drop. Spotify's DELETE endpoint
        removes ALL occurrences of a supplied uri (the per-uri `positions` array
        is no longer honored), so for each uri we:

          * DELETE the uri outright (removes all `total_count` copies), batching
            <=100 uris per call, every batch carrying the SAME snapshot_id; then
          * if `keep = total_count - remove_count > 0`, re-add `keep` copies with
            POST (batched <=100). This path only fires for same-uri exact dupes,
            which add-time dedupe prevents — the pre-write backup is the net.

        Only uris present in `removals` are ever touched, so the pass cannot
        truncate the playlist regardless of how many batches it takes.
        """
        headers = self._auth_headers(token)

        delete_objs = [{"uri": r["uri"]} for r in removals]
        for i in range(0, len(delete_objs), 100):
            batch = delete_objs[i:i + 100]
            body = {"tracks": batch, "snapshot_id": snapshot_id}
            self._items_request(
                "delete", expect=200,
                headers=headers, json=body, timeout=30,
            )

        readd = []
        for r in removals:
            keep = r["total_count"] - r["remove_count"]
            if keep > 0:
                readd.extend([r["uri"]] * keep)
        for i in range(0, len(readd), 100):
            batch = readd[i:i + 100]
            self._items_request(
                "post", expect=201,
                headers=headers, json={"uris": batch}, timeout=30,
            )

    def reorder(self, token, ordered_uris) -> None:
        """Caller-supplied full reorder (PUT first 100 + POST rest). NOT used by dedupe."""
        headers = self._auth_headers(token)
        first = ordered_uris[:100]
        rest = ordered_uris[100:]
        self._items_request(
            "put", expect=200,
            headers=headers, json={"uris": first}, timeout=30,
        )
        for i in range(0, len(rest), 100):
            batch = rest[i:i + 100]
            self._items_request(
                "post", expect=201,
                headers=headers, json={"uris": batch}, timeout=30,
            )

    def replace_with_verify(self, token, ordered_uris, expected_set) -> bool:
        """Replace playlist contents (PUT first100 + POST rest), then verify.

        Backup is the caller's responsibility. After writing, re-fetches the
        playlist and compares its resulting URI set to `expected_set`; raises
        `PlaylistVerifyError` on mismatch so the caller can restore from backup
        and alert. Returns True on verified success.
        """
        self.reorder(token, ordered_uris)
        _, items = self.fetch_playlist(token)
        actual_set = {it["uri"] for it in items}
        if actual_set != expected_set:
            raise PlaylistVerifyError(
                f"post-replace verify failed: expected {len(expected_set)} uris, "
                f"got {len(actual_set)} (missing={len(expected_set - actual_set)}, "
                f"extra={len(actual_set - expected_set)})"
            )
        return True
