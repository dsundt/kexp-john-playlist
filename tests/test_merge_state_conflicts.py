"""Offline tests: real git repos with genuine concurrent edits to state files."""
import csv
import io
import json
import os
import re
import subprocess
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))
import merge_state_conflicts as msc  # noqa: E402


def git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout


def write(repo, rel, text):
    p = os.path.join(repo, rel)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w", encoding="utf-8") as f:
        f.write(text)


def read(repo, rel):
    with open(os.path.join(repo, rel), encoding="utf-8") as f:
        return f.read()


def commit_all(repo, msg):
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", msg)


@pytest.fixture
def repos(tmp_path, monkeypatch):
    for k, v in {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
                 "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com",
                 "GIT_CONFIG_GLOBAL": os.devnull, "GIT_EDITOR": "true"}.items():
        monkeypatch.setenv(k, v)
    origin = str(tmp_path / "origin.git")
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", origin], check=True)
    seed = str(tmp_path / "seed")
    subprocess.run(["git", "clone", "-q", origin, seed], check=True, capture_output=True)
    git(seed, "checkout", "-q", "-b", "main")
    write(seed, "data/release_dates.json", json.dumps({"a": {"date": "2020"}, "shared": 1}, indent=2))
    write(seed, "data/ledger.jsonl", '{"id": 0}\n')
    write(seed, "data/not_found.csv", "artist,title\nbase,song\n")
    write(seed, "docs/feed.xml", "<rss>base</rss>\n")
    commit_all(seed, "base")
    git(seed, "push", "-q", "origin", "main")
    run, other = str(tmp_path / "run"), str(tmp_path / "other")
    for d in (run, other):
        subprocess.run(["git", "clone", "-q", origin, d], check=True, capture_output=True)
    return run, other


def concurrent_edits(run, other):
    # upstream (another scheduled run) pushes first
    write(other, "data/release_dates.json", json.dumps(
        {"a": {"date": "2020"}, "shared": 2, "up_only": {"date": "2021"}, "l": [1, 2]}, indent=2))
    write(other, "data/ledger.jsonl", '{"id": 0}\n{"id": "up"}\n')
    write(other, "data/not_found.csv", "artist,title\nbase,song\nup,upsong\n")
    write(other, "docs/feed.xml", "<rss>upstream</rss>\n")
    commit_all(other, "upstream")
    git(other, "push", "-q", "origin", "main")
    # the long run edits the same files from the old base
    write(run, "data/release_dates.json", json.dumps(
        {"a": {"date": "2020"}, "shared": 3, "run_only": {"date": "2022"}, "l": [2, 3]}, indent=2))
    write(run, "data/ledger.jsonl", '{"id": 0}\n{"id": "run"}\n')
    write(run, "data/not_found.csv", "artist,title\nbase,song\nrun,runsong\n")
    write(run, "docs/feed.xml", "<rss>run</rss>\n")
    commit_all(run, "run state")


def test_plain_pull_rebase_really_conflicts(repos):
    run, other = repos
    concurrent_edits(run, other)
    r = subprocess.run(["git", "pull", "--rebase", "origin", "main"], cwd=run, capture_output=True, text=True)
    assert r.returncode != 0 and "CONFLICT" in r.stdout + r.stderr


def test_push_resolves_conflicts_and_loses_nothing(repos, monkeypatch):
    run, other = repos
    concurrent_edits(run, other)
    monkeypatch.chdir(run)
    assert msc.push_with_merge("main", sleep=lambda n: None)

    # verify what origin received, from a fresh clone
    git(other, "pull", "-q", "origin", "main")
    for repo in (run, other):
        d = json.loads(read(repo, "data/release_dates.json"))
        assert d["up_only"] == {"date": "2021"} and d["run_only"] == {"date": "2022"}
        assert d["shared"] == 3                      # run's own scalar wins
        assert d["l"] == [1, 2, 3]                   # unique concat, order kept
        assert d["a"] == {"date": "2020"}
        assert read(repo, "data/ledger.jsonl").splitlines() == ['{"id": 0}', '{"id": "up"}', '{"id": "run"}']
        rows = list(csv.reader(io.StringIO(read(repo, "data/not_found.csv"))))
        assert rows == [["artist", "title"], ["base", "song"], ["up", "upsong"], ["run", "runsong"]]
        assert read(repo, "docs/feed.xml") == "<rss>run</rss>\n"
        for f in ("data/release_dates.json", "data/ledger.jsonl", "data/not_found.csv", "docs/feed.xml"):
            assert not re.search(r"^(<<<<<<<|=======|>>>>>>>)", read(repo, f), re.M)
    assert git(run, "status", "--porcelain") == ""


def test_unparseable_json_falls_back_to_upstream_loudly(repos, monkeypatch, capsys):
    run, other = repos
    write(other, "data/release_dates.json", '{"up": 1}')
    commit_all(other, "up")
    git(other, "push", "-q", "origin", "main")
    write(run, "data/release_dates.json", '{"run": ')  # truncated
    commit_all(run, "run")
    monkeypatch.chdir(run)
    assert msc.push_with_merge("main", sleep=lambda n: None)
    assert json.loads(read(run, "data/release_dates.json")) == {"up": 1}
    assert "FALLING BACK TO UPSTREAM" in capsys.readouterr().err


def test_merge_json_rules():
    assert msc.merge_json({"a": {"x": 1, "y": 1}}, {"a": {"x": 2, "z": 3}}) == {"a": {"x": 2, "y": 1, "z": 3}}
    assert msc.merge_json([{"k": 1}, 2], [2, {"k": 1}, 3]) == [{"k": 1}, 2, 3]


