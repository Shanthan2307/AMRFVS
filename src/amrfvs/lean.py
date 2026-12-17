"""The Lean workspace: scaffolding the project and checking code with the real Lean compiler."""
from __future__ import annotations

import shutil
import subprocess
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from . import guard_core, templates


class LeanUnavailable(RuntimeError):
    pass


@dataclass
class LeanMessage:
    severity: str
    line: int
    col: int
    end_line: int
    text: str

    @classmethod
    def from_json(cls, m: dict) -> "LeanMessage":
        pos = m.get("pos") or {}
        end = m.get("endPos") or pos
        return cls(
            severity=str(m.get("severity", "error")),
            line=int(pos.get("line", 1)),
            col=int(pos.get("column", 0)),
            end_line=int(end.get("line", pos.get("line", 1))),
            text=str(m.get("data", "")).strip(),
        )


@dataclass
class CheckResult:
    ok: bool
    messages: list[LeanMessage] = field(default_factory=list)
    axioms: dict[str, list[str]] = field(default_factory=dict)
    timed_out: bool = False

    @property
    def errors(self) -> list[LeanMessage]:
        return [m for m in self.messages if m.severity == "error"]


def lean_available() -> bool:
    return shutil.which("lake") is not None and shutil.which("lean") is not None


def local_lean_version() -> str | None:
    if not shutil.which("lean"):
        return None
    try:
        out = subprocess.run(["lean", "--version"], capture_output=True, text=True, timeout=120).stdout
    except Exception:
        return None
    import re

    m = re.search(r"version (\d+\.\d+\.\d+(?:-rc\d+)?)", out)
    return m.group(1) if m else None


