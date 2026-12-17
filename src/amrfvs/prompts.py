"""Prompts for each stage, and parsers for the model's answers.

Stable content (instructions, the paper, the Lean context) comes first and volatile
content (errors from the latest attempt) comes last, so prompt caching works across
retries.
"""
from __future__ import annotations

import json
import re
import textwrap
from dataclasses import dataclass

# ---------------------------------------------------------------------------
# Stage 1: extract the mathematical structure of the paper
# ---------------------------------------------------------------------------

SYSTEM_EXTRACT = """You are a research mathematician preparing a paper for formal verification in Lean 4.
You read papers carefully and extract their mathematical content exactly, without fixing,
strengthening or weakening anything."""


def extract_prompt(paper_text: str, title_hint: str) -> str:
    return f"""Here is a mathematical paper (title hint: {title_hint!r}).

<paper>
{paper_text}
</paper>

Extract every definition and every formal result (theorem, lemma, proposition, corollary,
claim) in the order they appear. For each one give:
- "id": short stable id, e.g. "def-2.1", "lem-3", "thm-main"
- "kind": one of "definition", "theorem", "lemma", "proposition", "corollary"
- "label": the label used in the paper, e.g. "Theorem 2.3"
- "statement": the exact statement, in LaTeX, self-contained (restate standing assumptions
  that the statement relies on, e.g. "Let G be a finite group")
- "proof_start": the first 8 to 15 words of the paper's proof of this result, copied exactly
  from the paper text (so it can be found there), e.g. "Proof of Theorem 1.2. Using (2.3) we";
  "" for definitions or if no proof is given. Do NOT copy the whole proof.
- "depends_on": ids of earlier items this one uses
- "tex_label": the \\label{...} key of the result if it has one, e.g. "MT-2" ("" otherwise)

Include every definition the results use, even when the paper attributes it to another work
(e.g. "X et al. defined ... by") or gives it in a preliminaries section: special sums (Gauss
sums, Jacobi sums), binomial coefficients, special functions, and every function a result
mentions by name. Include every lemma or proposition the paper states formally even if it
cites the proof elsewhere (then "proof_start" is ""). Check before answering: every symbol in
every extracted statement is either standard mathematics or defined by an extracted definition.
Skip examples, remarks and conjectures. Do not invent results that are not in the paper.

Answer with one JSON object in a ```json block:
{{"title": "...", "items": [{{"id": "...", "kind": "...", "label": "...", "statement": "...", "proof_start": "...", "depends_on": [], "tex_label": ""}}]}}"""


def extract_part_prompt(part: str, k: int, n: int, title_hint: str, standing: str, earlier: list[dict]) -> str:
    """Extraction for one part of a long paper, with what earlier parts established."""
    known = "\n".join(
        f"- {e['id']} ({e['label']}{', label ' + e['tex_label'] if e.get('tex_label') else ''}): {e['statement'][:160]}"
        for e in earlier) or "(none yet)"
    return f"""This is part {k} of {n} of a mathematical paper (title hint: {title_hint!r}).
The paper is read in parts because it is long.

Standing notation and assumptions from earlier parts:
<standing>
{standing or "(none yet)"}
</standing>

Items already extracted from earlier parts (do not repeat them):
<earlier>
{known}
</earlier>

<part>
{part}
</part>

1. Extract every NEW definition and formal result (theorem, lemma, proposition, corollary,
   claim) stated in this part, in order. For each give:
   - "id": short stable id, e.g. "def-2.1", "lem-3", "thm-main" (not one used above)
   - "kind": one of "definition", "theorem", "lemma", "proposition", "corollary"
   - "label": the label used in the paper, e.g. "Theorem 2.3"
   - "statement": the exact statement in LaTeX, self-contained: restate the standing
     assumptions it relies on (use the standing notation above as well as this part)
   - "proof_start": the first 8 to 15 words of its proof IF the proof is in this part, copied
     exactly from the text; "" otherwise. Do NOT copy whole proofs.
   - "depends_on": ids of earlier items (from the list above or this part) it uses
   - "tex_label": its \\label{{...}} key if it has one, else ""
2. "proofs": proofs in this part of results from EARLIER parts (never list these as new items), as
   {{"id": "<id from the list above>", "proof_start": "<first 8 to 15 words, exact>"}}.
3. "standing": the standing notation and assumptions so far (earlier ones plus any this part
   introduces), short, in LaTeX: e.g. "p odd prime, q = p^r, characters extended by chi(0)=0".

Include every definition the results use, even when the paper attributes it to another work
(e.g. "X et al. defined ... by") or gives it in a preliminaries section: special sums (Gauss
sums, Jacobi sums), binomial coefficients, special functions, and every function a result
mentions by name. Include every lemma or proposition the paper states formally even if it
cites the proof elsewhere (then "proof_start" is ""). Check before answering: every symbol in
every extracted statement is either standard mathematics or defined by an extracted definition.
Skip examples, remarks and conjectures. Do not invent results that are not in the paper.

Answer with one JSON object in a ```json block:
{{"standing": "...", "items": [{{"id": "...", "kind": "...", "label": "...", "statement": "...", "proof_start": "...", "depends_on": [], "tex_label": ""}}], "proofs": [{{"id": "...", "proof_start": "..."}}]}}"""


