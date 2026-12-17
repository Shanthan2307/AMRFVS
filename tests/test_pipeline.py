"""End-to-end test of the pipeline with a scripted AI and the REAL Lean compiler.

Uses a core-Lean workspace (no Mathlib download needed). Skipped if Lean is not installed.
"""
import json
import re
import subprocess
import sys

import pytest

from amrfvs import guard_core, prompts
from amrfvs.config import Settings
from amrfvs.lean import LeanWorkspace, lean_available
from amrfvs.pipeline import Pipeline
from amrfvs.providers import ScriptedLLM

pytestmark = pytest.mark.skipif(not lean_available(), reason="Lean is not installed")

PAPER = r"""\title{A Tiny Paper on Doubling}
\begin{definition} For a natural number $n$ let $d(n) = 2n$. \end{definition}
\begin{lemma} For all $n$, $d(n) = n + n$. \end{lemma}
\begin{proof} $2n = n + n$. \end{proof}
\begin{theorem} For all $n$, $n + 0 = n$. \end{theorem}
\begin{theorem} For all $n$, $d(n) \ge n$. \end{theorem}
"""

EXTRACT = {
    "title": "A Tiny Paper on Doubling",
    "items": [
        {"id": "def-1", "kind": "definition", "label": "Definition 1", "statement": "d(n) = 2n", "proof": "", "depends_on": []},
        {"id": "lem-2", "kind": "lemma", "label": "Lemma 2", "statement": "d(n) = n + n", "proof": "2n = n + n", "depends_on": ["def-1"]},
        {"id": "thm-3", "kind": "theorem", "label": "Theorem 3", "statement": "n + 0 = n", "proof": "", "depends_on": []},
        {"id": "thm-4", "kind": "theorem", "label": "Theorem 4", "statement": "d(n) >= n", "proof": "", "depends_on": ["def-1"]},
    ],
}

# First formalization has a typo (`m` is unbound): with autoImplicit off, Lean must reject it.
FORMAL_BAD = """<preamble>
</preamble>
<lean>
-- @item def-1
def d (n : Nat) : Nat := 2 * n
-- @item lem-2
theorem lem_2 (n : Nat) : d n = n + m := by sorry
-- @item thm-3
theorem thm_3 (n : Nat) : n + 0 = n := by sorry
-- @item thm-4
theorem thm_4 (n : Nat) : d n ≥ n := by sorry
</lean>
<notes>d is modelled on Nat.</notes>"""

FORMAL_GOOD = FORMAL_BAD.replace("n + m", "n + n")


def responder(system: str, prompt: str) -> str:
    if system == prompts.SYSTEM_EXTRACT:
        return "```json\n" + json.dumps(EXTRACT) + "\n```"
    if system == prompts.SYSTEM_FORMALIZE:
        return FORMAL_GOOD if "does not compile" in prompt else FORMAL_BAD
    if system == prompts.SYSTEM_FIDELITY:
        return '```json\n[{"id":"lem-2","back_translation":"d n = n + n","verdict":"faithful","issues":""},' \
               '{"id":"thm-3","back_translation":"n+0=n","verdict":"faithful","issues":""},' \
               '{"id":"thm-4","back_translation":"d n >= n","verdict":"suspect","issues":"check domain"}]\n```'
    if system == prompts.SYSTEM_DIAGNOSE:
        return '```json\n{"category":"proof_search","summary":"Gave up.","details":"The AI kept trying sorry."}\n```'
    if system == prompts.SYSTEM_PROVER:
        target = re.search(r"<statement>\n(theorem \w+)", prompt).group(1)
        attempt = prompt.count("<last_proof>")  # 0 on the first attempt
        if target == "theorem lem_2":
            if "Attempt" not in prompt:
                return "<plan>rfl</plan><helpers></helpers><proof>\nexact rfl\n</proof>"
            return ("<reflection>d must be unfolded first</reflection><plan>unfold</plan>"
                    "<helpers>\ntheorem lem_2_aux (n : Nat) : 2 * n = n + n := by omega\n</helpers>"
                    "<proof>\nunfold d\nexact lem_2_aux n\n</proof>")
        if target == "theorem thm_3":
            return "<plan>simp</plan><helpers></helpers><proof>\nby simp\n</proof>"
        if target == "theorem thm_4":
            # tries to cheat, then gives a wrong proof
            if "Attempt" not in prompt:
                return "<helpers></helpers><proof>\nsorry\n</proof>"
            return "<reflection>no sorry</reflection><helpers></helpers><proof>\nexact Nat.le_refl n\n</proof>"
    raise AssertionError(f"unexpected prompt for {system[:40]}")


