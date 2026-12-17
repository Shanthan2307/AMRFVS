#!/usr/bin/env python3
"""AMRFVS guard: the anti-cheat checks that decide whether a proof really counts.

This file is used in two places:
  * imported by the amrfvs package for local checks, and
  * copied into the Lean workspace as scripts/amrfvs_guard.py and run by GitHub CI
    (`python3 scripts/amrfvs_guard.py --ci`).

It must therefore only use the Python standard library.

What it enforces:
  1. Locked statements: every theorem statement the researcher approved must appear,
     unchanged, in the Lean file. The AI may only change proofs.
  2. No escape hatches in proofs: sorry, admit, new axioms, native_decide,
     implemented_by/extern, unsafe, kernel-skipping options, compile-time code execution.
  3. Axiom audit: `#print axioms` on every theorem. Only Lean's three standard axioms
     (propext, Classical.choice, Quot.sound) are allowed. sorryAx means "unproven".
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path

ALLOWED_AXIOMS = {"propext", "Classical.choice", "Quot.sound"}
SORRY_AXIOM = "sorryAx"
LOCK_FILE = "amrfvs.lock.json"
AUDIT_FILE = "AMRFVSAudit.lean"
RESULT_PREFIX = "AMRFVS-RESULT "

SORRY_RULES = [
    (r"\bsorry\b", "`sorry` (unproven placeholder)"),
    (r"\badmit\b", "`admit` (unproven placeholder)"),
]

FORBIDDEN_RULES = [
    (r"(?m)^\s*(?:@\[[^\]]*\]\s*)?(?:private\s+|protected\s+)?axiom\b", "a new `axiom` declaration"),
    (r"\bnative_decide\b", "`native_decide` (trusts compiled code instead of the kernel)"),
    (r"\bimplemented_by\b", "`implemented_by`"),
    (r"@\[\s*extern\b", "`@[extern]`"),
    (r"\bunsafe\b", "`unsafe`"),
    (r"skipKernelTC|\bdebug\.", "a kernel/debug option"),
    (r"#eval\b|\brun_cmd\b|\brun_tac\b|\brun_elab\b|\brun_meta\b", "compile-time code execution"),
    (r"\bofReduceBool\b", "`Lean.ofReduceBool`"),
    # Custom elaborators/simprocs/initializers run arbitrary code while Lean compiles the file.
    # Generated mathematics never needs them, and they are the way a malicious paper could try
    # to make AMRFVS execute code on your machine, so they are refused everywhere.
    (
        r"(?m)^\s*(?:@\[[^\]]*\]\s*)?(?:scoped\s+|local\s+)?"
        r"(?:elab|elab_rules|macro|macro_rules|syntax|declare_syntax_cat|simproc|dsimproc|initialize|builtin_initialize)\b",
        "metaprogramming (custom elaborators, macros, syntax or simprocs)",
    ),
    (r"@\[[^\]]*\b(?:tactic|command_elab|term_elab|init|builtin_init|env_extension|simproc)\b", "metaprogramming attributes"),
    (r"\b(?:IO|System)\.", "`IO`/`System` calls"),
]

# Extra rules for helper declarations the AI adds before a locked theorem. Anything that
# could change how the locked statement is parsed or elaborated is not allowed.
HELPER_RULES = [
    (
        r"(?m)^\s*(?:@\[[^\]]*\]\s*)?(?:scoped\s+|local\s+)?"
        r"(?:instance|notation|infix|infixl|infixr|prefix|postfix|macro|macro_rules|syntax|elab|elab_rules|attribute)\b",
        "helpers may not add instances, notation, macros, syntax or attributes",
    ),
    (r"@\[[^\]]*\binstance\b", "helpers may not add instances"),
    (r"(?m)^\s*open\b", "helpers may not `open` namespaces (use full names)"),
    (r"(?m)^\s*(?:namespace|section|end)\b", "helpers may not open or close namespaces/sections"),
]


def strip_comments(code: str) -> str:
    """Remove Lean comments (`-- ...` and nested `/- ... -/`), keeping string literals."""
    out: list[str] = []
    i, n, depth = 0, len(code), 0
    in_str = False
    while i < n:
        c = code[i]
        nxt = code[i + 1] if i + 1 < n else ""
        if depth == 0 and in_str:
            out.append(c)
            if c == "\\" and i + 1 < n:
                out.append(nxt)
                i += 2
                continue
            if c == '"':
                in_str = False
            i += 1
            continue
        if c == "/" and nxt == "-":
            depth += 1
            i += 2
            continue
        if depth > 0:
            if c == "-" and nxt == "/":
                depth -= 1
                i += 2
            else:
                if c == "\n":
                    out.append("\n")
                i += 1
            continue
        if c == "-" and nxt == "-":
            j = code.find("\n", i)
            i = n if j == -1 else j
            continue
        if c == '"':
            in_str = True
        out.append(c)
        i += 1
    return "".join(out)


def normalize_ws(s: str) -> str:
    return " ".join(s.split())


def scan(code: str, *, helpers: bool = False, allow_sorry: bool = False) -> list[str]:
    """Return a list of human-readable violations found in `code`."""
    text = strip_comments(code)
    rules = list(FORBIDDEN_RULES)
    if not allow_sorry:
        rules = SORRY_RULES + rules
    if helpers:
        rules += HELPER_RULES
    found: list[str] = []
    for pattern, why in rules:
        if re.search(pattern, text):
            found.append(why)
    return found


def sha256(s: str) -> str:
    return hashlib.sha256(normalize_ws(strip_comments(s)).encode()).hexdigest()


def parse_lean_json(stdout: str) -> list[dict]:
    """Parse `lean --json` output (one JSON object per line); ignore other lines."""
    msgs = []
    for line in stdout.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict) and "severity" in obj:
            msgs.append(obj)
    return msgs


_AX_RE = re.compile(r"^'(?P<name>.+?)' depends on axioms: \[(?P<ax>.*)\]\s*$", re.S)
_NOAX_RE = re.compile(r"^'(?P<name>.+?)' does not depend on any axioms\s*$", re.S)


def parse_axioms(messages: list[dict]) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for m in messages:
        data = str(m.get("data", "")).strip()
        mm = _AX_RE.match(data)
        if mm:
            axs = [a.strip() for a in mm.group("ax").replace("\n", " ").split(",") if a.strip()]
            out[mm.group("name").replace("«", "").replace("»", "")] = axs
            continue
        mm = _NOAX_RE.match(data)
        if mm:
            out[mm.group("name").replace("«", "").replace("»", "")] = []
    return out


def classify_axioms(axioms: list[str]) -> str:
    """'verified' | 'unproven' (depends on sorry) | 'untrusted' (non-standard axiom)."""
    if any(a not in ALLOWED_AXIOMS and a != SORRY_AXIOM for a in axioms):
        return "untrusted"
    if SORRY_AXIOM in axioms:
        return "unproven"
    return "verified"


# ---------------------------------------------------------------------------
# CI entry point
# ---------------------------------------------------------------------------

def ci_main(root: Path) -> int:
    lock_path = root / LOCK_FILE
    if not lock_path.exists():
        print("AMRFVS guard: no lock file, nothing to check.")
        return 0
    lock = json.loads(lock_path.read_text())
    problems: list[str] = []
    theorems: list[tuple[str, str, str]] = []  # (paper, item id, decl)
    imports: list[str] = []

    for module, paper in lock.get("papers", {}).items():
        path = root / paper["file"]
        if not path.exists():
            problems.append(f"{module}: file {paper['file']} is missing")
            continue
        text = path.read_text()
        norm = normalize_ws(strip_comments(text))
        pre = paper.get("preamble", "").strip()
        if pre and normalize_ws(strip_comments(pre)) not in norm:
            problems.append(f"{module}: the locked preamble was changed")
        for st in paper.get("statements", []):
            if normalize_ws(strip_comments(st["statement"])) not in norm:
                problems.append(f"{module}: locked statement of `{st['id']}` was changed or removed")
            if st.get("kind") != "definition":
                theorems.append((module, st["id"], st["decl"]))
        for why in scan(text, allow_sorry=True):
            problems.append(f"{module}: forbidden construct: {why}")
        imports.append(paper["module_path"])

    results = []
    if theorems:
        audit = "".join(f"import {m}\n" for m in imports) + "\n"
        audit += "".join(f"#print axioms {decl}\n" for _, _, decl in theorems)
        (root / AUDIT_FILE).write_text(audit)
        proc = subprocess.run(
            ["lake", "env", "lean", "--json", AUDIT_FILE],
            cwd=root, capture_output=True, text=True,
        )
        msgs = parse_lean_json(proc.stdout)
        errs = [m for m in msgs if m.get("severity") == "error"]
        for e in errs:
            problems.append(f"audit error: {e.get('data')}")
        axioms = parse_axioms(msgs)
        for module, item_id, decl in theorems:
            axs = axioms.get(decl)
            status = "missing" if axs is None else classify_axioms(axs)
            results.append({"paper": module, "id": item_id, "decl": decl, "status": status, "axioms": axs})
            print(RESULT_PREFIX + json.dumps(results[-1]))

    verified = sum(r["status"] == "verified" for r in results)
    lines = ["# AMRFVS verification", "", f"**{verified} / {len(results)}** theorems fully verified by the Lean kernel.", ""]
    lines += ["| Paper | Item | Status | Axioms |", "|---|---|---|---|"]
    icon = {"verified": "✅ verified", "unproven": "⚠️ unproven (sorry)", "untrusted": "❌ untrusted axiom", "missing": "❌ missing"}
    for r in results:
        lines.append(f"| {r['paper']} | `{r['id']}` | {icon[r['status']]} | {', '.join(r['axioms'] or []) or 'none'} |")
    if problems:
        lines += ["", "## Problems", ""] + [f"- {p}" for p in problems]
    summary = "\n".join(lines)
    print(summary)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as fh:
            fh.write(summary + "\n")
    for p in problems:
        print(f"AMRFVS-PROBLEM {p}")
    ok = not problems and all(r["status"] == "verified" for r in results)
    return 0 if ok else 1


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--ci", action="store_true", help="run the full CI check in the current directory")
    ap.add_argument("--root", default=".")
    args = ap.parse_args(argv)
    if args.ci:
        return ci_main(Path(args.root).resolve())
    ap.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