_SECTION_START = re.compile(r"^(?:\\(?:sub)?section\*?\{|#{1,3}\s|\d+(?:\.\d+)?\.?\s+[A-Z][^\n]{2,80}$|\\begin\{thebibliography\})", re.M)


def split_paper(text: str, max_chars: int) -> list[str]:
    """Split a paper into parts of at most about max_chars, at section headings where possible,
    else at paragraph breaks. Short papers come back whole."""
    if max_chars <= 0 or len(text) <= max_chars:
        return [text]
    cuts = [m.start() for m in _SECTION_START.finditer(text) if m.start() > 0]
    pieces, last = [], 0
    for c in cuts + [len(text)]:
        pieces.append(text[last:c])
        last = c
    small: list[str] = []
    for p in pieces:  # break oversized sections at blank lines, then hard
        while len(p) > max_chars:
            cut = p.rfind("\n\n", 0, max_chars)
            cut = cut if cut > max_chars // 3 else max_chars
            small.append(p[:cut])
            p = p[cut:]
        small.append(p)
    parts: list[str] = []
    for p in small:  # pack consecutive pieces
        if parts and len(parts[-1]) + len(p) <= max_chars:
            parts[-1] += p
        else:
            parts.append(p)
    return [p for p in parts if p.strip()]


_PROOF_END = re.compile(
    r"\\end\{proof\}|∎|□|\\qed\b|\\(?:sub)*section\*?\{|\\begin\{(?:theorem|lemma|proposition|corollary|definition|"
    r"conjecture|remark|example)\*?\}|^\s*(?:\*\*)?(?:Theorem|Lemma|Proposition|Corollary|Definition)\s+\d|^#{1,6}\s", re.M)
MAX_PROOF_CHARS = 20000