@pytest.fixture
def pipeline(tmp_path):
    s = Settings(
        workspace=str(tmp_path / "ws"), use_mathlib=False, lean_mode="local", auto_push=False,
        notify_desktop=False, max_proof_attempts=3, max_statement_attempts=3,
    )
    ws = LeanWorkspace(s.workspace_path, use_mathlib=False)
    ws.scaffold()
    events = []
    llm = ScriptedLLM(responder)
    pipe = Pipeline(s, llm, workspace=ws, on_event=lambda st, m: events.append(m))
    return pipe, ws, llm, events


def test_end_to_end(pipeline):
    pipe, ws, llm, events = pipeline
    st = pipe.create(paper_text=PAPER)
    assert st.id == "ATinyPaperOnDoubling"

    st = pipe.run(st)
    assert st.stage == "awaiting_approval", st.error
    # the typo was caught by Lean and repaired
    assert st.item("lem-2").lean_code == "theorem lem_2 (n : Nat) : d n = n + n"
    assert st.item("thm-4").fidelity == "suspect"

    st = pipe.approve(st)
    st = pipe.run(st)
    assert st.stage == "done", st.error

    lem2, thm3, thm4 = st.item("lem-2"), st.item("thm-3"), st.item("thm-4")
    assert lem2.status == "verified" and lem2.attempts == 2 and lem2.reflections
    assert thm3.status == "verified" and thm3.attempts == 1
    assert thm4.status == "failed" and thm4.attempts == 3
    assert "Rejected by the AMRFVS guard" in thm4.history[0]["errors"]
    assert thm4.failure_category == "proof_search"
    assert st.outcome == "partial"

    # published artifacts
    lean_file = ws.paper_file(st.id).read_text()
    assert "theorem lem_2 (n : Nat) : d n = n + n := by" in lean_file
    assert "-- AMRFVS: Theorem 4 is not proved yet." in lean_file
    lock = json.loads(ws.lock_path.read_text())
    assert {x["id"] for x in lock["papers"][st.id]["statements"]} == {"def-1", "lem-2", "thm-3", "thm-4"}
    report = (ws.reports_dir / f"{st.id}.md").read_text()
    assert "2 of 3 results fully verified" in report

    # the CI steps, run exactly as GitHub would run them: build, then guard
    build = subprocess.run(["lake", "build"], cwd=ws.root, capture_output=True, text=True)
    assert build.returncode == 0, build.stdout + build.stderr
    proc = subprocess.run([sys.executable, "scripts/amrfvs_guard.py", "--ci"], cwd=ws.root, capture_output=True, text=True)
    results = {json.loads(l[len(guard_core.RESULT_PREFIX):])["id"]: json.loads(l[len(guard_core.RESULT_PREFIX):])["status"]
               for l in proc.stdout.splitlines() if l.startswith(guard_core.RESULT_PREFIX)}
    assert results == {"lem-2": "verified", "thm-3": "verified", "thm-4": "unproven"}, proc.stdout + proc.stderr
    assert proc.returncode == 1  # not everything is proved, so CI must be red


def test_guard_detects_tampered_statement(pipeline):
    pipe, ws, llm, events = pipeline
    st = pipe.run(pipe.create(paper_text=PAPER))
    st = pipe.run(pipe.approve(st))
    f = ws.paper_file(st.id)
    # someone (or some AI) weakens a locked statement
    f.write_text(f.read_text().replace("theorem thm_3 (n : Nat) : n + 0 = n", "theorem thm_3 (n : Nat) : n = n"))
    subprocess.run(["lake", "build"], cwd=ws.root, capture_output=True, text=True)
    proc = subprocess.run([sys.executable, "scripts/amrfvs_guard.py", "--ci"], cwd=ws.root, capture_output=True, text=True)
    assert "locked statement of `thm-3` was changed" in proc.stdout
    assert proc.returncode == 1


def test_check_lean_tool_refuses_code_execution(tmp_path, monkeypatch):
    import asyncio

    from amrfvs import config as cfg
    from amrfvs import mcp_server

    s = Settings(workspace=str(tmp_path / "ws"), use_mathlib=False)
    LeanWorkspace(s.workspace_path, use_mathlib=False).scaffold()
    cfg.save_settings(s)
    bad = asyncio.run(mcp_server.check_lean('#eval IO.println "pwned"'))
    assert bad["ok"] is False and bad["refused"]
    good = asyncio.run(mcp_server.check_lean("theorem t : 2 + 2 = 4 := by decide\n#print axioms t"))
    assert good["ok"] is True and good["axioms"] == {"t": []}
    err = asyncio.run(mcp_server.check_lean("theorem t : 2 + 2 = 5 := by decide"))
    assert err["ok"] is False and err["errors"]
