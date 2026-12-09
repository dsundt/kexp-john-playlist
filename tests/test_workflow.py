"""Guards on .github/workflows/kexp.yml state persistence (no YAML dependency)."""
import os
import re

WORKFLOW = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        ".github", "workflows", "kexp.yml")


def _steps():
    text = open(WORKFLOW, encoding="utf-8").read()
    blocks = re.split(r"\n      - name: ", text)
    return {b.split("\n", 1)[0].strip(): b for b in blocks[1:]}


def _if(block):
    m = re.search(r"^        if: (.+)$", block, re.M)
    return m.group(1).strip() if m else None


def test_state_is_committed_and_uploaded_after_a_failed_run():
    steps = _steps()
    # A failed / timed-out run has already checkpointed completed work
    # (seen keys, ledger, recover_done flags); it must not be discarded.
    for name in ("Commit & push if changed (existence-aware)",
                 "Upload artifacts (feed & data snapshot)"):
        assert "always()" in (_if(steps[name]) or ""), name


def test_dry_run_dispatch_stages_only_the_recovery_and_retry_plans():
    block = _steps()["Commit & push if changed (existence-aware)"]
    dry, live = block.split("else", 1)
    assert 'DISPATCH_DRY_RUN}" = "1"' in dry
    assert re.findall(r"git add ([^\s;]+)", dry) == [
        "data/recovery_plan.json", "data/retry_plan.json"]
    assert "data/seen.json" in live


def _text():
    return open(WORKFLOW, encoding="utf-8").read()


STATE_FILES = ("data/near_misses.csv", "data/retry_plan.json", "data/retry_queue.json",
               "data/match_overrides.json", "data/mb_match_cache.json")


def test_mode_options_are_live_sweep_recover_retry():
    m = re.search(r"^        options: \[([^\]]*)\]", _text(), re.M)
    assert m
    assert [o.strip() for o in m.group(1).split(",")] == ["live", "sweep", "recover", "retry"]
    assert "retry-misses" not in _text()


def test_retry_inputs_and_env_are_wired():
    text = _text()
    run = _steps()["Run script"]
    assert re.search(r"^      retry_max:\n(?:        .*\n)*?        default: \"40\"", text, re.M)
    assert "RETRY_MAX: ${{ inputs.retry_max || '40' }}" in run
    assert "RETRY_NOT_FOUND" not in text
    assert re.search(r'^          MB_ASSIST: "1"', run, re.M)
    assert "RUN_MODE: ${{ inputs.mode || 'live' }}" in run


def test_live_branch_stages_retry_and_match_state():
    block = _steps()["Commit & push if changed (existence-aware)"]
    live = block.split("else", 1)[1]
    for f in STATE_FILES:
        assert f in live, f


def test_artifacts_include_retry_and_match_state():
    up = _steps()["Upload artifacts (feed & data snapshot)"]
    for f in STATE_FILES:
        assert re.search(rf"^            {re.escape(f)}$", up, re.M), f


def test_dry_run_defaults_true_and_concurrency_and_timeout_unchanged():
    text = _text()
    assert re.search(r"^      dry_run:\n(?:        .*\n)*?        default: true", text, re.M)
    assert re.search(r"^concurrency:\n  group: kexp-feed\n  cancel-in-progress: false$",
                     text, re.M)
    assert re.search(r"^    timeout-minutes: 60$", text, re.M)


def test_pending_output_journal_is_persisted_including_deletion():
    block = _steps()["Commit & push if changed (existence-aware)"]
    assert "git add -A -- data/pending_outputs.json" in block
    assert "data/pending_outputs.json" in _steps()["Upload artifacts (feed & data snapshot)"]