class LeanWorkspace:
    def __init__(self, root: Path, use_mathlib: bool = True, branch: str = "main"):
        self.root = Path(root).expanduser().resolve()
        self.use_mathlib = use_mathlib
        self.branch = branch

    # -- layout ---------------------------------------------------------------
    @property
    def papers_dir(self) -> Path:
        return self.root / "AMRFVS" / "Papers"

    @property
    def state_dir(self) -> Path:
        return self.root / ".amrfvs" / "state"

    @property
    def scratch_dir(self) -> Path:
        return self.root / ".amrfvs" / "scratch"

    @property
    def reports_dir(self) -> Path:
        return self.root / "reports"

    @property
    def lock_path(self) -> Path:
        return self.root / guard_core.LOCK_FILE

    def header(self) -> str:
        # autoImplicit off: a typo in a statement must be an error, not a silently
        # universally-quantified new variable.
        return ("import Mathlib\n" if self.use_mathlib else "") + "set_option autoImplicit false"

    def is_scaffolded(self) -> bool:
        return (self.root / "lakefile.toml").exists()

    def deps_ready(self) -> bool:
        if not self.use_mathlib:
            return True
        return (self.root / ".lake" / "packages" / "mathlib").exists()

    # -- scaffolding ----------------------------------------------------------
    def _toolchain(self) -> str:
        if self.use_mathlib:
            try:
                import httpx

                r = httpx.get(
                    "https://raw.githubusercontent.com/leanprover-community/mathlib4/master/lean-toolchain",
                    timeout=30,
                )
                if r.status_code == 200 and r.text.strip().startswith("leanprover/lean4:"):
                    return r.text.strip()
            except Exception:
                pass
        v = local_lean_version()
        return f"leanprover/lean4:v{v}" if v else "leanprover/lean4:stable"

    def scaffold(self) -> list[str]:
        """Create any missing project files. Never overwrites papers or the lock file."""
        created: list[str] = []
        self.root.mkdir(parents=True, exist_ok=True)

        def write(rel: str, content: str, overwrite: bool = False) -> None:
            p = self.root / rel
            if p.exists() and not overwrite:
                return
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(content)
            created.append(rel)

        write("lakefile.toml", templates.LAKEFILE_MATHLIB if self.use_mathlib else templates.LAKEFILE_CORE)
        if not (self.root / "lean-toolchain").exists():
            write("lean-toolchain", self._toolchain() + "\n")
        write(".gitignore", templates.GITIGNORE)
        write("README.md", templates.WORKSPACE_README)
        write(".github/workflows/verify.yml", templates.WORKFLOW.format(branch=self.branch))
        # The guard script is always refreshed so CI and local checks run the same rules.
        write("scripts/amrfvs_guard.py", Path(guard_core.__file__).read_text(), overwrite=True)
        self.papers_dir.mkdir(parents=True, exist_ok=True)
        if not (self.root / "AMRFVS.lean").exists():
            self.update_root_file()
            created.append("AMRFVS.lean")
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.reports_dir.mkdir(parents=True, exist_ok=True)
        return created

    def install_dependencies(self, log: Callable[[str], None] = print) -> None:
        """Fetch Mathlib and its prebuilt cache (several GB; takes a few minutes)."""
        if not lean_available():
            raise LeanUnavailable("Lean is not installed (no `lake` on PATH). Install elan: https://lean-lang.org/install/")
        steps = [["lake", "update"]]
        if self.use_mathlib:
            steps.append(["lake", "exe", "cache", "get"])
        for cmd in steps:
            log(f"$ {' '.join(cmd)}")
            proc = subprocess.Popen(cmd, cwd=self.root, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            assert proc.stdout is not None
            for line in proc.stdout:
                log(line.rstrip())
            if proc.wait() != 0:
                raise RuntimeError(f"`{' '.join(cmd)}` failed in {self.root}")

    # -- papers ---------------------------------------------------------------
    def paper_file(self, module: str) -> Path:
        return self.papers_dir / f"{module}.lean"

    def paper_rel(self, module: str) -> str:
        return str(self.paper_file(module).relative_to(self.root))

    def write_paper(self, module: str, code: str) -> str:
        self.papers_dir.mkdir(parents=True, exist_ok=True)
        self.paper_file(module).write_text(code)
        self.update_root_file()
        return self.paper_rel(module)

    def update_root_file(self) -> None:
        mods = sorted(p.stem for p in self.papers_dir.glob("*.lean")) if self.papers_dir.exists() else []
        body = templates.ROOT_FILE_HEADER + "".join(f"import AMRFVS.Papers.{m}\n" for m in mods)
        (self.root / "AMRFVS.lean").write_text(body)

    # -- checking -------------------------------------------------------------
    def check(self, code: str, timeout: int = 900) -> CheckResult:
        """Compile `code` as a standalone file inside this project (so it sees Mathlib)."""
        if not lean_available():
            raise LeanUnavailable("Lean is not installed (no `lake`/`lean` on PATH).")
        self.scratch_dir.mkdir(parents=True, exist_ok=True)
        f = self.scratch_dir / f"Check_{uuid.uuid4().hex[:12]}.lean"
        f.write_text(code)
        try:
            proc = subprocess.run(
                ["lake", "env", "lean", "--json", str(f)],
                cwd=self.root, capture_output=True, text=True, timeout=timeout,
            )
        except subprocess.TimeoutExpired:
            return CheckResult(
                ok=False,
                messages=[LeanMessage("error", 1, 0, 1, f"Lean timed out after {timeout}s (proof too slow?)")],
                timed_out=True,
            )
        finally:
            f.unlink(missing_ok=True)
        raw = guard_core.parse_lean_json(proc.stdout)
        msgs = [LeanMessage.from_json(m) for m in raw]
        if proc.returncode != 0 and not any(m.severity == "error" for m in msgs):
            detail = (proc.stderr or proc.stdout).strip()[-3000:] or f"lean exited with code {proc.returncode}"
            msgs.append(LeanMessage("error", 1, 0, 1, f"Lean/lake failed: {detail}"))
        return CheckResult(
            ok=not any(m.severity == "error" for m in msgs),
            messages=msgs,
            axioms=guard_core.parse_axioms(raw),
        )


def format_errors(
    messages: list[LeanMessage], code: str, *, line_offset: int = 0, limit: int = 12, max_chars: int = 6000
) -> str:
    """Errors in a compact form the model can act on, with the offending source line."""
    lines = code.splitlines()
    out: list[str] = []
    for m in [m for m in messages if m.severity == "error"][:limit]:
        src = lines[m.line - 1].rstrip() if 0 < m.line <= len(lines) else ""
        out.append(f"line {m.line - line_offset}, col {m.col}: {m.text}\n    > {src.strip()}")
    text = "\n\n".join(out)
    return text[:max_chars]
