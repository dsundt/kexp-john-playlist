#!/usr/bin/env python3
"""Offline evaluation harness for the matcher (kexp.matching.search_match).

Usage:
    python scripts/matching_eval.py [--gold PATH] [--json] [--strict] [--sweep]

The gold file (tests/fixtures/matching_gold.json) holds labelled plays, each with the
Spotify-like candidates a search would return and, optionally, the MusicBrainz info
a fake assist should hand back.  Labels:
    match      one candidate (expected_id) is the right recording; a high must pick it
    absent     no candidate is acceptable; any high is a WRONG ACCEPT
    ambiguous  expected_id is the shown candidate but it is unverified; any outcome
               is allowed, a high is reported as an "unverified accept"

Metrics
    precision = correct highs / highs on non-ambiguous cases
                (correct = label "match" AND the picked id == expected_id)
    recall    = correct highs / "match" cases
    review rate = reviews / all cases

Re-calibrating HIGH / REVIEW
    1. Edit the gold file (add every new failure as a case first; wrong adds are worse
       than misses).
    2. Run `python scripts/matching_eval.py --sweep`.  It re-thresholds the returned
       scores for HIGH in 0.80..1.00 (step 0.01) and prints precision / recall / review
       rate per value.  Pick the smallest HIGH that keeps precision at 100% on the
       non-ambiguous cases, then check that the invariant in kexp/matching.py still
       holds (no non-"full" artist tier and no "unclassified" title can reach HIGH).
    3. The sweep is an approximation: it re-labels the score of the best candidate
       the matcher returned and cannot change which candidate was picked or which
       queries were issued (those depend on HIGH through early exit).  After changing
       the constants, re-run the plain evaluation for the real numbers.
    4. Run `--strict` (exit 1 if precision < 0.99 or any wrong accept) and the test
       tests/test_matching_eval.py.
"""

import argparse
import copy
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from kexp import matching  # noqa: E402

DEFAULT_GOLD = os.path.join(ROOT, "tests", "fixtures", "matching_gold.json")
PRECISION_FLOOR = 0.99
LABELS = ("match", "absent", "ambiguous")


class FakeAssist:
    """MatchAssist stand-in: lookup() returns a copy of the case's MusicBrainz info."""

    def __init__(self, info):
        self._info = info

    def lookup(self, artist, song, recording_id=None, **kwargs):
        if self._info is None:
            return None
        return copy.deepcopy(self._info)


def make_search_fn(candidates):
    def search_fn(query, params=None):
        if isinstance(query, str) and query.startswith("isrc:"):
            code = query[len("isrc:"):].strip()
            return [copy.deepcopy(c) for c in candidates
                    if (c.get("external_ids") or {}).get("isrc") == code]
        return [copy.deepcopy(c) for c in candidates]
    return search_fn


def run_case(case):
    assist = FakeAssist(case["mb"]) if case.get("mb") is not None else None
    result = matching.search_match(
        make_search_fn(case["candidates"]), case["artist"], case["song"],
        assist=assist, recording_id=case.get("recording_id"))
    track = result.get("track")
    track_id = track.get("id") if isinstance(track, dict) else None
    confidence = result.get("confidence")
    label = case["label"]
    high = confidence == "high"
    wrong = high and (label == "absent"
                      or (label == "match" and track_id != case.get("expected_id")))
    correct = high and label == "match" and track_id == case.get("expected_id")
    return {
        "id": case["id"], "source": case["source"], "class": case["class"],
        "label": label, "artist": case["artist"], "song": case["song"],
        "expected_id": case.get("expected_id"), "track_id": track_id,
        "track_name": track.get("name") if isinstance(track, dict) else None,
        "confidence": confidence, "score": float(result.get("score") or 0.0),
        "reason": result.get("reason"), "detail": result.get("detail"),
        "layer": result.get("layer"), "requests": result.get("requests") or {},
        "correct": correct, "wrong_accept": wrong,
        "unverified_accept": high and label == "ambiguous",
    }


def _ratio(num, den):
    return round(num / den, 4) if den else 1.0


def summarize(rows):
    n = len(rows)
    high = [r for r in rows if r["confidence"] == "high"]
    review = [r for r in rows if r["confidence"] == "review"]
    none = [r for r in rows if r["confidence"] not in ("high", "review")]
    highs_decided = [r for r in high if r["label"] != "ambiguous"]
    correct = [r for r in rows if r["correct"]]
    matches = [r for r in rows if r["label"] == "match"]
    layers = {}
    for r in high:
        key = r["layer"] or "?"
        layers[key] = layers.get(key, 0) + 1
    labels = {k: sum(1 for r in rows if r["label"] == k) for k in LABELS}
    sp = sum(int(r["requests"].get("spotify", 0)) for r in rows)
    mb = sum(int(r["requests"].get("mb", 0)) for r in rows)
    return {
        "cases": n, "labels": labels,
        "high": len(high), "review": len(review), "none": len(none),
        "precision": _ratio(len(correct), len(highs_decided)),
        "recall": _ratio(len(correct), len(matches)),
        "review_rate": _ratio(len(review), n),
        "correct_highs": len(correct), "highs_non_ambiguous": len(highs_decided),
        "match_cases": len(matches),
        "wrong_accepts": sum(1 for r in rows if r["wrong_accept"]),
        "unverified_accepts": sum(1 for r in rows if r["unverified_accept"]),
        "layer_yield": layers,
        "requests": {"spotify": sp, "mb": mb},
    }


