"""The GitHub CI repair loop, with a fake GitHub (no network) and lean_mode="ci".

CI fails on a wrong proof -> the CI error goes back to the AI -> it repairs the proof ->
AMRFVS pushes again -> CI passes -> the paper is verified, a report is written and an
issue is opened.
"""
import json
import re

import pytest

from amrfvs import github as ghmod
from amrfvs import prompts
from amrfvs.config import Settings
from amrfvs.lean import LeanWorkspace
from amrfvs.pipeline import Pipeline
from amrfvs.providers import ScriptedLLM

PAPER = "\\title{CI Loop Paper}\n\\begin{theorem} For all n, n + 0 = n. \\end{theorem}\n" + "x" * 60

EXTRACT = {"items": [{"id": "thm-1", "kind": "theorem", "label": "Theorem 1", "statement": "n+0=n", "proof": "", "depends_on": []}]}
FORMAL = "<preamble></preamble><lean>\n-- @item thm-1\ntheorem thm_1 (n : Nat) : n + 0 = n := by sorry\n</lean><notes></notes>"


def responder(system, prompt):
    if system == prompts.SYSTEM_EXTRACT:
        return "```json\n" + json.dumps(EXTRACT) + "\n```"
    if system == prompts.SYSTEM_FORMALIZE:
        return FORMAL
    if system == prompts.SYSTEM_FIDELITY:
        return '```json\n[{"id":"thm-1","back_translation":"n+0=n","verdict":"faithful","issues":""}]\n```'
    if system == prompts.SYSTEM_PROVER:
        if "GitHub CI:" in prompt:
            return "<reflection>CI says the lemma name is wrong</reflection><helpers></helpers><proof>\nsimp\n</proof>"
        return "<helpers></helpers><proof>\nexact Nat.add_zero_wrong n\n</proof>"
    raise AssertionError(system[:40])


class FakeGitHub:
    def __init__(self, ws):
        self.ws, self.runs, self.issues = ws, 0, []

    def wait_for_run(self, repo, sha, **kw):
        self.runs += 1
        code = self.ws.paper_file("CILoopPaper").read_text()
        ok = "Nat.add_zero_wrong" not in code
        return {"id": self.runs, "html_url": f"https://github.com/x/y/actions/runs/{self.runs}",
                "status": "completed", "conclusion": "success" if ok else "failure"}

    def failed_logs(self, repo, run_id):
        lines = self.ws.paper_file("CILoopPaper").read_text().splitlines()
        n = next(i for i, l in enumerate(lines, 1) if "Nat.add_zero_wrong" in l)
        return (f"2026-12-16T10:00:00.0000000Z error: ./././AMRFVS/Papers/CILoopPaper.lean:{n}:8: "
                f"unknown constant 'Nat.add_zero_wrong'\n")

    def dispatch(self, *a):
        pass

    def create_issue(self, repo, title, body):
        self.issues.append(title)
        return "https://github.com/x/y/issues/1"


def test_ci_repair_loop(tmp_path, monkeypatch):
    monkeypatch.setattr(ghmod, "push", lambda *a, **k: None)
    s = Settings(workspace=str(tmp_path / "ws"), use_mathlib=False, lean_mode="ci", auto_push=True,
                 github_repo="x/y", notify_desktop=False, max_ci_rounds=3)
    ws = LeanWorkspace(s.workspace_path, use_mathlib=False)
    gh = FakeGitHub(ws)
    pipe = Pipeline(s, ScriptedLLM(responder), workspace=ws, gh=gh, gh_token="t")
    st = pipe.run(pipe.create(paper_text=PAPER), auto_approve=True)
    assert st.stage == "done", st.error
    assert gh.runs == 2 and st.ci_rounds == 1
    it = st.item("thm-1")
    assert it.status == "verified" and it.ci_status == "verified"
    assert any(h["source"] == "ci" for h in it.history)
    assert st.outcome == "verified" and st.approved_by == "auto"
    assert gh.issues and gh.issues[0].startswith("✅")
    assert "auto-approved" in (ws.reports_dir / "CILoopPaper.md").read_text()
    # the workspace is a git repo with the paper committed
    log = ghmod.git(["log", "--oneline"], ws.root).stdout
    assert "AMRFVS report" in log and "round 2" in log
