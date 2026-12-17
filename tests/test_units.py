import pytest
import json

from amrfvs import config as cfg
from amrfvs import guard_core as g
from amrfvs import prompts
from amrfvs.github import parse_ci_log
from amrfvs.ingest import guess_title, module_name


def test_strip_comments_and_scan():
    code = "theorem t : True := by\n  -- sorry here is only a comment\n  /- and /- nested sorry -/ -/\n  trivial\n"
    assert g.scan(code) == []
    assert g.scan("by sorry")
    assert g.scan("theorem x : 1 = 1 := by native_decide")
    assert g.scan("axiom cheat : False")
    assert g.scan("by\n  run_tac pure ()")
    # strings are scanned too (conservative: s!"{sorry}" would hide code inside a string)
    assert g.scan('def s := "sorry"')
    assert g.scan("by exact sorry_free_lemma") == []  # identifier containing 'sorry'
    assert g.scan("elab \"x\" : tactic => pure ()")
    assert g.scan("def f : IO Unit := IO.println \"hi\"")


def test_helper_rules():
    assert g.scan("instance : Inhabited Nat := ⟨0⟩", helpers=True)
    assert g.scan("open Real", helpers=True)
    assert g.scan("theorem foo_aux (n : Nat) : n = n := rfl", helpers=True) == []
    assert g.scan("instance : Inhabited Nat := ⟨0⟩") == []  # fine outside helpers


def test_axiom_classification():
    msgs = [
        {"severity": "information", "data": "'A.foo' depends on axioms: [propext, Classical.choice, Quot.sound]"},
        {"severity": "information", "data": "'A.bar' depends on axioms: [sorryAx]"},
        {"severity": "information", "data": "'A.baz' does not depend on any axioms"},
        {"severity": "information", "data": "'A.nd' depends on axioms: [A.nd._native.native_decide.ax_1_1]"},
    ]
    ax = g.parse_axioms(msgs)
    assert g.classify_axioms(ax["A.foo"]) == "verified"
    assert g.classify_axioms(ax["A.bar"]) == "unproven"
    assert g.classify_axioms(ax["A.baz"]) == "verified"
    assert g.classify_axioms(ax["A.nd"]) == "untrusted"


def test_parse_proof_answer_variants():
    a = prompts.parse_proof_answer("<reflection>used wrong lemma</reflection><plan>p</plan><helpers></helpers><proof>\n```lean\nby\n  simp\n  omega\n```\n</proof>")
    assert a.proof == "simp\nomega"
    assert a.reflection == "used wrong lemma"
    b = prompts.parse_proof_answer("Here:\n```lean\n  intro n\n  rfl\n```")
    assert b.proof == "intro n\nrfl"


def test_split_theorem():
    assert prompts.split_theorem("lemma foo (n : Nat) : n = n := by sorry") == "theorem foo (n : Nat) : n = n"
    assert prompts.split_theorem("theorem foo : True := by\n  sorry") == "theorem foo : True"
    assert prompts.split_theorem("theorem foo : True := by trivial") is None
    assert prompts.theorem_name("/-- doc -/\ntheorem thm_1 (x : Nat) : x = x") == "thm_1"


def test_parse_formalization():
    text = """<preamble>
open Nat
</preamble>
<lean>
-- @item def-1
def double (n : Nat) : Nat := 2 * n
-- @item thm-2 SKIP: needs measure theory
-- @item thm-3
theorem thm_3 (n : Nat) : n + 0 = n := by sorry
</lean>
<notes>none</notes>"""
    fa = prompts.parse_formalization(text)
    assert fa.preamble == "open Nat"
    assert [b[0] for b in fa.blocks] == ["def-1", "thm-2", "thm-3"]
    assert fa.blocks[1][1] == "needs measure theory"
    assert fa.blocks[2][2].startswith("theorem thm_3")


def test_parse_formalization_strips_file_structure():
    # Real model output seen with DeepSeek: a closing `end <namespace>` glued onto the last item.
    text = """<preamble>
open Finset
</preamble>
<lean>
import Mathlib
namespace AMRFVS.Paper
open Finset Real
-- @item thm-6
theorem thm_6 : ∀ n : ℕ, ∃ p > n, Nat.Prime p ∧ p % 4 = 3 := by sorry

end AMRFVS.Paper
</lean>"""
    fa = prompts.parse_formalization(text)
    assert fa.preamble == "open Finset\nopen Finset Real"  # `open` above the first item is kept
    code = fa.blocks[0][2]
    assert "end" not in code and "namespace" not in code
    assert prompts.split_theorem(code) == "theorem thm_6 : ∀ n : ℕ, ∃ p > n, Nat.Prime p ∧ p % 4 = 3"


def test_parse_ci_log():
    log = (
        "2026-12-16T10:00:00.0000000Z ✖ [5/6] Building AMRFVS.Papers.Foo\n"
        "2026-12-16T10:00:00.0000000Z error: ././././AMRFVS/Papers/Foo.lean:12:4: unknown identifier 'bar'\n"
        "2026-12-16T10:00:00.0000000Z   with more detail\n"
        "2026-12-16T10:00:00.0000000Z \n"
        '2026-12-16T10:00:01.0000000Z AMRFVS-RESULT {"paper": "Foo", "id": "thm-1", "decl": "AMRFVS.Foo.thm_1", "status": "verified", "axioms": []}\n'
        "2026-12-16T10:00:01.0000000Z AMRFVS-PROBLEM Foo: forbidden construct: x\n"
    )
    rep = parse_ci_log(log)
    assert rep.lean_errors[0]["file"] == "AMRFVS/Papers/Foo.lean"
    assert rep.lean_errors[0]["line"] == 12
    assert "more detail" in rep.lean_errors[0]["message"]
    assert rep.results[0]["status"] == "verified"
    assert rep.problems == ["Foo: forbidden construct: x"]


