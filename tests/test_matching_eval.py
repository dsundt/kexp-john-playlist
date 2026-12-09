"""Gold-file schema checks and the offline precision gate for kexp.matching."""

import importlib.util
import json
import os

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
GOLD_PATH = os.path.join(ROOT, "tests", "fixtures", "matching_gold.json")


def _load_eval():
    spec = importlib.util.spec_from_file_location(
        "matching_eval", os.path.join(ROOT, "scripts", "matching_eval.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def gold():
    with open(GOLD_PATH, encoding="utf-8") as f:
        return json.load(f)


@pytest.fixture(scope="module")
def ev(gold):
    return _load_eval().evaluate(gold)


def test_gold_schema(gold):
    ids = [c["id"] for c in gold]
    assert len(ids) == len(set(ids))
    corpus = [c for c in gold if c["source"] == "corpus"]
    synthetic = [c for c in gold if c["source"] == "synthetic"]
    assert len(corpus) == 150
    assert len(synthetic) >= 30
    assert sorted(c["id"] for c in corpus) == ["corpus-%03d" % i for i in range(150)]
    assert all(c["id"].startswith("syn-") for c in synthetic)
    for c in gold:
        assert c["class"] in {"A", "B", "C", "D", "E", "neg", "pos"}, c["id"]
        assert c["label"] in {"match", "absent", "ambiguous"}, c["id"]
        assert c["artist"] and c["song"], c["id"]
        assert c["candidates"], c["id"]
        cand_ids = [t["id"] for t in c["candidates"]]
        assert len(cand_ids) == len(set(cand_ids)), c["id"]
        for t in c["candidates"]:
            assert t["uri"] == "spotify:track:" + t["id"]
            assert t["name"] and t["artists"] and t["album"]["release_date"]
        if c["label"] == "absent":
            assert c["expected_id"] is None, c["id"]
        else:
            assert c["expected_id"] in cand_ids, c["id"]
        if c["mb"] is not None:
            assert {"isrcs", "aliases", "length_ms", "first_release_date",
                    "recording_id", "requests"} <= set(c["mb"]), c["id"]


def test_gold_contains_required_cases(gold):
    by_id = {c["id"]: c for c in gold}
    for needed in ("syn-hotchip-beth", "syn-beck-bat", "syn-avery-julie", "syn-mattkim-delasoul",
                   "syn-joanjett-shadow", "syn-sakamoto-anger", "syn-mellencamp-alias",
                   "syn-isrc-translated", "syn-isrc-remix", "syn-duration-conflict",
                   "syn-predates-original"):
        assert needed in by_id
    labels = {}
    for c in gold:
        labels[c["label"]] = labels.get(c["label"], 0) + 1
    assert labels["match"] > 0 and labels["absent"] > 0 and labels["ambiguous"] > 0


def test_precision_and_no_wrong_accepts(ev):
    detail = [(r["id"], r["artist"], r["song"], r["track_id"], r["reason"])
              for r in ev["wrong_accept_cases"]]
    assert ev["wrong_accepts"] == 0, detail
    assert ev["precision"] >= 0.99, detail


def test_neg_cases_are_never_high(ev):
    bad = [(r["id"], r["track_id"]) for r in ev["results"]
           if r["class"] == "neg" and r["confidence"] == "high" and not r["correct"]]
    assert bad == []


def test_report_recall(ev, capsys):
    # Print it so a run shows where we stand.
    with capsys.disabled():
        print("\nmatching eval: precision=%.4f recall=%.4f review_rate=%.4f high=%d review=%d none=%d "
              "unverified_accepts=%d corpus_recall=%.4f synthetic_recall=%.4f"
              % (ev["precision"], ev["recall"], ev["review_rate"], ev["high"], ev["review"],
                 ev["none"], ev["unverified_accepts"], ev["corpus"]["recall"],
                 ev["synthetic"]["recall"]))
    # Floor set just under the measured 0.879 (HIGH=0.90): a matcher change that
    # loses recoveries must be a deliberate, re-calibrated decision.
    assert ev["recall"] >= 0.85
    assert ev["corpus"]["recall"] >= 0.80


def test_sweep_is_monotone_in_highs(ev):
    sweep = _load_eval().sweep(ev["results"])
    assert [round(s["high"], 2) for s in sweep][0] == 0.80
    assert [round(s["high"], 2) for s in sweep][-1] == 1.00
    highs = [s["highs"] for s in sweep]
    assert highs == sorted(highs, reverse=True)
