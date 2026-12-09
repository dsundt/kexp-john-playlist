#!/usr/bin/env python3
"""Resolve git rebase conflicts in the state files by semantic union (stdlib only).

Scheduled runs push the same data files concurrently, so ``git pull --rebase``
can stop with conflicts. During a rebase, index stage 2 is upstream ("ours" in
git's inverted rebase terms) and stage 3 is this run's own commit. Rules:

* ``*.json``: true 3-way merge against the rebase merge base (stage 1): a key
  changed only upstream keeps upstream's value, only by the run keeps the
  run's, by both the run's wins (dicts recurse, lists union uniquely).
  Deletions apply only if the other side did not change the key.
* ``*.jsonl``: union of lines, upstream first, duplicates dropped.
* ``*.csv``: union of complete CSV records (header once; multiline fields safe).
* modify/delete (run deleted, upstream modified): upstream's file is kept.
* everything else (e.g. docs/feed.xml): the run's own version.
* unparseable file: fall back to upstream, logged loudly. Never leaves markers.

Usage:
    merge_state_conflicts.py resolve          # resolve current conflicts, then continue the rebase
    merge_state_conflicts.py push BRANCH      # pull --rebase / resolve / push, up to 3 attempts
"""
import csv
import io
import json
import os
import subprocess
import sys
import time


def log(msg):
    print(f"[merge_state_conflicts] {msg}", file=sys.stderr, flush=True)


def git(*args, check=True, env=None):
    return subprocess.run(["git", *args], check=check, capture_output=True, env=env)


def stage(path, n):
    """Content of `path` at index stage n, or None if that stage is absent."""
    r = git("show", f":{n}:{path}", check=False)
    return r.stdout.decode("utf-8") if r.returncode == 0 else None


# ---- merge primitives -------------------------------------------------------

def _key(item):
    return json.dumps(item, sort_keys=True)


_MISSING = object()


def _union_lists(upstream, mine):
    out, seen = [], set()
    for item in upstream + mine:
        k = _key(item)
        if k not in seen:
            seen.add(k)
            out.append(item)
    return out


def merge3(base, upstream, mine, atomic_depth=None, _d=0):
    """Three-way merge of parsed JSON values; any argument may be _MISSING.

    Changed only upstream -> upstream; only the run -> the run; both ->
    containers merge recursively (lists: unique union), scalars: the run wins,
    except that a run-side deletion does not override an upstream change.
    """
    if upstream == mine:
        return upstream
    if base == mine:
        return upstream
    if base == upstream:
        return mine
    if upstream is _MISSING:
        return mine
    if mine is _MISSING:
        return upstream
    if (atomic_depth is not None and _d >= atomic_depth
            and isinstance(upstream, dict) and isinstance(mine, dict)):
        return mine  # both changed the same record: keep one complete record
    if isinstance(upstream, dict) and isinstance(mine, dict):
        b = base if isinstance(base, dict) else {}
        out = {}
        for k in list(upstream) + [k for k in mine if k not in upstream]:
            v = merge3(b.get(k, _MISSING), upstream.get(k, _MISSING), mine.get(k, _MISSING), atomic_depth, _d + 1)
            if v is not _MISSING:
                out[k] = v
        return out
    if isinstance(upstream, list) and isinstance(mine, list):
        return _union_lists(upstream, mine)
    return mine


def merge_json(upstream, mine, base=_MISSING, atomic_depth=None):
    return merge3(base, upstream, mine, atomic_depth)


def merge_csv(upstream, mine):
    """Union of complete CSV records (quoted multiline fields stay intact)."""
    out, seen = [], set()
    for text in (upstream, mine):
        for row in csv.reader(io.StringIO(text, newline="")):
            k = tuple(row)
            if k not in seen:
                seen.add(k)
                out.append(row)
    buf = io.StringIO(newline="")
    eol = "\r\n" if "\r\n" in upstream else "\n"
    csv.writer(buf, lineterminator=eol).writerows(out)
    return buf.getvalue()


def merge_lines(upstream, mine):
    out, seen = [], set()
    for line in upstream.splitlines() + mine.splitlines():
        if line not in seen:
            seen.add(line)
            out.append(line)
    return "\n".join(out) + "\n" if out else ""


