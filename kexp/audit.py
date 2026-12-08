"""Coverage audit: did we examine every John Richards trackplay of a show day?

Read-only against KEXP; persists the latest results to data/coverage.json.
"""
import sys

from kexp import alerting
from kexp.fileutil import atomic_write_json, load_json
from kexp.plays import john_trackplays, play_key, show_window

COVERAGE_PATH = "data/coverage.json"
KEEP_DAYS = 60


def audit_day(kx, day, seen_keys, *, skip_host_check) -> dict:
    start, end = show_window(day)
    plays = kx.fetch_plays(start.isoformat(), end.isoformat())
    jp = john_trackplays(kx, plays, skip_host_check=skip_host_check)
    unexamined = [p for p in jp if play_key(p) not in seen_keys]
    n = len(jp)
    return {
        "date": day.isoformat(),
        "plays": n,
        "examined": n - len(unexamined),
        "unexamined": len(unexamined),
        "unexamined_pct": (len(unexamined) / n) if n else 0.0,
        "missing": [f'{(p.get("artist") or "").strip()} — {p.get("song") or ""}'
                    for p in unexamined[:20]],
    }


def should_alert(result, threshold=0.10) -> bool:
    return result.get("unexamined_pct", 0.0) > threshold


def save_result(result, path=COVERAGE_PATH) -> None:
    data = load_json(path, {})
    if not isinstance(data, dict):
        data = {}
    data[result["date"]] = result
    keep = sorted(data)[-KEEP_DAYS:]
    atomic_write_json(path, {k: data[k] for k in keep})


def latest_coverage(path=COVERAGE_PATH):
    data = load_json(path, {})
    if not isinstance(data, dict) or not data:
        return None
    return data[max(data)]


def run_coverage_audit(kx, config, day, seen_keys, *, skip_host_check,
                       path=COVERAGE_PATH) -> dict:
    """Audit `day`, persist, alert when >10% unexamined. Never raises."""
    try:
        try:
            result = audit_day(kx, day, seen_keys, skip_host_check=skip_host_check)
        except Exception as e:  # noqa: BLE001
            print(f"[audit] KEXP failure auditing {day}: {e}", file=sys.stderr)
            result = {"date": day.isoformat(), "error": str(e)}
        save_result(result, path)
        if should_alert(result):
            pct = result["unexamined_pct"]
            body = (f"Coverage audit for {result['date']}: {result['plays']} plays, "
                    f"{result['examined']} examined, {result['unexamined']} never examined "
                    f"({pct:.0%}).\n\nMissing (up to 20):\n"
                    + "\n".join(result["missing"]))
            alerting.send_failure_email(
                config,
                subject=f"{config.mail_subject_prefix} — COVERAGE AUDIT: "
                        f"{pct:.0%} of {result['date']} plays never examined",
                body=body)
        return result
    except Exception as e:  # noqa: BLE001
        print(f"[audit] failed: {e}", file=sys.stderr)
        return {"date": day.isoformat(), "error": str(e)}
