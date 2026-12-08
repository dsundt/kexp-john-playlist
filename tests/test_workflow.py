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


def test_dry_run_dispatch_still_stages_only_the_recovery_plan():
    block = _steps()["Commit & push if changed (existence-aware)"]
    dry, live = block.split("else", 1)
    assert 'DISPATCH_DRY_RUN}" = "1"' in dry
    assert re.findall(r"git add ([^\s;]+)", dry) == ["data/recovery_plan.json"]
    assert "data/seen.json" in live


def test_pending_output_journal_is_persisted_including_deletion():
    block = _steps()["Commit & push if changed (existence-aware)"]
    assert "git add -A -- data/pending_outputs.json" in block
    assert "data/pending_outputs.json" in _steps()["Upload artifacts (feed & data snapshot)"]