def test_titles():
    assert guess_title("\\title{On the {Riemann} Hypothesis}\n", "x") == "On the Riemann Hypothesis"
    assert module_name("On the Riemann Hypothesis") == "OnTheRiemannHypothesis"
    assert module_name("2-adic numbers") == "P2AdicNumbers"


def test_settings_and_secrets_roundtrip():
    s = cfg.Settings(provider="openai", model="gpt-5")
    cfg.set_setting(s, "max_proof_attempts", "9")
    cfg.set_setting(s, "auto_push", "no")
    cfg.save_settings(s)
    s2 = cfg.load_settings()
    assert s2.max_proof_attempts == 9 and s2.auto_push is False and s2.provider == "openai"
    where = cfg.set_secret(cfg.SECRET_AI, "sk-test")
    assert where.endswith("credentials.json")
    assert cfg.get_ai_key(s2) == ("sk-test", "stored")
    import os
    import stat

    mode = os.stat(cfg.config_dir() / "credentials.json").st_mode
    assert stat.S_IMODE(mode) == 0o600


def test_stalled_stream_fails_fast(monkeypatch):
    """A connection that goes quiet mid-answer (e.g. the laptop slept) must error, not hang."""
    import threading
    import time as _time
    from http.server import BaseHTTPRequestHandler, HTTPServer

    from amrfvs import providers as P

    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            b = (b'data: {"id":"x","object":"chat.completion.chunk","created":0,"model":"m",'
                 b'"choices":[{"index":0,"delta":{"content":"par"}}]}\n\n')
            self.wfile.write(b"%x\r\n%s\r\n" % (len(b), b))
            self.wfile.flush()
            _time.sleep(5)

        def log_message(self, *a):
            pass

    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    monkeypatch.setattr(P.OpenAICompatLLM, "STALL_SECONDS", 1.0)
    monkeypatch.setattr(P.OpenAICompatLLM, "ATTEMPTS", 2)
    monkeypatch.setattr(P.time, "sleep", lambda s: None)
    llm = P.OpenAICompatLLM("custom", "m", "k", f"http://127.0.0.1:{srv.server_port}/v1")
    t = _time.time()
    with pytest.raises(P.LLMError, match="failed after 2 attempts"):
        llm.complete("s", "p")
    assert _time.time() - t < 10
    srv.shutdown()


def test_output_limit_from_provider_error():
    from amrfvs.providers import _limit_from_error

    msg = ("Error code: 400 - The requested 'max_tokens' of 131072 exceeds the maximum allowed "
           "for this model, which is 32768. Please reduce 'max_tokens'.")
    assert _limit_from_error(Exception(msg), 131072) == 32768
    assert _limit_from_error(Exception("context length is 262144 tokens"), 32768) is None
    assert _limit_from_error(Exception("invalid model name 12345"), 32768) is None


def test_module_name_all_caps_title():
    assert module_name("APPELL'S HYPERGEOMETRIC SERIES OVER FINITE FIELDS") == \
        "AppellSHypergeometricSeriesOverFiniteFields"
    assert module_name("Elementary Sums: an AMRFVS Test") == "ElementarySumsAnAMRFVSTest"


def test_slice_proof_from_quoted_start():
    paper = r"""\begin{theorem}\label{t} $1+1=2$. \end{theorem}
\begin{proof}[Proof of Theorem \ref{t}] By   definition of
addition we have $1+1=2$.
\end{proof}
\begin{lemma} Next. \end{lemma}
**Lemma 3** In a markdown paper
Proof. Trivial, as shown above.
## Section 4
"""
    got = prompts.slice_proof(paper, r"\begin{proof}[Proof of Theorem \ref{t}] By definition of addition")
    assert got.startswith(r"\begin{proof}") and got.endswith(r"\end{proof}")
    md = prompts.slice_proof(paper, "Proof. Trivial, as shown above.")
    assert md == "Proof. Trivial, as shown above."
    assert prompts.slice_proof(paper, "words that are not in the paper at all") == ""
    assert prompts.slice_proof(paper, "") == ""


def test_grounding_candidates():
    from amrfvs.grounding import candidate_names

    code = "noncomputable def binom (A B : MulChar F ℂ) : ℂ := (B (-1) / q) * ∑ x : F, A x"
    errors = ("line 1: Unknown identifier `q`\n    > noncomputable def binom (A B : MulChar F ℂ) : ℂ := (B (-1) / q)\n"
              "line 2: Application type mismatch\n    > jacobiSum A B = gaussSum A (-1) + δ")
    names = candidate_names(code, errors)
    assert names[0] == "q"  # reported unknown by Lean: kept even though it is short
    assert {"MulChar", "jacobiSum", "gaussSum"} <= set(names)
    assert not {"binom", "A", "B", "x", "def", "noncomputable"} & set(names)  # local names and keywords