def by_class(rows):
    out = {}
    for r in rows:
        c = out.setdefault(r["class"], {"cases": 0, "high": 0, "review": 0, "none": 0,
                                        "correct": 0, "wrong_accepts": 0})
        c["cases"] += 1
        c[r["confidence"] if r["confidence"] in ("high", "review") else "none"] += 1
        c["correct"] += 1 if r["correct"] else 0
        c["wrong_accepts"] += 1 if r["wrong_accept"] else 0
    return dict(sorted(out.items()))


def evaluate(gold_cases):
    """Run the matcher over gold cases; return metrics plus per-case results."""
    rows = [run_case(c) for c in gold_cases]
    out = summarize(rows)
    out["results"] = rows
    out["by_class"] = by_class(rows)
    out["corpus"] = summarize([r for r in rows if r["source"] == "corpus"])
    out["synthetic"] = summarize([r for r in rows if r["source"] == "synthetic"])
    out["wrong_accept_cases"] = [r for r in rows if r["wrong_accept"]]
    out["unverified_accept_cases"] = [r for r in rows if r["unverified_accept"]]
    return out


def sweep(rows, lo=80, hi=100):
    """Re-threshold the returned scores for HIGH in lo/100 .. hi/100 (step 0.01)."""
    review_floor = getattr(matching, "REVIEW", 0.70)
    scored = [r for r in rows if r["track_id"] is not None]
    matches = sum(1 for r in rows if r["label"] == "match")
    out = []
    for pct in range(lo, hi + 1):
        h = pct / 100.0
        highs = [r for r in scored if r["score"] >= h - 1e-9]
        decided = [r for r in highs if r["label"] != "ambiguous"]
        correct = [r for r in decided if r["label"] == "match" and r["track_id"] == r["expected_id"]]
        reviews = [r for r in scored if review_floor - 1e-9 <= r["score"] < h - 1e-9]
        out.append({
            "high": h, "highs": len(highs), "precision": _ratio(len(correct), len(decided)),
            "recall": _ratio(len(correct), matches),
            "review_rate": _ratio(len(reviews), len(rows)),
            "wrong_accepts": len(decided) - len(correct),
        })
    return out


def _fmt(s):
    return ("cases=%d (match=%d absent=%d ambiguous=%d)  high=%d review=%d none=%d\n"
            "  precision=%.4f (%d/%d)  recall=%.4f (%d/%d)  review_rate=%.4f\n"
            "  wrong_accepts=%d unverified_accepts=%d  layers=%s  requests=%s"
            % (s["cases"], s["labels"]["match"], s["labels"]["absent"], s["labels"]["ambiguous"],
               s["high"], s["review"], s["none"],
               s["precision"], s["correct_highs"], s["highs_non_ambiguous"],
               s["recall"], s["correct_highs"], s["match_cases"], s["review_rate"],
               s["wrong_accepts"], s["unverified_accepts"],
               json.dumps(s["layer_yield"], sort_keys=True), json.dumps(s["requests"], sort_keys=True)))


def render(ev):
    lines = ["== ALL ==", _fmt(ev), "== CORPUS ==", _fmt(ev["corpus"]),
             "== SYNTHETIC ==", _fmt(ev["synthetic"]), "== PER CLASS ==",
             "%-5s %6s %5s %6s %5s %8s %6s" % ("class", "cases", "high", "review", "none", "correct", "wrong")]
    for k, c in ev["by_class"].items():
        lines.append("%-5s %6d %5d %6d %5d %8d %6d" % (
            k, c["cases"], c["high"], c["review"], c["none"], c["correct"], c["wrong_accepts"]))
    lines.append("== WRONG ACCEPTS (%d) ==" % len(ev["wrong_accept_cases"]))
    for r in ev["wrong_accept_cases"]:
        lines.append("  %s [%s] %s - %s -> %s (%s) score=%.2f reason=%s expected=%s"
                     % (r["id"], r["label"], r["artist"], r["song"], r["track_id"],
                        r["track_name"], r["score"], r["reason"], r["expected_id"]))
    lines.append("== UNVERIFIED ACCEPTS (%d) ==" % len(ev["unverified_accept_cases"]))
    for r in ev["unverified_accept_cases"]:
        lines.append("  %s %s - %s -> %s (%s) score=%.2f reason=%s"
                     % (r["id"], r["artist"], r["song"], r["track_id"], r["track_name"],
                        r["score"], r["reason"]))
    return "\n".join(lines)


def load_gold(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--gold", default=DEFAULT_GOLD)
    ap.add_argument("--json", action="store_true", help="print the full result as JSON")
    ap.add_argument("--strict", action="store_true",
                    help="exit 1 if precision < %.2f or any wrong accept" % PRECISION_FLOOR)
    ap.add_argument("--sweep", action="store_true", help="print a HIGH threshold sweep 0.80..1.00")
    args = ap.parse_args(argv)

    ev = evaluate(load_gold(args.gold))
    if args.json:
        print(json.dumps(ev, indent=1, ensure_ascii=False, sort_keys=True))
    else:
        print(render(ev))
    if args.sweep:
        print("== SWEEP (REVIEW=%.2f) ==" % getattr(matching, "REVIEW", 0.70))
        print("%-6s %6s %9s %7s %12s %6s" % ("HIGH", "highs", "precision", "recall", "review_rate", "wrong"))
        for s in sweep(ev["results"]):
            print("%-6.2f %6d %9.4f %7.4f %12.4f %6d" % (
                s["high"], s["highs"], s["precision"], s["recall"], s["review_rate"], s["wrong_accepts"]))
    if args.strict and (ev["precision"] < PRECISION_FLOOR or ev["wrong_accepts"]):
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
