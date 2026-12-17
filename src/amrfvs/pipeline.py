"""The AMRFVS pipeline.

    paper ─► extract ─► formalize statements ─► fidelity check ─► researcher approval (lock)
          ─► prove each result (Lean check + Reflexion-style repair loop)
          ─► assemble + axiom audit ─► push to GitHub ─► CI (repair again on CI errors)
          ─► report + notify

Every stage saves state, so a job can stop (e.g. to wait for approval) and resume later,
from the CLI or from the MCP server.
"""
from __future__ import annotations

import time

import datetime as dt
import json
import re
import threading
from pathlib import Path
from typing import Callable

from . import github as ghmod
from . import guard_core, prompts
from .config import Settings
from .ingest import guess_title, module_name, read_paper
from .lean import LeanUnavailable, LeanWorkspace, format_errors
from .notify import notify
from .providers import LLM, LLMError
from .report import build_report, headline
from .state import (
    ASSEMBLING, AWAITING_APPROVAL, DONE, ERROR, EXTRACTING, FORMALIZING, NEW, PROVING, PUBLISHING,
    THEOREM_KINDS, Item, PaperState, StateStore, now,
)

GIT_LOCK = threading.Lock()
WORKFLOW_FILE = "verify.yml"
_KIND_PREFIX = {"theorem": "thm", "lemma": "lem", "proposition": "prop", "corollary": "cor", "claim": "claim"}


class FileBuilder:
    """Builds a Lean file while remembering which lines belong to which item."""

    def __init__(self) -> None:
        self.lines: list[str] = []
        self.ranges: list[list] = []

    def add(self, text: str, tag: str | None = None) -> int:
        start = len(self.lines) + 1
        self.lines.extend(text.rstrip("\n").split("\n"))  # "" adds one blank line
        end = len(self.lines)
        if tag and end >= start:
            self.ranges.append([start, end, tag])
        return start

    def text(self) -> str:
        return "\n".join(self.lines) + "\n"

    def tag_at(self, line: int) -> str | None:
        for s, e, t in self.ranges:
            if s <= line <= e:
                return t
        return None


def _norm_key(k) -> str:
    return str(k or "").strip().lower()


def _loose_key(k) -> str:
    """'thm-MT-2', 'proof-thm-MT-2' and 'MT-2' all give 'mt2'. Only used when it is unambiguous."""
    k = _norm_key(k)
    changed = True
    while changed:
        changed = False
        for pre in ("proof", "theorem", "thm", "lemma", "lem", "proposition", "prop", "corollary", "cor"):
            if k.startswith(pre) and len(k) > len(pre) + 1 and not k[len(pre)].isalnum():
                k, changed = k[len(pre) + 1:], True
    return "".join(ch for ch in k if ch.isalnum())


def _item_keys(rows: list[dict]) -> dict[str, dict]:
    """Exact ids and \\label keys, plus loose keys that point to exactly one item."""
    keys: dict[str, dict] = {}
    loose: dict[str, list[dict]] = {}
    for r in rows:
        for k in (r.get("id"), r.get("tex_label")):
            if _norm_key(k):
                keys.setdefault(_norm_key(k), r)
                lk = _loose_key(k)
                if lk and r not in loose.setdefault(lk, []):
                    loose[lk].append(r)
    for lk, rs in loose.items():
        if len(rs) == 1:
            keys.setdefault("~" + lk, rs[0])
    return keys


def _find(keys: dict[str, dict], k) -> dict | None:
    return keys.get(_norm_key(k)) or keys.get("~" + _loose_key(k))


def _lean_ident(item_id: str, kind: str, used: set[str]) -> str:
    body = re.sub(r"[^A-Za-z0-9_]+", "_", item_id).strip("_") or "result"
    prefix = _KIND_PREFIX.get(kind, "item")
    name = body if body.lower().startswith(prefix) else f"{prefix}_{body}"
    if name[0].isdigit():
        name = f"{prefix}_{name}"
    base, k = name, 2
    while name in used:
        name = f"{base}_{k}"
        k += 1
    used.add(name)
    return name


