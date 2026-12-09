"""Pure rendering of the daily summary email.

No I/O, no SMTP — sending stays in `kexp.alerting`/`kexp.pipeline`. Given
today's added-track rows and (optionally) a near-dupe report from
`kexp.dedupe.classify`, produce a `(subject, body)` pair.
"""


MAX_ANOMALIES = 20


def _anomaly_lines(anomalies):
    lines = []
    for a in list(anomalies)[:MAX_ANOMALIES]:
        kinds = ", ".join(str(k) for k in (a.get("anomalies") or []))
        lines.append(f"- {a.get('artist', '')} — {a.get('song', '')}: {kinds} "
                     f"({a.get('date') or 'no date'}, {a.get('source') or 'unknown'})")
    extra = len(anomalies) - MAX_ANOMALIES
    if extra > 0:
        lines.append(f"- (+{extra} more in data/release_anomalies.jsonl)")
    return lines


MAX_NEAR_MISSES = 20


def _near_miss_lines(near_misses):
    lines = []
    for r in list(near_misses)[:MAX_NEAR_MISSES]:
        lines.append(f"- {r.get('artist', '')} — {r.get('song', '')} -> "
                     f"{r.get('candidate', '')} ({r.get('reason', '')})")
    extra = len(near_misses) - MAX_NEAR_MISSES
    if extra > 0:
        lines.append(f"(+{extra} more in data/near_misses.csv)")
    return lines


def render_daily(rows, near_dupe_report, *, date_str, prefix, anomalies=None,
                 near_misses=None, retry_stats=None):
    count = len(rows)
    subject = f"{prefix} — {date_str} ({count} track{'s' if count != 1 else ''})"

    if rows:
        lines = [f"- {r['artist']} — {r['song']}  ({r['spotify_url']})" for r in rows]
        list_block = "\n".join(lines)
    else:
        list_block = "(No tracks logged today.)"

    body = (
        f"John Richards — KEXP Morning Show (7–10am PT)\n"
        f"Date: {date_str}\n"
        f"Tracks added: {count}\n\n{list_block}\n"
    )

    if anomalies:
        body += ("\nRelease dates — needs a look:\n"
                 + "\n".join(_anomaly_lines(anomalies)) + "\n")

    if near_misses:
        near_misses = list(near_misses)
        body += ("\nNeeds a look — possible matches NOT added:\n"
                 + "\n".join(_near_miss_lines(near_misses)) + "\n")

    if retry_stats:
        body += (f"\nRetry queue: {int(retry_stats.get('total', 0))} waiting "
                 f"({int(retry_stats.get('review', 0))} need a look)\n")

    if near_dupe_report:
        dupe_lines = []
        for group in near_dupe_report:
            artist = group.get("artist", "")
            names = ", ".join(
                sorted({item.get("name", "") for item in group.get("items", [])})
            )
            dupe_lines.append(f"- {artist}: {names}")
        body += ("\nPossible duplicates to review (version-distinct near-dupes among "
                 "existing playlist tracks, as of this run's playlist read):\n"
                 + "\n".join(dupe_lines) + "\n")

    body += "\n–––\nThis email was sent by your GitHub Action."

    return subject, body