def test_workflow_still_wired_and_parses():
    text = read(ROOT, ".github/workflows/kexp.yml")
    assert "scripts/merge_state_conflicts.py push" in text
    try:
        import yaml
    except ImportError:
        yaml = None
    if yaml:
        assert "jobs" in yaml.safe_load(text)
    assert "\t" not in text


def _push(run, monkeypatch):
    monkeypatch.chdir(run)
    assert msc.push_with_merge("main", sleep=lambda n: None)


def test_three_way_keeps_upstream_correction_of_untouched_key(repos, monkeypatch):
    run, other = repos
    # compact one-line JSON (like the real cache) so git reports a real conflict
    write(other, "data/release_dates.json", json.dumps({"a": {"date": "1999"}, "shared": 1}))
    commit_all(other, "fix a")
    git(other, "push", "-q", "origin", "main")
    write(run, "data/release_dates.json", json.dumps(
        {"a": {"date": "2020"}, "shared": 1, "new": {"date": "2023"}}))
    commit_all(run, "add new")
    _push(run, monkeypatch)
    d = json.loads(read(run, "data/release_dates.json"))
    assert d == {"a": {"date": "1999"}, "shared": 1, "new": {"date": "2023"}}


def test_three_way_deletions_and_both_changed(repos, monkeypatch):
    run, other = repos
    write(other, "data/release_dates.json", json.dumps({"a": {"date": "2020"}, "shared": 5}, indent=2))
    commit_all(other, "up: change shared, keep a")
    git(other, "push", "-q", "origin", "main")
    write(run, "data/release_dates.json", json.dumps({"shared": 7}, indent=2))
    commit_all(run, "run")
    _push(run, monkeypatch)
    assert json.loads(read(run, "data/release_dates.json")) == {"shared": 7}


def test_three_way_run_deletion_does_not_override_upstream_change(repos, monkeypatch):
    run, other = repos
    write(other, "data/release_dates.json", json.dumps({"a": {"date": "1999"}, "shared": 1}))
    commit_all(other, "up")
    git(other, "push", "-q", "origin", "main")
    write(run, "data/release_dates.json", json.dumps({"shared": 2}))
    commit_all(run, "run drops a")
    _push(run, monkeypatch)
    assert json.loads(read(run, "data/release_dates.json")) == {"a": {"date": "1999"}, "shared": 2}


def test_csv_multiline_records_not_split(repos, monkeypatch):
    run, other = repos

    def rows(*extra):
        buf = io.StringIO()
        csv.writer(buf, lineterminator="\n").writerows([["artist", "title"], ["base", "song"], *extra])
        return buf.getvalue()
    write(other, "data/not_found.csv", rows(["First\nLive", "not_found"]))
    commit_all(other, "up")
    git(other, "push", "-q", "origin", "main")
    write(run, "data/not_found.csv", rows(["Second\nLive", "not_found"]))
    commit_all(run, "run")
    _push(run, monkeypatch)
    got = list(csv.reader(io.StringIO(read(run, "data/not_found.csv"), newline="")))
    assert got == [["artist", "title"], ["base", "song"],
                   ["First\nLive", "not_found"], ["Second\nLive", "not_found"]]


def test_modify_delete_keeps_upstream_pending_additions(repos, monkeypatch):
    run, other = repos
    A, B = {"id": "A"}, {"id": "B"}
    write(other, "data/pending_outputs.json", json.dumps([A]))
    commit_all(other, "pending A")
    git(other, "push", "-q", "origin", "main")
    git(run, "pull", "-q", "origin", "main")
    write(other, "data/pending_outputs.json", json.dumps([A, B]))
    commit_all(other, "pending B")
    git(other, "push", "-q", "origin", "main")
    git(run, "rm", "-q", "data/pending_outputs.json")
    commit_all(run, "run completes A")
    _push(run, monkeypatch)
    assert B in json.loads(read(run, "data/pending_outputs.json"))


def test_modify_delete_still_deletes_when_upstream_unchanged(repos, monkeypatch):
    run, other = repos
    write(run, "data/pending_outputs.json", "[1]")
    commit_all(run, "pend")
    git(run, "push", "-q", "origin", "main")
    git(other, "pull", "-q", "origin", "main")
    write(other, "docs/feed.xml", "<rss>up</rss>\n")
    commit_all(other, "unrelated")
    git(other, "push", "-q", "origin", "main")
    git(run, "rm", "-q", "data/pending_outputs.json")
    commit_all(run, "done")
    _push(run, monkeypatch)
    assert not os.path.exists(os.path.join(run, "data/pending_outputs.json"))


def test_release_dates_same_track_keeps_one_complete_record():
    def doc(tracks):
        return json.dumps({"version": 2, "tracks": tracks, "artists": {}})
    base = doc({"t1": {"date": "2000", "precision": "year", "retry": 1},
                "t2": {"date": "1990", "precision": "year"},
                "t3": {"date": "1980", "precision": "year"}})
    up = doc({"t1": {"date": "2000-01-02", "precision": "day"},
              "t2": {"date": "1990-05-05", "precision": "day"},
              "t3": {"date": "1980", "precision": "year"}})
    mine = doc({"t1": {"date": "1999", "precision": "year"},
                "t2": {"date": "1990", "precision": "year"},
                "t3": {"date": "1981", "precision": "year"}})
    out = json.loads(msc.merge_text("data/release_dates.json", up, mine, base))
    assert out["tracks"]["t1"] == {"date": "1999", "precision": "year"}
    assert out["tracks"]["t2"] == {"date": "1990-05-05", "precision": "day"}
    assert out["tracks"]["t3"] == {"date": "1981", "precision": "year"}
