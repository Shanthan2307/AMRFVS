"""Ground the AI in the real library.

Models often guess how a Mathlib function is called (e.g. `gaussSum χ (-1)` when the second
argument is an additive character), and then no amount of "please fix the error" helps. After a
failed check we look up, in the installed Mathlib, the real signature of every library name the
failing lines use, and for names that do not exist we suggest the closest real ones. The repair
prompt then carries facts instead of guesses.
"""

from __future__ import annotations

import os
import re
from pathlib import Path

from .lean import LeanWorkspace

_IDENT = re.compile(r"(?<![\w.'@])([^\W\d][\w']*(?:\.[^\W\d][\w']*)*)")
_KEYWORDS = set("""
theorem lemma def abbrev noncomputable structure class instance inductive where with fun λ by at
have show from let in if then else match do return open namespace section end variable universe
import set_option Type Sort Prop forall exists sorry calc this deriving extends private protected
true false True False and or not iff rfl simp ring omega linarith norm_num decide exact apply intro
intros rw rewrite refine use constructor cases induction obtain rcases rintro unfold field_simp push_cast
positivity nlinarith aesop tauto trivial contradiction exfalso specialize generalize congr ext funext
using only all_goals any_goals first try repeat case next on_goal hiding renaming local attribute
""".split())
_UNKNOWN = re.compile(r"[Uu]nknown (?:identifier|constant|namespace)\s*[`'‘]([^`'’\s]+)[`'’]")
_BINDERS = re.compile(r"[({\[⦃]\s*([\w' ]+?)\s*:")
_DECL = re.compile(r"\b(?:def|theorem|lemma|abbrev|structure|class|inductive|instance|notation)\s+([\w.'«»]+)")
_MAX_NAMES = 30


def defined_names(code: str) -> set[str]:
    """Names the formalization itself declares or binds (not library names)."""
    out = {m.group(1).split(".")[-1] for m in _DECL.finditer(code)}
    for m in _BINDERS.finditer(code):
        out.update(m.group(1).split())
    return out


def candidate_names(code: str, errors: str) -> list[str]:
    """Library names worth looking up: the ones Lean called unknown, and the names used on the
    source lines that have errors (our error text quotes them after '>')."""
    local = defined_names(code)
    names: list[str] = []

    def add(n: str, reported: bool = False) -> None:
        n = n.strip(".")
        last = n.split(".")[-1]
        if not n or n in names or n[0].isdigit() or n in _KEYWORDS or last in _KEYWORDS:
            return
        if not reported and (n in local or (len(n) <= 2 and "." not in n)):
            return
        names.append(n)

    for m in _UNKNOWN.finditer(errors):  # Lean said so: always look these up, however short
        add(m.group(1), reported=True)
    for line in errors.splitlines():
        line = line.strip()
        if line.startswith(">"):
            for m in _IDENT.finditer(line[1:]):
                add(m.group(1))
    return names[:_MAX_NAMES]


def lookup(ws: LeanWorkspace, names: list[str], opens: list[str], timeout: int = 600) -> dict[str, str | None]:
    """name -> its signature from `#check`, or None if Lean does not know it."""
    if not names:
        return {}
    head = "\n".join([ws.header(), *opens])
    body = "\n".join(f"#check @{n}" for n in names)
    res = ws.check(head + "\n" + body + "\n", timeout)
    first = head.count("\n") + 2  # line number of the first #check
    out: dict[str, str | None] = {n: None for n in names}
    for m in res.messages:
        k = m.line - first
        if 0 <= k < len(names) and m.severity in ("info", "information"):
            out[names[k]] = " ".join(m.text.split())[:500]
    return out


# ------------------------------------------------------------------ name index (for suggestions)

_DECL_LINE = re.compile(
    r"^(?:@\[[^\]]*\]\s*)?(?:(?:private|protected|noncomputable|nonrec|unsafe|partial)\s+)*"
    r"(?:def|theorem|lemma|abbrev|structure|class|inductive|instance)\s+([\w.'«»]+)", re.M)
_NS = re.compile(r"^(namespace|end|section)\s*([\w.«»]*)", re.M)


def _index_path(ws: LeanWorkspace) -> Path:
    return ws.root / ".amrfvs" / "mathlib-names.txt"


