#!/usr/bin/env python3
"""Resolve git rebase conflicts in the state files by semantic union (stdlib only).

Scheduled runs push the same data files concurrently, so ``git pull --rebase``
can stop with conflicts. During a rebase, index stage 2 is upstream ("ours" in
git's inverted rebase terms) and stage 3 is this run's own commit. Rules:

* ``*.json``: dicts merge recursively; for the same scalar key the run's own
  version wins; lists concatenate with unique items, order preserved.
* ``*.jsonl`` / ``*.csv``: union of lines, upstream first, exact duplicates
  dropped (so a CSV header survives once).
* everything else (e.g. docs/feed.xml): the run's own version.
* unparseable file: fall back to upstream, logged loudly. Never leaves markers.

Usage:
    merge_state_conflicts.py resolve          # resolve current conflicts, then continue the rebase
    merge_state_conflicts.py push BRANCH      # pull --rebase / resolve / push, up to 3 attempts
"""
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


def merge_json(upstream, mine):
    if isinstance(upstream, dict) and isinstance(mine, dict):
        out = dict(upstream)
        for k, v in mine.items():
            out[k] = merge_json(upstream[k], v) if k in upstream else v
        return out
    if isinstance(upstream, list) and isinstance(mine, list):
        out, seen = [], set()
        for item in upstream + mine:
            k = _key(item)
            if k not in seen:
                seen.add(k)
                out.append(item)
        return out
    return mine


def merge_lines(upstream, mine):
    out, seen = [], set()
    for line in upstream.splitlines() + mine.splitlines():
        if line not in seen:
            seen.add(line)
            out.append(line)
    return "\n".join(out) + "\n" if out else ""


def merge_text(path, upstream, mine):
    """Return merged text for `path` (both sides present)."""
    lower = path.lower()
    if lower.endswith(".json"):
        try:
            merged = merge_json(json.loads(upstream), json.loads(mine))
        except ValueError as e:
            log(f"ERROR: cannot parse {path} ({e}); FALLING BACK TO UPSTREAM version")
            return upstream
        return json.dumps(merged, indent=2, ensure_ascii=False) + "\n"
    if lower.endswith((".jsonl", ".csv")):
        return merge_lines(upstream, mine)
    return mine


# ---- repo operations --------------------------------------------------------

def conflicted_files():
    out = git("diff", "--name-only", "--diff-filter=U", "-z").stdout.decode("utf-8")
    return [p for p in out.split("\0") if p]


def resolve_file(path):
    up, mine = stage(path, 2), stage(path, 3)
    if mine is None and up is None:
        git("rm", "--quiet", "--cached", "--", path, check=False)
        return
    if mine is None:      # this run deleted it
        log(f"{path}: deleted by this run; removing")
        git("rm", "--quiet", "-f", "--", path, check=False)
        return
    if up is None:        # upstream deleted it, this run changed it: keep ours
        text = mine
    else:
        try:
            text = merge_text(path, up, mine)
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