class Pipeline:
    def __init__(
        self,
        settings: Settings,
        llm: LLM | None,
        workspace: LeanWorkspace | None = None,
        gh: ghmod.GitHub | None = None,
        gh_token: str | None = None,
        on_event: Callable[[PaperState, str], None] | None = None,
    ):
        self.s = settings
        self.llm = llm
        self.ws = workspace or LeanWorkspace(settings.workspace_path, settings.use_mathlib, settings.github_branch)
        self.store = StateStore(self.ws.state_dir)
        self.gh = gh
        self.gh_token = gh_token
        self.on_event = on_event

    # ------------------------------------------------------------------ utils
    @property
    def local(self) -> bool:
        return self.s.lean_mode == "local"

    @property
    def pushing(self) -> bool:
        return bool(self.s.auto_push and self.gh and self.s.github_repo)

    def _event(self, st: PaperState, msg: str) -> None:
        st.log.append({"t": now(), "stage": st.stage, "msg": msg})
        st.log = st.log[-300:]
        self.store.save(st)
        if self.on_event:
            try:
                self.on_event(st, msg)
            except Exception:
                pass

    def _ask(self, system: str, prompt: str, think: bool = True) -> str:
        if self.llm is None:
            raise LLMError("No AI provider is configured. Run `amrfvs init`.")
        out = self.llm.complete(system, prompt) if think else self.llm.complete(system, prompt, think=False)
        try:  # local only (.amrfvs/ is never pushed): lets you see what the AI actually answered
            log = self.ws.root / ".amrfvs" / "ai-log"
            log.mkdir(parents=True, exist_ok=True)
            stamp = time.strftime("%Y%m%d-%H%M%S")
            (log / f"{stamp}-{len(list(log.iterdir())):04d}.txt").write_text(
                f"SYSTEM: {system[:200]}\n\n=== PROMPT (first 3000 chars) ===\n{prompt[:3000]}\n\n=== ANSWER ===\n{out}")
        except OSError:
            pass
        return out

    # ------------------------------------------------------------------ jobs
    def create(
        self,
        *,
        paper_path: Path | None = None,
        paper_text: str | None = None,
        title: str | None = None,
        restart: bool = False,
    ) -> PaperState:
        if paper_text is None:
            if paper_path is None:
                raise ValueError("give a paper file or the paper text")
            paper_path = Path(paper_path).expanduser()
            text = read_paper(paper_path)
            source, fallback = str(paper_path), paper_path.stem
        else:
            text, source, fallback = paper_text, "provided as text (e.g. from a chat)", "Paper"
        if len(text.strip()) < 50:
            raise ValueError("the paper text is empty or too short")
        title = title or guess_title(text, fallback)
        pid = module_name(title)
        if self.store.exists(pid) and not restart:
            return self.store.load(pid)
        st = PaperState(id=pid, title=title, source=source, namespace=f"AMRFVS.{pid}")
        self.store.save_text(pid, text)
        self._event(st, f"New job for “{title}” (id {pid})")
        return st

    def run(self, st: PaperState, auto_approve: bool = False) -> PaperState:
        """Advance the job as far as possible: until approval is needed, it finishes, or it fails."""
        if st.stage == ERROR:
            st.stage, st.error = st.resume_stage or NEW, ""
        try:
            while True:
                if st.stage in (NEW, EXTRACTING):
                    self._extract(st)
                elif st.stage == FORMALIZING:
                    self._formalize(st)
                elif st.stage == AWAITING_APPROVAL:
                    if auto_approve:
                        self.approve(st, approver="auto")
                    else:
                        return st
                elif st.stage == PROVING:
                    self._prove_all(st)
                elif st.stage == ASSEMBLING:
                    self._assemble_and_check(st)
                elif st.stage == PUBLISHING:
                    self._publish(st)
                else:  # DONE
                    return st
        except (LLMError, ghmod.GitHubError, LeanUnavailable, ValueError, OSError) as e:
            st.resume_stage = st.stage
            st.stage = ERROR
            st.error = str(e)
            self._event(st, f"Stopped: {e}")
            notify(self.s, f"{st.title}: stopped with an error", str(e)[:300])
            return st

    def approve(
        self,
        st: PaperState,
        approve_ids: list[str] | None = None,
        reject_ids: list[str] | None = None,
        approver: str = "researcher",
        include_suspect: bool = False,
    ) -> PaperState:
        """Lock statements. approve_ids=None means "all": every statement the fidelity check
        found faithful, plus the flagged ones only with include_suspect. Ids listed explicitly
        are approved whatever their flag (a person looked at them)."""
        if st.stage != AWAITING_APPROVAL:
            raise ValueError(f"paper {st.id} is not waiting for approval (stage: {st.stage})")
        reject = set(reject_ids or [])
        unknown = (set(approve_ids or []) | reject) - {i.id for i in st.items}
        if unknown:
            raise ValueError(f"unknown item ids: {', '.join(sorted(unknown))}")
        pending = [i for i in st.items if i.status == "formalized"]

        def chosen(it: Item) -> bool:
            if it.id in reject:
                return False
            if approve_ids is not None:
                return it.id in approve_ids
            return it.fidelity != "suspect" or include_suspect

        if pending and not any(chosen(i) for i in pending):
            raise ValueError(
                "nothing to approve: every statement was flagged as suspect or rejected. Review them with "
                f"`amrfvs approve {st.id} --show`, then approve by id (--item) or restart the paper.")
        for it in pending:
            if it.id in reject:
                it.status, it.status_note = "rejected", "rejected by the researcher"
            elif chosen(it):
                it.status = "approved"
            elif it.fidelity == "suspect":
                it.status, it.status_note = "rejected", "flagged as suspect by the fidelity check; not approved"
            else:
                it.status, it.status_note = "rejected", "not approved"
        st.approved_by = approver
        st.stage = PROVING
        n = sum(i.approved for i in st.items)
        self._event(st, f"{n} statements locked ({'auto-approved' if approver == 'auto' else 'approved by researcher'})")
        return st

    # ------------------------------------------------------------- 1. extract
    def _extract(self, st: PaperState) -> None:
        st.stage = EXTRACTING
        self._event(st, "Reading the paper and extracting definitions and results")
        paper = self.store.load_text(st.id)
        rows = self._extract_rows(st, paper)
        items: list[Item] = []
        ids: set[str] = set()
        names: set[str] = set()
        for n, d in enumerate(rows, 1):
            kind = str(d.get("kind", "")).strip().lower()
            if kind not in THEOREM_KINDS and kind != "definition":
                continue
            iid = str(d.get("id") or f"item-{n}").strip()
            while iid in ids:
                iid += "'"
            ids.add(iid)
            it = Item(
                id=iid, kind=kind, label=str(d.get("label") or iid),
                statement_tex=str(d.get("statement", "")),
                proof_tex=str(d.get("proof") or "") or prompts.slice_proof(paper, str(d.get("proof_start") or "")),
                depends_on=[str(x) for x in d.get("depends_on", []) or []],
            )
            if it.is_theorem:
                it.lean_name = _lean_ident(iid, kind, names)
            items.append(it)
        if not items:
            raise ValueError("no definitions or theorems were found in the paper")
        st.items = items
        st.stage = FORMALIZING
        nd = sum(not i.is_theorem for i in items)
        self._event(st, f"Found {nd} definitions and {len(items) - nd} results")

    def _extract_rows(self, st: PaperState, paper: str) -> list[dict]:
        """Ask the AI for the paper's items: in one call, or part by part for long papers.
        Extraction is transcription, so thinking is switched off where the provider allows."""
        parts = prompts.split_paper(paper, int(getattr(self.s, "extract_chunk_chars", 0) or 0))
        if len(parts) == 1:
            raw = self._ask(prompts.SYSTEM_EXTRACT, prompts.extract_prompt(paper, st.title), think=False)
            data = prompts.parse_json_block(raw)
            return data.get("items", []) if isinstance(data, dict) else data
        self._event(st, f"Long paper: reading it in {len(parts)} parts")
        rows: list[dict] = []
        standing = ""
        for k, part in enumerate(parts, 1):
            earlier = [{"id": str(r.get("id", "")), "label": str(r.get("label", "")),
                        "tex_label": str(r.get("tex_label", "") or ""), "statement": str(r.get("statement", ""))}
                       for r in rows]
            raw = self._ask(prompts.SYSTEM_EXTRACT,
                            prompts.extract_part_prompt(part, k, len(parts), st.title, standing, earlier), think=False)
            data = prompts.parse_json_block(raw)
            if not isinstance(data, dict):
                data = {"items": data}
            standing = str(data.get("standing") or standing)
            by_key = _item_keys(rows)
            new, proofs = [], list(data.get("proofs", []) or [])
            for r in data.get("items", []) or []:
                if not isinstance(r, dict):
                    continue
                twin = (by_key.get(_norm_key(r.get("tex_label"))) if r.get("tex_label") else None) \
                    or by_key.get(_norm_key(r.get("id")))
                if twin is None and re.search(r"proof", str(r.get("id", "")) + " " + str(r.get("label", "")), re.I):
                    twin = _find(by_key, re.sub(r"[-_ ]?proof(?:[-_ ]of)?[-_ ]?", "", str(r.get("id", "")), flags=re.I))
                stmt = str(r.get("statement", "")).strip().lower()
                if twin is not None or stmt.startswith(("see earlier", "see part", "(see")):
                    # a result from an earlier part listed again (usually because its proof is here)
                    if twin is not None and r.get("proof_start"):
                        proofs.append({"id": twin.get("id"), "proof_start": r.get("proof_start")})
                    continue
                new.append(r)
            rows.extend(new)
            by_key = _item_keys(rows)
            linked = 0
            for pr in proofs:
                r = _find(by_key, pr.get("id")) if isinstance(pr, dict) else None
                if r is not None and not r.get("proof_start") and not r.get("proof"):
                    r["proof_start"] = str(pr.get("proof_start") or "")
                    linked += 1
            self._event(st, f"Part {k}/{len(parts)}: {len(new)} new item(s)"
                            + (f", {linked} proof(s) of earlier results" if linked else ""))
        return rows

    # ----------------------------------------------------------- 2. formalize
    def _apply_formalization(self, st: PaperState, answer: str, repair: bool = False) -> dict[str, list[str]]:
        fa = prompts.parse_formalization(answer)
        blocks = {bid: (skip, code) for bid, skip, code in fa.blocks}
        if not blocks:  # malformed answer (wrong format, cut off...): keep what we had, ask again
            return {"__general__": ["your answer contained no `-- @item <id>` blocks inside <lean>...</lean>; "
                                    "answer again in the required <preamble>/<lean>/<notes> format with every item"]}
        if fa.preamble or not repair:
            st.preamble = fa.preamble
        st.formalization_notes = fa.notes or st.formalization_notes
        problems: dict[str, list[str]] = {}
        for it in st.items:
            if it.status == "rejected":
                continue
            if it.id not in blocks:
                if repair and it.lean_code:
                    continue  # a repair answer may return only the items it changed
                it.status, it.status_note, it.lean_code = "formalization_failed", "the formalizer did not return this item", ""
                continue
            skip, code = blocks[it.id]
            if skip:
                it.status, it.status_note, it.lean_code = "formalization_failed", skip, ""
                continue
            it.status, it.status_note = "formalized", ""
            if it.is_theorem:
                head = prompts.split_theorem(code)
                if head is None:
                    it.lean_code = code
                    problems[it.id] = ["a theorem must end with `:= by sorry` (statements only, no proofs)"]
                    continue
                name = prompts.theorem_name(head)
                if not name:
                    problems[it.id] = ["could not find `theorem <name>` in this item"]
                elif name != it.lean_name:
                    clash = any(o.lean_name == name for o in st.items if o is not it)
                    if clash:
                        problems[it.id] = [f"use the name `{it.lean_name}`"]
                    else:
                        it.lean_name = name
                it.lean_code = head
                viol = guard_core.scan(head)
            else:
                it.lean_code = code
                viol = guard_core.scan(code)
            if viol:
                problems.setdefault(it.id, []).extend(f"forbidden: {v}" for v in viol)
        return problems

    def _statements_file(self, st: PaperState, exclude: set[str] = frozenset()) -> FileBuilder:
        fb = FileBuilder()
        fb.add(self.ws.header())
        fb.add(f"namespace {st.namespace}")
        if st.preamble:
            fb.add(st.preamble, tag="__preamble__")
        for it in st.items:
            if it.status != "formalized" or it.id in exclude:
                continue
            fb.add(it.lean_code + (" := by\n  sorry" if it.is_theorem else ""), tag=it.id)
        fb.add(f"end {st.namespace}")
        return fb

    def _compile_statements(self, st: PaperState, exclude: set[str] = frozenset()) -> dict[str, list[str]]:
        fb = self._statements_file(st, exclude)
        if not self.local:
            return {}
        code = fb.text()
        res = self.ws.check(code, self.s.lean_timeout_seconds)
        out: dict[str, list[str]] = {}
        src = code.splitlines()
        for m in res.errors:
            tag = fb.tag_at(m.line) or "__general__"
            start = next((s for s, _, t in fb.ranges if t == tag), 1)
            line = src[m.line - 1].strip() if 0 < m.line <= len(src) else ""
            out.setdefault(tag, []).append(f"line {m.line - start + 1} of this item: {m.text}\n    > {line}")
        return out

    def _discover(self, st: PaperState, payload: list[dict]) -> str:
        """Before formalizing: which Mathlib names exist for this paper's concepts (local Lean only)."""
        if not (self.local and self.s.use_mathlib):
            return ""
        from .grounding import library_facts

        self._event(st, "Looking up the Mathlib notions this paper needs")
        try:
            raw = self._ask(prompts.SYSTEM_DISCOVER, prompts.discover_prompt(payload), think=False)
            data = prompts.parse_json_block(raw)
            concepts = data.get("concepts", []) if isinstance(data, dict) else []
            facts = library_facts(self.ws, [c for c in concepts if isinstance(c, dict)],
                                  min(600, self.s.lean_timeout_seconds))
        except Exception as e:  # discovery only helps; never block the paper on it
            self._event(st, f"Mathlib lookup skipped: {e}")
            return ""
        if facts:
            self._event(st, f"Found {facts.count(chr(10)) } Mathlib facts for the formalizer")
        return facts

    def _grounding(self, code: str, errors: str, preamble: str = "") -> str:
        """Real library signatures for the names the failing lines use (local Lean only)."""
        if not self.local or not errors:
            return ""
        from .grounding import grounding_text

        return grounding_text(self.ws, code, errors, preamble, min(600, self.s.lean_timeout_seconds))

    @staticmethod
    def _problem_text(problems: dict[str, list[str]]) -> str:
        parts = []
        for k, msgs in problems.items():
            where = "file header / preamble" if k in ("__general__", "__preamble__") else f"item {k}"
            parts.append(f"[{where}]\n" + "\n".join(msgs))
        return "\n\n".join(parts)[:12000]

    def _formalize(self, st: PaperState) -> None:
        st.stage = FORMALIZING
        self._event(st, "Translating statements into Lean (statements only, no proofs yet)")
        payload = []
        for it in st.items:
            if it.status == "rejected":
                continue
            row = {"id": it.id, "kind": it.kind, "label": it.label, "statement": it.statement_tex}
            if it.is_theorem:
                row["lean_name"] = it.lean_name
            payload.append(row)
        library = self._discover(st, payload)
        answer = self._ask(prompts.SYSTEM_FORMALIZE,
                           prompts.formalize_prompt(payload, st.namespace, self.s.use_mathlib, library))
        fa = prompts.parse_formalization(answer)
        skipped = [(bid, why) for bid, why, _ in fa.blocks if why]
        if fa.blocks and len(skipped) * 2 > len(payload):
            # most items given up on: show the reasons the real library, once
            self._event(st, f"The AI skipped {len(skipped)} of {len(payload)} items; asking it to reconsider "
                            "with what Mathlib actually provides")
            why = "\n".join(f"{bid}: {w}" for bid, w in skipped)[:6000]
            answer = self._ask(prompts.SYSTEM_FORMALIZE, prompts.skip_review_prompt(answer, why, library))
        problems: dict[str, list[str]] = {}
        good = answer
        for attempt in range(1, self.s.max_statement_attempts + 1):
            problems = self._apply_formalization(st, answer, repair=attempt > 1)
            # Compile everything that passed the text checks, so one repair round sees all errors.
            for k, v in self._compile_statements(st, exclude=set(problems)).items():
                problems.setdefault(k, []).extend(v)
            if not problems:
                break
            self._event(st, f"Statements: attempt {attempt} has errors in {len(problems)} place(s)")
            if prompts.parse_formalization(answer).blocks:
                good = answer
            if attempt < self.s.max_statement_attempts:
                errs = self._problem_text(problems)
                fa = prompts.parse_formalization(good)
                api = self._grounding("\n".join([fa.preamble, *(c for _, _, c in fa.blocks)]), errs, fa.preamble)
                if api:
                    self._event(st, "Looked up the real signatures of the library names involved")
                answer = self._ask(prompts.SYSTEM_FORMALIZE, prompts.formalize_repair_prompt(good, errs, api))

        if any(m.startswith("your answer contained no") for m in problems.get("__general__", [])):
            # the last answer was malformed: fall back to the last good one
            problems = self._apply_formalization(st, good, repair=True)
            for k, v in self._compile_statements(st, exclude=set(problems)).items():
                problems.setdefault(k, []).extend(v)
        # Isolate what still fails so the rest of the paper can go ahead.
        tried_without_preamble = False
        guard_rounds = 0
        while problems and guard_rounds < len(st.items) + 2:
            guard_rounds += 1
            general = {k: v for k, v in problems.items() if k in ("__general__", "__preamble__")}
            if general:
                if tried_without_preamble or not st.preamble:
                    raise ValueError("the Lean statements file does not compile:\n" + self._problem_text(general))
                st.preamble, tried_without_preamble = "", True
            for k, msgs in problems.items():
                it = st.item(k)
                if it is not None:
                    it.status = "formalization_failed"
                    it.status_note = "Lean errors after repeated repair: " + " | ".join(msgs)[:800]
            problems = self._compile_statements(st)
        formalized = [i for i in st.items if i.status == "formalized"]
        if not formalized:
            notes = "; ".join(sorted({i.status_note[:120] for i in st.items if i.status_note}))[:600]
            raise ValueError(f"no statement could be formalized ({notes}). Nothing was published; "
                             "check the AI answers in .amrfvs/ai-log, then resume.")
        self._fidelity(st, formalized)
        st.stage = AWAITING_APPROVAL
        suspect = sum(i.fidelity == "suspect" for i in formalized)
        msg = f"{len(formalized)} Lean statements are ready for your review" + (f" ({suspect} flagged as suspect)" if suspect else "")
        self._event(st, msg)
        notify(self.s, f"{st.title}: review statements", msg + f". Approve with `amrfvs approve {st.id}`.")

    def _fidelity(self, st: PaperState, items: list[Item]) -> None:
        self._event(st, "Checking that each Lean statement says what the paper says (back-translation)")
        pairs = [{"id": i.id, "label": i.label, "paper_statement": i.statement_tex, "lean": i.lean_code} for i in items]
        try:
            data = prompts.parse_json_block(self._ask(prompts.SYSTEM_FIDELITY, prompts.fidelity_prompt(pairs)))
        except (ValueError, LLMError) as e:
            self._event(st, f"Fidelity check unavailable: {e}")
            return
        rows = data if isinstance(data, list) else data.get("items", [])
        for row in rows:
            it = st.item(str(row.get("id")))
            if it is None:
                continue
            it.back_translation = str(row.get("back_translation", ""))
            it.fidelity = "faithful" if row.get("verdict") == "faithful" else "suspect"
            it.fidelity_notes = str(row.get("issues", "") or "")

    # ---------------------------------------------------------------- 3. prove
    def _context(self, st: PaperState, upto: Item) -> FileBuilder:
        fb = FileBuilder()
        fb.add(self.ws.header())
        fb.add(f"namespace {st.namespace}")
        if st.preamble:
            fb.add(st.preamble)
        for it in st.items:
            if it is upto:
                break
            if not it.approved:
                continue
            if not it.is_theorem:
                fb.add(it.lean_code, tag=it.id)
                continue
            if it.helpers and it.status in ("verified", "conditional", "unchecked"):
                fb.add(it.helpers, tag=it.id)
            fb.add(it.lean_code + " := by\n  sorry", tag=it.id)
        return fb

    def _prove_all(self, st: PaperState) -> None:
        st.stage = PROVING
        todo = [i for i in st.items if i.is_theorem and i.status == "approved"]
        if todo:
            self._event(st, f"Proving {len(todo)} result(s)" + ("" if self.local else " (no local Lean: GitHub CI will check)"))
        for it in todo:
            self._prove_item(st, it)
        st.stage = ASSEMBLING
        self.store.save(st)

    def _prove_item(self, st: PaperState, it: Item, extra_attempts: int = 0) -> None:
        budget = (self.s.max_proof_attempts if self.local else 1) + extra_attempts
        ctx = self._context(st, it)
        ctx_text = ctx.text()
        pctx = prompts.ProveContext(
            paper_title=st.title, item_label=it.label, statement_tex=it.statement_tex,
            proof_tex=it.proof_tex, lean_context=ctx_text + f"\n-- (the theorem goes here)\nend {st.namespace}",
            locked_statement=it.lean_code,
        )
        full_name = f"{st.namespace}.{it.lean_name}"
        for _ in range(budget):
            it.attempts += 1
            self._event(st, f"{it.label}: proof attempt {it.attempts}")
            ans = prompts.parse_proof_answer(self._ask(prompts.SYSTEM_PROVER, prompts.prove_prompt(pctx, it.history, it.reflections)))
            if ans.reflection:
                it.reflections.append(ans.reflection[:600])
            rec = {"attempt": it.attempts, "helpers": ans.helpers, "proof": ans.proof, "errors": "", "source": "local"}
            it.history.append(rec)
            if not ans.proof.strip():
                rec["errors"] = "No proof found in the answer (expected a <proof> block)."
                continue
            viol = guard_core.scan(ans.helpers, helpers=True) + guard_core.scan(ans.proof)
            if viol:
                rec["errors"] = "Rejected by the AMRFVS guard before compiling: " + "; ".join(viol)
                continue
            candidate = (ans.helpers + "\n\n" if ans.helpers else "") + it.lean_code + " := by\n" + prompts.indent_proof(ans.proof)
            if not self.local:
                it.helpers, it.proof, it.status = ans.helpers, ans.proof, "unchecked"
                rec["source"] = "unchecked"
                self.store.save(st)
                return
            fb = FileBuilder()
            fb.lines, fb.ranges = list(ctx.lines), [list(r) for r in ctx.ranges]
            start = fb.add(candidate, tag="__candidate__")
            fb.add(f"end {st.namespace}")
            fb.add(f"#print axioms {full_name}")
            code = fb.text()
            res = self.ws.check(code, self.s.lean_timeout_seconds)
            if res.errors:
                rec["errors"] = format_errors(res.errors, code, line_offset=start - 1)
                api = self._grounding(candidate, rec["errors"], st.preamble)
                if api:
                    rec["errors"] += "\n\n" + api
                self._event(st, f"{it.label}: attempt {it.attempts} failed ({len(res.errors)} Lean error(s))")
                continue
            axs = res.axioms.get(full_name)
            if axs is None:
                rec["errors"] = f"`{full_name}` was not declared (check the statement and helpers)."
                continue
            if guard_core.classify_axioms(axs) == "untrusted":
                rec["errors"] = f"The proof relies on non-standard axioms: {axs}. Only propext, Classical.choice and Quot.sound are allowed."
                continue
            it.helpers, it.proof, it.status, it.status_note = ans.helpers, ans.proof, "verified", ""
            it.failure_category = it.failure_summary = it.failure_details = ""
            self._event(st, f"{it.label}: proved ✓ (attempt {it.attempts})")
            return
        it.status = "failed"
        self._event(st, f"{it.label}: not proved after {it.attempts} attempts")
        self._diagnose(st, it)

    def _diagnose(self, st: PaperState, it: Item) -> None:
        try:
            raw = self._ask(prompts.SYSTEM_DIAGNOSE, prompts.diagnose_prompt(
                it.label, it.statement_tex, it.proof_tex, it.lean_code, it.history, it.reflections))
            d = prompts.parse_json_block(raw)
            cat = str(d.get("category", "proof_search"))
            it.failure_category = cat if cat in prompts.FAILURE_CATEGORIES else "proof_search"
            it.failure_summary = str(d.get("summary", ""))
            it.failure_details = str(d.get("details", ""))
        except (ValueError, LLMError, AttributeError):
            it.failure_category = "proof_search"
        self.store.save(st)

    # -------------------------------------------------------------- 4. assemble
    def _assemble(self, st: PaperState) -> FileBuilder:
        fb = FileBuilder()
        fb.add(self.ws.header())
        fb.add(f"/-!\n# {st.title}\n\nGenerated by AMRFVS. Statements are locked (see `amrfvs.lock.json`);\n"
               f"proofs are machine-generated and checked by the Lean kernel.\n-/")
        fb.add(f"namespace {st.namespace}")
        if st.preamble:
            fb.add(st.preamble, tag="__preamble__")
        for it in st.items:
            if not it.approved:
                continue
            if not it.is_theorem:
                fb.add(f"-- {it.label}\n" + it.lean_code, tag=it.id)
                fb.add("")
                continue
            if it.status in ("verified", "conditional", "unchecked") and it.proof:
                block = (it.helpers + "\n\n" if it.helpers else "") + it.lean_code + " := by\n" + prompts.indent_proof(it.proof)
            else:
                block = f"-- AMRFVS: {it.label} is not proved yet.\n" + it.lean_code + " := by\n  sorry"
            fb.add(block, tag=it.id)
            fb.add("")
        fb.add(f"end {st.namespace}")
        return fb

    def _assemble_and_check(self, st: PaperState) -> None:
        st.stage = ASSEMBLING
        theorems = [i for i in st.items if i.is_theorem and i.approved]
        rounds = 0
        while True:
            rounds += 1
            for it in theorems:
                if it.status == "conditional":
                    it.status = "verified"
            fb = self._assemble(st)
            st.line_map = fb.ranges
            if not self.local or not theorems:
                break
            code = fb.text() + "".join(f"#print axioms {st.namespace}.{i.lean_name}\n" for i in theorems)
            self._event(st, "Checking the assembled file and auditing axioms")
            res = self.ws.check(code, self.s.lean_timeout_seconds)
            if not res.errors:
                for it in theorems:
                    if it.status != "verified":
                        continue
                    cls = guard_core.classify_axioms(res.axioms.get(f"{st.namespace}.{it.lean_name}", ["<missing>"]))
                    if cls == "unproven":
                        missing = [d for d in it.depends_on if (st.item(d) and st.item(d).status != "verified")]
                        it.status = "conditional"
                        it.status_note = ("It uses: " + ", ".join(missing)) if missing else ""
                    elif cls == "untrusted":
                        it.status, it.status_note = "failed", "non-standard axiom in the assembled file"
                break
            bad = {fb.tag_at(m.line) for m in res.errors} - {None}
            if not bad or "__preamble__" in bad or rounds > 3:
                raise ValueError("the assembled Lean file does not compile:\n" + format_errors(res.errors, code))
            for tag in bad:
                it = st.item(tag)
                if it is None:
                    continue
                start = next(s for s, _, t in fb.ranges if t == tag)
                errs = [m for m in res.errors if fb.tag_at(m.line) == tag]
                it.history.append({"attempt": it.attempts, "helpers": it.helpers, "proof": it.proof,
                                   "errors": "In the assembled file: " + format_errors(errs, code, line_offset=start - 1),
                                   "source": "assembly"})
                if rounds <= 2 and it.is_theorem:
                    it.status = "approved"
                    self._prove_item(st, it, extra_attempts=2)
                else:
                    it.status = "failed"
                    self._diagnose(st, it)
        st.stage = PUBLISHING
        self.store.save(st)

    # --------------------------------------------------------------- 5. publish
    def _write_lock(self, st: PaperState) -> None:
        path = self.ws.lock_path
        lock = json.loads(path.read_text()) if path.exists() else {"version": 1, "papers": {}}
        stmts = []
        for it in st.items:
            if not it.approved or not it.lean_code:
                continue
            stmts.append({
                "id": it.id, "kind": "definition" if not it.is_theorem else it.kind,
                "decl": f"{st.namespace}.{it.lean_name}" if it.is_theorem else "",
                "statement": it.lean_code, "sha256": guard_core.sha256(it.lean_code),
            })
        lock["papers"][st.id] = {
            "title": st.title, "file": self.ws.paper_rel(st.id), "module_path": f"AMRFVS.Papers.{st.id}",
            "namespace": st.namespace, "preamble": st.preamble, "statements": stmts,
            "approved_by": st.approved_by, "locked_at": now(),
        }
        path.write_text(json.dumps(lock, indent=2, ensure_ascii=False) + "\n")

    def _write_local(self, st: PaperState) -> None:
        self.ws.scaffold()
        self.ws.write_paper(st.id, self._assemble(st).text())
        self._write_lock(st)

    def _publish(self, st: PaperState) -> None:
        st.stage = PUBLISHING
        if not self.pushing:
            self._write_local(st)
            self._event(st, f"Saved {self.ws.paper_rel(st.id)} (GitHub push is off)")
            st.stage = DONE
            self._finalize(st)
            return
        repo, branch = self.s.github_repo, self.s.github_branch
        while True:
            with GIT_LOCK:
                fb = self._assemble(st)
                st.line_map = fb.ranges
                self.ws.scaffold()
                self.ws.write_paper(st.id, fb.text())
                self._write_lock(st)
                ghmod.ensure_git_repo(self.ws.root, repo, branch)
                started = dt.datetime.now(dt.timezone.utc)
                changed = ghmod.commit_all(self.ws.root, f"AMRFVS: {st.title} (round {st.ci_rounds + 1})")
                ghmod.push(self.ws.root, branch, self.gh_token)
                sha = ghmod.head_sha(self.ws.root)
                if not changed:
                    assert self.gh is not None
                    self.gh.dispatch(repo, WORKFLOW_FILE, branch)
            self._event(st, f"Pushed to github.com/{repo}; waiting for CI")
            assert self.gh is not None
            run = self.gh.wait_for_run(
                repo, sha, after=started, timeout_s=self.s.ci_timeout_minutes * 60,
                on_update=lambda m: self._event(st, m),
            )
            if run is None:
                st.ci_conclusion = "timed out waiting"
                self._event(st, "CI did not finish in time (are GitHub Actions enabled on the repo?)")
                break
            st.ci_url, st.ci_conclusion = run["html_url"], run.get("conclusion") or "unknown"
            if st.ci_conclusion == "success":
                for it in st.items:
                    if it.is_theorem and it.status in ("verified", "unchecked"):
                        it.status, it.ci_status = "verified", "verified"
                self._event(st, "CI passed ✓")
                break
            rep = ghmod.parse_ci_log(self.gh.failed_logs(repo, run["id"]))
            st.ci_excerpt = rep.excerpt
            for r in rep.results:
                it = st.item(str(r.get("id"))) if r.get("paper") == st.id else None
                if it is not None:
                    it.ci_status = str(r.get("status"))
            mine = self.ws.paper_rel(st.id)
            by_item: dict[str, list[dict]] = {}
            for e in rep.lean_errors:
                if e["file"].endswith(mine):
                    tag = next((t for s, en, t in st.line_map if s <= e["line"] <= en), None)
                    by_item.setdefault(tag or "__general__", []).append(e)
            fixable = {k: v for k, v in by_item.items() if st.item(k) is not None and st.item(k).is_theorem}
            if fixable and st.ci_rounds < self.s.max_ci_rounds:
                st.ci_rounds += 1
                self._event(st, f"CI found errors in {len(fixable)} proof(s); repairing (CI round {st.ci_rounds})")
                for tag, errs in fixable.items():
                    it = st.item(tag)
                    assert it is not None
                    start = next((s for s, _, t in st.line_map if t == tag), 1)
                    text = "\n\n".join(f"line {e['line'] - start + 1}, col {e['col']}: {e['message']}" for e in errs)
                    it.history.append({"attempt": it.attempts, "helpers": it.helpers, "proof": it.proof,
                                       "errors": "GitHub CI: " + text, "source": "ci"})
                    it.status = "approved"
                    self._prove_item(st, it, extra_attempts=2 if self.local else 0)
                self._assemble_and_check(st)
                continue
            # Not fixable (or out of budget): record what CI said and stop.
            for tag, errs in fixable.items():
                it = st.item(tag)
                if it is not None:
                    it.status, it.ci_status = "failed", "build_error"
                    it.history.append({"attempt": it.attempts, "helpers": it.helpers, "proof": it.proof,
                                       "errors": "GitHub CI: " + "\n".join(e["message"] for e in errs), "source": "ci"})
                    self._diagnose(st, it)
            for it in st.items:
                if it.is_theorem and it.status == "unchecked":
                    it.status = {"verified": "verified", "unproven": "conditional"}.get(it.ci_status, "failed")
            if "__general__" in by_item or (not by_item and not rep.results):
                self._event(st, "CI failed for a reason outside the proofs; see the CI log")
            break
        st.stage = DONE
        self._finalize(st)

    # --------------------------------------------------------------- 6. finish
    def _finalize(self, st: PaperState) -> None:
        st.stage = DONE
        relevant = [i for i in st.theorems if i.status != "rejected"]
        ok = [i for i in relevant if i.status == "verified"]
        st.outcome = "verified" if relevant and len(ok) == len(relevant) else ("partial" if ok else "failed")
        # When pushing, GitHub CI is the final word: no green run, no "fully verified".
        if self.pushing and st.outcome == "verified" and st.ci_conclusion != "success":
            st.outcome = "partial"
        self.ws.reports_dir.mkdir(parents=True, exist_ok=True)
        path = self.ws.reports_dir / f"{st.id}.md"
        path.write_text(build_report(st, self.s.github_repo))
        st.report_path = str(path)
        msg = headline(st)
        self._event(st, f"Finished: {msg}")
        url = st.ci_url or None
        if self.pushing:
            try:
                with GIT_LOCK:
                    if ghmod.commit_all(self.ws.root, f"AMRFVS report: {st.title} [skip ci]"):
                        ghmod.push(self.ws.root, self.s.github_branch, self.gh_token)
                url = f"https://github.com/{self.s.github_repo}/blob/{self.s.github_branch}/reports/{st.id}.md"
                if self.s.notify_github_issue and self.gh is not None:
                    icon = {"verified": "✅", "partial": "🟡", "failed": "❌"}[st.outcome]
                    issue = self.gh.create_issue(self.s.github_repo, f"{icon} AMRFVS: {st.title} — {msg}", build_report(st, self.s.github_repo))
                    self._event(st, f"Opened GitHub issue {issue}")
            except ghmod.GitHubError as e:
                self._event(st, f"Could not push the report / open an issue: {e}")
        notify(self.s, f"{st.title}: {st.outcome}", msg, url)
        self.store.save(st)