def merge_text(path, upstream, mine, base=None):
    """Return merged text for `path` (both sides present)."""
    lower = path.lower()
    if lower.endswith(".json"):
        try:
            try:
                b = json.loads(base) if base is not None else _MISSING
            except ValueError:
                b = _MISSING
            merged = merge_json(json.loads(upstream), json.loads(mine), b,
                               atomic_depth=2 if os.path.basename(lower) == "release_dates.json" else None)
        except ValueError as e:
            log(f"ERROR: cannot parse {path} ({e}); FALLING BACK TO UPSTREAM version")
            return upstream
        return json.dumps(merged, indent=2, ensure_ascii=False) + "\n"
    if lower.endswith(".csv"):
        return merge_csv(upstream, mine)
    if lower.endswith(".jsonl"):
        return merge_lines(upstream, mine)
    return mine


# ---- repo operations --------------------------------------------------------

def conflicted_files():
    out = git("diff", "--name-only", "--diff-filter=U", "-z").stdout.decode("utf-8")
    return [p for p in out.split("\0") if p]


def resolve_file(path):
    base, up, mine = stage(path, 1), stage(path, 2), stage(path, 3)
    if mine is None and up is None:
        git("rm", "--quiet", "--cached", "--", path, check=False)
        return
    if mine is None:      # this run deleted it
        if up is not None and up != base:
            # modify/delete: upstream added data the run never reconciled; keep it
            log(f"{path}: deleted by this run but modified upstream; keeping upstream")
            with open(path, "w", encoding="utf-8", newline="") as f:
                f.write(up)
            git("add", "--", path)
            return
        log(f"{path}: deleted by this run; removing")
        git("rm", "--quiet", "-f", "--", path, check=False)
        return
    if up is None:        # upstream deleted it, this run changed it: keep ours
        text = mine
    else:
        try:
            text = merge_text(path, up, mine, base)
        except Exception as e:  # never abort silently
            log(f"ERROR: merging {path} failed ({e!r}); FALLING BACK TO UPSTREAM version")
            text = up
    with open(path, "w", encoding="utf-8", newline="") as f:
        f.write(text)
    git("add", "--", path)
    log(f"{path}: resolved by union")


def resolve_and_continue():
    """Resolve conflicts until the rebase finishes. Returns True on success."""
    env = dict(os.environ, GIT_EDITOR="true")
    for _ in range(100):
        files = conflicted_files()
        for p in files:
            resolve_file(p)
        r = git("rebase", "--continue", check=False, env=env)
        sys.stderr.write(r.stdout.decode() + r.stderr.decode())
        if r.returncode == 0:
            return True
        if not files and not conflicted_files():
            return False
    return False


def rebase_in_progress():
    gd = git("rev-parse", "--git-dir").stdout.decode().strip()
    return any(os.path.isdir(os.path.join(gd, d)) for d in ("rebase-merge", "rebase-apply"))


def push_with_merge(branch, attempts=3, sleep=lambda n: time.sleep(n * 10)):
    for attempt in range(1, attempts + 1):
        git("fetch", "origin", branch, check=False)
        r = git("pull", "--rebase", "--autostash", "origin", branch, check=False)
        sys.stderr.write(r.stdout.decode() + r.stderr.decode())
        ok = r.returncode == 0
        if not ok and rebase_in_progress():
            log(f"attempt {attempt}: rebase conflict; resolving by semantic union")
            ok = resolve_and_continue()
        if ok:
            p = git("push", "origin", f"HEAD:{branch}", check=False)
            sys.stderr.write(p.stdout.decode() + p.stderr.decode())
            if p.returncode == 0:
                log(f"Pushed on attempt {attempt}.")
                return True
        log(f"Push attempt {attempt} failed.")
        if rebase_in_progress():
            git("rebase", "--abort", check=False)
        if attempt < attempts:
            sleep(attempt)
    log(f"Failed to push after {attempts} attempts.")
    return False


def main(argv):
    if len(argv) >= 2 and argv[1] == "resolve":
        return 0 if resolve_and_continue() else 1
    if len(argv) >= 3 and argv[1] == "push":
        return 0 if push_with_merge(argv[2]) else 1
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
