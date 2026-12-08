"""KEXP play helpers shared by the pipeline and the coverage audit."""
import re
from datetime import datetime, timedelta, date
from zoneinfo import ZoneInfo

PT = ZoneInfo("America/Los_Angeles")

_CLEAN_BRACKET_RE = re.compile(r"\s*\[[^\]]+\]\s*$")
_CLEAN_PAREN_RE = re.compile(r"\s*\([^)]+\)\s*$")
_CLEAN_REMASTER_RE = re.compile(r"\s+-\s+Remaster(ed)?\s*\d*$", re.I)


def clean_title(s):
    """Port of the original clean_title: strip trailing bracket/paren/remaster."""
    if not s:
        return s
    s = _CLEAN_BRACKET_RE.sub("", s)
    s = _CLEAN_PAREN_RE.sub("", s)
    s = _CLEAN_REMASTER_RE.sub("", s)
    return s.strip()


def is_morning_show_airdate(airdate_iso):
    try:
        dt = datetime.fromisoformat(airdate_iso)
    except Exception:
        return False
    dt_pt = dt.astimezone(PT)
    return (dt_pt.weekday() < 5) and (7 <= dt_pt.hour < 10)


def play_key(p) -> str:
    artist = (p.get("artist") or "").strip()
    song = clean_title(p.get("song") or "")
    return f'jr::{p.get("track_id") or (artist.lower() + "::" + song.lower())}'


def john_trackplays(kx, plays, *, skip_host_check):
    """Plays that count for the playlist, in the original process_window order."""
    out = []
    for p in plays:
        if p.get("play_type") != "trackplay":
            continue
        if not is_morning_show_airdate(p.get("airdate") or ""):
            continue
        if not skip_host_check and not kx.is_john_show(p.get("show_uri")):
            continue
        artist = (p.get("artist") or "").strip()
        song = clean_title(p.get("song") or "")
        if not artist or not song:
            continue
        out.append(p)
    return out


def show_window(day):
    """07:00-10:00 PT datetimes for `day`."""
    return (datetime(day.year, day.month, day.day, 7, 0, 0, tzinfo=PT),
            datetime(day.year, day.month, day.day, 10, 0, 0, tzinfo=PT))


def previous_weekday(day) -> date:
    d = day - timedelta(days=1)
    while d.weekday() >= 5:
        d -= timedelta(days=1)
    return d