def mathlib_names(ws: LeanWorkspace) -> list[str]:
    """Fully qualified declaration names in the installed Mathlib (built once, cached)."""
    src = ws.root / ".lake" / "packages" / "mathlib" / "Mathlib"
    if not src.is_dir():
        return []
    idx = _index_path(ws)
    stamp = str(int((ws.root / "lake-manifest.json").stat().st_mtime)) if (ws.root / "lake-manifest.json").exists() else "0"
    if idx.exists():
        lines = idx.read_text().splitlines()
        if lines and lines[0] == stamp:
            return lines[1:]
    names: set[str] = set()
    for dirpath, _, files in os.walk(src):
        for fn in files:
            if not fn.endswith(".lean"):
                continue
            text = (Path(dirpath) / fn).read_text(errors="replace")
            ns: list[str] = []
            events = sorted([(m.start(), "ns", m) for m in _NS.finditer(text)] +
                            [(m.start(), "decl", m) for m in _DECL_LINE.finditer(text)], key=lambda e: e[0])
            for _, kind, m in events:
                if kind == "ns":
                    if m.group(1) == "namespace" and m.group(2):
                        ns.append(m.group(2))
                    elif m.group(1) == "section":
                        ns.append("")  # sections nest like namespaces but add no prefix
                    elif ns:
                        ns.pop()
                else:
                    n = m.group(1).replace("«", "").replace("»", "")
                    prefix = ".".join(p for p in ns if p)
                    names.add(f"{prefix}.{n}" if prefix and not n.startswith("_root_") else n.replace("_root_.", ""))
    idx.parent.mkdir(parents=True, exist_ok=True)
    idx.write_text(stamp + "\n" + "\n".join(sorted(names)))
    return sorted(names)


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", s.lower())


def suggest(index: list[str], name: str, limit: int = 5) -> list[str]:
    """Real names close to an unknown one: same last component ignoring case and underscores,
    then names whose last component contains it."""
    want = _norm(name.split(".")[-1])
    if len(want) < 3:
        return []
    exact = [n for n in index if _norm(n.split(".")[-1]) == want]
    if len(exact) < limit:
        exact += [n for n in index if want in _norm(n.split(".")[-1]) and n not in exact][: limit * 3]
    exact.sort(key=lambda n: (len(n.split(".")[-1]), len(n)))
    return exact[:limit]


def grounding_text(ws: LeanWorkspace, code: str, errors: str, preamble: str = "", timeout: int = 600) -> str:
    """Facts for the repair prompt, or "" if there is nothing to look up."""
    names = candidate_names(code, errors)
    if not names:
        return ""
    opens = [ln.strip() for ln in preamble.splitlines() if ln.strip().startswith("open ")]
    try:
        sigs = lookup(ws, names, opens, timeout)
    except Exception:
        return ""
    found = [f"  {sigs[n]}" for n in names if sigs.get(n)]
    missing = [n for n in names if not sigs.get(n)]
    lines: list[str] = []
    if found:
        lines.append("Signatures of the names you used, from the installed library (`#check`). "
                     "Call them exactly like this:")
        lines.extend(found)
    if missing:
        index = mathlib_names(ws) if ws.use_mathlib else []
        lines.append("These names do not exist (as written, with the current `open`s). Define them yourself, "
                     "or use a real name:")
        for n in missing:
            alt = suggest(index, n) if index else []
            lines.append(f"  {n}" + (f"  — real names that look related: {', '.join(alt)}" if alt else ""))
    return "\n".join(lines)[:7000]


def library_facts(ws: LeanWorkspace, concepts: list[dict], timeout: int = 600) -> str:
    """Verified Mathlib names for the paper's concepts, for the first formalization prompt.
    `concepts` is [{"concept": "...", "lean_names": [...]}] as guessed by the model; we keep the
    names that exist, add index matches for the concept words, and drop the rest."""
    index = mathlib_names(ws) if ws.use_mathlib else []
    guessed: list[str] = []
    for c in concepts:
        for n in c.get("lean_names", []) or []:
            n = str(n).strip().lstrip("@")
            if n and n not in guessed and re.fullmatch(r"[^\W\d][\w'.]*", n):
                guessed.append(n)
    # index search by concept words ("Gauss sum" -> gaussSum, "Jacobi sum" -> jacobiSum)
    for c in concepts:
        want = _norm(str(c.get("concept", "")))
        if len(want) < 5:
            continue
        hits = [n for n in index if _norm(n.split(".")[-1]) == want]
        for n in sorted(hits, key=len)[:3]:
            if n not in guessed:
                guessed.append(n)
    guessed = guessed[:60]
    try:
        sigs = lookup(ws, guessed, [], timeout)
    except Exception:
        return ""
    lines = [f"  {sigs[n]}" for n in guessed if sigs.get(n)]
    missing = [n for n in guessed if not sigs.get(n)]
    alts: list[str] = []
    for n in missing[:20]:
        alt = suggest(index, n, 3) if index else []
        if alt:
            alts.append(f"  {n} does not exist; real names: {', '.join(alt)}")
    out = []
    if lines:
        out.append("These exist, with these exact signatures:")
        out.extend(lines)
    if alts:
        out.append("Guessed names that do not exist, with real alternatives:")
        out.extend(alts)
    return "\n".join(out)[:9000]