def slice_proof(paper: str, start: str) -> str:
    """Cut a proof out of the paper: from the quoted opening words to the end of the proof
    (\\end{proof}, a QED mark, or the next section or result heading)."""
    words = re.findall(r"\S+", start)
    if not words:
        return ""
    pos = None
    for n in (len(words), 8, 5):  # the model may misquote the tail of a long quote
        if n > len(words) or n < 3 and n != len(words):
            continue
        m = re.search(r"\s+".join(re.escape(w) for w in words[:n]), paper)
        if m:
            pos = m.start()
            break
    if pos is None:
        return ""
    end = _PROOF_END.search(paper, pos + len(start) // 2 + 1)
    stop = end.end() if end and end.group(0).startswith(("\\end", "∎", "□", "\\qed")) else (end.start() if end else len(paper))
    return paper[pos:min(stop, pos + MAX_PROOF_CHARS)].strip()


# ---------------------------------------------------------------------------
# Stage 2: autoformalize statements
# ---------------------------------------------------------------------------

SYSTEM_FORMALIZE = """You are an expert in Lean 4 and Mathlib who turns mathematical statements into
faithful formal Lean 4 statements. Faithfulness matters more than anything: the Lean statement must
mean exactly what the paper says, no stronger and no weaker. You write only statements here, never proofs."""


def formalize_prompt(items: list[dict], namespace: str, use_mathlib: bool, library: str = "") -> str:
    facts = f"""
What the installed Mathlib provides for this paper (checked with `#check`; trust this over memory):
<library>
{library}
</library>
""" if library else ""
    lib = (
        "The file starts with `import Mathlib`; use Mathlib's definitions wherever they exist."
        if use_mathlib
        else "There is NO Mathlib: only core Lean 4 is available."
    )
    return f"""Formalize these items from a paper as Lean 4 code. {lib}
The code will be placed inside `namespace {namespace}`.
{facts}
<items>
{json.dumps(items, indent=2, ensure_ascii=False)}
</items>

Rules:
1. Write each item after a marker line `-- @item <id>`, in the given order.
2. Definitions: write the full Lean definition (`def`, `structure`, `abbrev`, `inductive`, ...).
   Prefer existing Mathlib notions over new definitions when they mean the same thing.
3. Theorems/lemmas/propositions/corollaries: write `theorem <lean_name> <binders> : <statement> := by sorry`
   using exactly the given `lean_name`. Never use the `lemma` keyword.
4. Make hypotheses explicit as binders. Do not use `variable` unless unavoidable.
5. Never prove anything. Every theorem body is exactly `by sorry`.
6. If an item genuinely cannot be formalized (too vague, or foundations truly missing), write
   `-- @item <id> SKIP: <reason>` with no code. Mathlib is large: a notion it lacks can usually be
   defined from what it has (finite sums, characters, polynomials, ...). Skip only as a last resort.
7. Do not add axioms, notation, macros or instances.
   Never write a placeholder definition (`:= 0`, `:= default`, `:= sorry`, a dummy body): a statement
   about a placeholder says nothing about the paper. If you cannot define something, SKIP the item.
8. Do not write `import`, `namespace`, `section` or `end` lines; AMRFVS adds the file structure.
   Use full names (e.g. `Finset.range`, `Real.sqrt`) or put `open ...` lines in the preamble.
   Use current Mathlib syntax, e.g. `∑ i ∈ Finset.range n, f i`.

Answer in exactly this format:
<preamble>
(optional `open ...` lines shared by the whole file, or nothing)
</preamble>
<lean>
-- @item ...
...
</lean>
<notes>
(short notes on modelling choices the researcher should know about)
</notes>"""


def formalize_repair_prompt(previous_answer: str, errors: str, api: str = "") -> str:
    facts = f"""
Facts from the installed library (trust these over your memory):
<library>
{api}
</library>
""" if api else ""
    return f"""Your previous formalization does not compile. Here it is:

{previous_answer}

Lean reported these errors (line numbers refer to the <lean> block, counted from its first line):
<errors>
{errors}
</errors>
{facts}
Fix the errors while keeping every statement faithful to the paper. Keep the same item markers,
lean_names and the `:= by sorry` bodies. If an item really cannot be formalized, mark it SKIP with a reason.
Answer in the same <preamble>/<lean>/<notes> format, with the complete corrected code."""


SYSTEM_DISCOVER = """You are an expert in Lean 4 and Mathlib. You know Mathlib's naming conventions and API."""


def discover_prompt(items: list[dict]) -> str:
    return f"""These definitions and results from a paper will be formalized in Lean 4 with Mathlib:

<items>
{json.dumps(items, indent=2, ensure_ascii=False)}
</items>

List the mathematical concepts they use, and for each the Mathlib declarations (types,
functions, structures, key lemmas) you would use, by their exact Lean names. Include
the basic types too (e.g. the finite field, the character types). Names will be checked
against the installed Mathlib, so give your best guesses; do not explain.

Answer with one JSON object in a ```json block:
{{"concepts": [{{"concept": "Gauss sum", "lean_names": ["gaussSum"]}}]}}"""


def skip_review_prompt(previous_answer: str, skipped: str, library: str) -> str:
    return f"""You skipped most of the items in your formalization:

{previous_answer}

Your reasons:
<skipped>
{skipped}
</skipped>

Here is what the installed Mathlib actually provides (checked with `#check`):
<library>
{library or "(no lookup available)"}
</library>

Reconsider every skipped item. Use these Mathlib notions, or define what is missing from them
(no placeholders). Skip an item only if it still truly cannot be stated. Answer in the same
<preamble>/<lean>/<notes> format, with all items."""


# ---------------------------------------------------------------------------
# Stage 3: fidelity check by back-translation
# ---------------------------------------------------------------------------

SYSTEM_FIDELITY = """You are a meticulous referee comparing formal Lean statements with the informal
statements in a paper. You look for any difference in meaning: missing or extra hypotheses, wrong
quantifier order, off-by-one ranges, wrong domains (ℕ vs ℤ vs ℝ), strict vs non-strict inequalities,
statements that became trivial (e.g. vacuous hypotheses) or stronger than the paper claims."""


def fidelity_prompt(pairs: list[dict]) -> str:
    return f"""For each item, translate the Lean statement back into plain mathematical English *without
looking at the paper statement first*, then compare it with the paper statement.

<items>
{json.dumps(pairs, indent=2, ensure_ascii=False)}
</items>

Answer with a JSON list in a ```json block, one entry per item:
[{{"id": "...", "back_translation": "...", "verdict": "faithful" | "suspect", "issues": "..."}}]
Use "suspect" whenever you are not sure the meanings match."""


# ---------------------------------------------------------------------------
# Stage 4: prove (with self-correction)
# ---------------------------------------------------------------------------

SYSTEM_PROVER = """You are an expert Lean 4 and Mathlib prover. You write complete, compiling proofs.

Hard rules (violations are rejected automatically, before Lean even runs):
- Never use `sorry`, `admit`, `native_decide`, `axiom`, `unsafe`, `implemented_by`, `#eval`, `run_cmd`.
- You may NOT change the theorem statement. You only supply the proof and, optionally, helper lemmas.
- Helper lemmas must be plain `theorem`/`def` declarations whose names start with the theorem's name
  followed by `_aux`. Helpers may not add instances, notation, macros, attributes or `open`.
- Use only lemma names you are confident exist. When unsure, prefer robust tactics
  (`simp`, `omega`, `linarith`, `nlinarith`, `positivity`, `norm_num`, `ring`, `field_simp`, `aesop`,
  `exact?`-free explicit terms) and break the proof into `have` steps.

Answer format:
<reflection>(only when retrying) what went wrong last time and what you will do differently</reflection>
<plan>short informal proof plan, following the paper's proof where possible</plan>
<helpers>
(optional Lean declarations placed right before the theorem; leave empty if none)
</helpers>
<proof>
(ONLY the tactic script that goes after `:= by`; do not repeat the statement or the word `by`)
</proof>"""


@dataclass
class ProveContext:
    paper_title: str
    item_label: str
    statement_tex: str
    proof_tex: str
    lean_context: str  # the Lean file up to (not including) this theorem
    locked_statement: str


def prove_prompt(ctx: ProveContext, history: list[dict], reflections: list[str]) -> str:
    parts = [
        f"Paper: {ctx.paper_title}",
        f"Prove {ctx.item_label} in Lean 4.",
        "",
        "<paper_statement>",
        ctx.statement_tex,
        "</paper_statement>",
        "",
        "<paper_proof>",
        ctx.proof_tex or "(the paper gives no proof)",
        "</paper_proof>",
        "",
        "The Lean file so far (earlier results are available; their proofs are elided as `sorry` here,",
        "but they are proved separately, so you may use them):",
        "<lean_context>",
        ctx.lean_context,
        "</lean_context>",
        "",
        "The locked statement you must prove (do not change it):",
        "<statement>",
        ctx.locked_statement + " := by",
        "</statement>",
    ]
    if reflections:
        parts += ["", "Lessons from your earlier attempts:", *[f"- {r}" for r in reflections[-8:]]]
    if history:
        last = history[-1]
        parts += [
            "",
            f"Attempt {len(history)} failed. Your last attempt:",
            "<last_helpers>",
            last.get("helpers", ""),
            "</last_helpers>",
            "<last_proof>",
            last.get("proof", ""),
            "</last_proof>",
            "Errors (line numbers are relative to your helpers + statement + proof):",
            "<errors>",
            last.get("errors", ""),
            "</errors>",
            "",
            "Start with a <reflection>, then give a corrected attempt.",
        ]
    return "\n".join(parts)


@dataclass
class ProofAnswer:
    helpers: str
    proof: str
    plan: str
    reflection: str


def _tag(text: str, tag: str) -> str | None:
    m = re.search(rf"<{tag}>\s*\n?(.*?)\n?\s*</{tag}>", text, re.S)
    return m.group(1) if m else None


def _strip_fences(code: str) -> str:
    code = code.strip("\n")
    m = re.match(r"^\s*```[a-zA-Z0-9]*\n(.*?)\n?```\s*$", code, re.S)
    return m.group(1) if m else code


def parse_proof_answer(text: str) -> ProofAnswer:
    proof = _tag(text, "proof")
    if proof is None:
        # fall back to the last ```lean block
        blocks = re.findall(r"```(?:lean4?|)\n(.*?)```", text, re.S)
        proof = blocks[-1] if blocks else ""
    proof = _strip_fences(proof)
    proof = textwrap.dedent(proof).strip("\n")
    # tolerate a leading `by` or a restated `:= by`
    proof = re.sub(r"^\s*(?::=\s*)?by\b[ \t]*\n?", "", proof, count=1)
    proof = textwrap.dedent(proof).strip("\n")
    helpers = textwrap.dedent(_strip_fences(_tag(text, "helpers") or "")).strip()
    return ProofAnswer(
        helpers=helpers,
        proof=proof,
        plan=(_tag(text, "plan") or "").strip(),
        reflection=(_tag(text, "reflection") or "").strip(),
    )


def indent_proof(proof: str) -> str:
    return "\n".join(("  " + ln) if ln.strip() else "" for ln in proof.splitlines())


# ---------------------------------------------------------------------------
# Stage 5: explain a failure
# ---------------------------------------------------------------------------

SYSTEM_DIAGNOSE = """You are a senior formalization expert writing a short, honest report for a
research mathematician about why an automated Lean proof attempt failed."""

FAILURE_CATEGORIES = {
    "missing_library": "Mathlib lacks a concept or lemma the proof needs",
    "statement_problem": "the formal statement seems wrong, too strong, or unprovable as written",
    "possible_paper_gap": "the paper's argument appears to skip or mis-justify a step",
    "proof_search": "the proof is plausibly correct but the AI could not find a Lean proof in budget",
    "tooling": "timeouts or tooling problems, not mathematics",
}


def diagnose_prompt(label: str, statement_tex: str, proof_tex: str, locked: str, attempts: list[dict], reflections: list[str]) -> str:
    tail = attempts[-3:]
    hist = "\n\n".join(
        f"Attempt {len(attempts) - len(tail) + i + 1}:\n<proof>\n{a.get('proof', '')}\n</proof>\n<errors>\n{a.get('errors', '')}\n</errors>"
        for i, a in enumerate(tail)
    )
    cats = "\n".join(f'- "{k}": {v}' for k, v in FAILURE_CATEGORIES.items())
    return f"""{label} could not be proved automatically.

<paper_statement>
{statement_tex}
</paper_statement>
<paper_proof>
{proof_tex or "(none)"}
</paper_proof>
<lean_statement>
{locked}
</lean_statement>
<last_attempts>
{hist}
</last_attempts>
<lessons>
{chr(10).join(reflections[-8:])}
</lessons>

Classify the failure into one category:
{cats}

Answer with JSON in a ```json block:
{{"category": "...", "summary": "one sentence", "details": "what exactly blocks the proof, which step of the paper it corresponds to, and what a human should look at"}}"""


# ---------------------------------------------------------------------------
# Generic parsing helpers
# ---------------------------------------------------------------------------

def parse_json_block(text: str):
    m = re.search(r"```json\s*\n(.*?)```", text, re.S)
    candidates = [m.group(1)] if m else []
    # fallbacks: first {...} or [...] span
    for open_c, close_c in (("{", "}"), ("[", "]")):
        i, j = text.find(open_c), text.rfind(close_c)
        if i != -1 and j > i:
            candidates.append(text[i : j + 1])
    for c in candidates:
        try:
            return json.loads(c)
        except json.JSONDecodeError:
            continue
    raise ValueError("the model's answer did not contain valid JSON")


@dataclass
class FormalizationAnswer:
    preamble: str
    blocks: list[tuple[str, str, str]]  # (item id, skip reason or "", code)
    notes: str
    raw: str


# File-structure lines AMRFVS writes itself. Models often add them anyway (e.g. a closing
# `end AMRFVS.Paper` after the last item), which would glue them onto an item's code.
_STRUCTURE_LINE = re.compile(r"(?m)^[ \t]*(?:import\s.*|namespace\s.*|(?:noncomputable\s+)?section\b.*|end(?:\s+[\w.«»]+)?)[ \t]*$\n?")


def _strip_structure(code: str) -> str:
    return _STRUCTURE_LINE.sub("", code)


def parse_formalization(text: str) -> FormalizationAnswer:
    lean = _tag(text, "lean")
    if lean is None:
        blocks = re.findall(r"```(?:lean4?|)\n(.*?)```", text, re.S)
        lean = blocks[-1] if blocks else ""
    lean = _strip_structure(_strip_fences(lean))
    preamble = _strip_structure(_strip_fences(_tag(text, "preamble") or "")).strip()
    out: list[tuple[str, str, str]] = []
    marker = re.compile(r"(?m)^--\s*@item\s+(\S+)[ \t]*(.*)$")
    hits = list(marker.finditer(lean))
    # Models often put `open ...` lines at the top of the Lean block instead of in <preamble>.
    head = lean[: hits[0].start()] if hits else ""
    extra = [ln.strip() for ln in head.splitlines() if re.match(r"\s*(?:open|variable|universe|set_option)\b", ln)]
    extra = [ln for ln in extra if ln not in preamble.splitlines()]
    if extra:
        preamble = "\n".join([preamble, *extra]).strip()
    for k, mm in enumerate(hits):
        end = hits[k + 1].start() if k + 1 < len(hits) else len(lean)
        code = lean[mm.end() : end].strip("\n").rstrip()
        rest = mm.group(2).strip()
        skip = ""
        if rest.upper().startswith("SKIP"):
            skip = rest.split(":", 1)[1].strip() if ":" in rest else "skipped by the formalizer"
            code = ""
        out.append((mm.group(1), skip, code))
    return FormalizationAnswer(preamble=preamble, blocks=out, notes=(_tag(text, "notes") or "").strip(), raw=text)


_SORRY_BODY = re.compile(r"(?s)^(?P<head>.*?)\s*:=\s*(?:by\s+)?sorry\s*$")


def split_theorem(code: str) -> str | None:
    """From `theorem x ... := by sorry` return the header `theorem x ...` (normalizing `lemma`)."""
    m = _SORRY_BODY.match(code.strip())
    if not m:
        return None
    head = m.group("head").rstrip()
    head = re.sub(r"(?m)^(\s*(?:@\[[^\]]*\]\s*)?(?:private\s+|protected\s+)?)lemma\b", r"\1theorem", head)
    return head


def theorem_name(header: str) -> str | None:
    m = re.search(r"(?m)^\s*(?:@\[[^\]]*\]\s*)?(?:private\s+|protected\s+)?theorem\s+([^\s:({\[]+)", header)
    return m.group(1) if m else None
