"""AMRFVS as an MCP server.

Lets a chat assistant (Claude Desktop, Claude Code, Cursor, ChatGPT, ...) start verification
jobs on papers it already has in context, review/approve the Lean statements with the
researcher, follow progress, and fetch the final report.

Long work runs in background threads; tools return immediately with a paper id to poll.
"""
from __future__ import annotations

import hmac
import threading
import traceback
from pathlib import Path
from urllib.parse import parse_qs

import anyio
from mcp.server.mcpserver import MCPServer

from . import __version__, guard_core
from . import config as cfg
from .ingest import PAPER_EXTS, find_papers
from .lean import LeanUnavailable, LeanWorkspace, format_errors
from .providers import LLMError
from .report import build_report
from .service import build_pipeline, statements_for_review, summarize
from .state import AWAITING_APPROVAL, DONE, ERROR, StateStore

INSTRUCTIONS = """AMRFVS (Automated Mathematical Research and Formal Verification System) formally
verifies mathematical papers in Lean 4. Workflow:
1. verify_paper(paper_text=..., title=...) — pass the full text of a paper from the chat
   (or paper_path for a file in the researcher's papers folder). Returns a paper_id at once.
2. job_status(paper_id) — poll. Stages: extracting → formalizing → awaiting_approval →
   proving → assembling → publishing (GitHub CI) → done.
3. At awaiting_approval call review_statements(paper_id), show the researcher each Lean
   statement next to the paper's statement (highlight fidelity == "suspect"), and only call
   approve_statements with the ids the researcher explicitly approves. Never approve on your
   own unless the researcher told you to.
4. When done, get_report(paper_id) gives the full markdown report and GitHub links.
check_lean(code) compiles a Lean snippet in the researcher's Mathlib project.
Proofs are only called verified when the Lean kernel accepted them with standard axioms."""

server = MCPServer(name="amrfvs", title="AMRFVS — papers to verified Lean 4", instructions=INSTRUCTIONS, version=__version__)

_threads: dict[str, threading.Thread] = {}
_lock = threading.Lock()


def _settings() -> cfg.Settings:
    if not cfg.is_configured():
        raise ValueError("AMRFVS is not set up on this computer. Ask the researcher to run `amrfvs init` in a terminal.")
    return cfg.load_settings()


def _store(s: cfg.Settings) -> StateStore:
    return StateStore(LeanWorkspace(s.workspace_path).state_dir)


def _running(paper_id: str) -> bool:
    t = _threads.get(paper_id)
    return bool(t and t.is_alive())


def _start(paper_id: str, fn) -> None:
    def target() -> None:
        try:
            fn()
        except Exception as e:  # make sure a crash is visible in job_status
            try:
                s = _settings()
                store = _store(s)
                st = store.load(paper_id)
                st.resume_stage, st.stage, st.error = st.stage, ERROR, f"internal error: {e}"
                st.log.append({"t": "", "stage": ERROR, "msg": traceback.format_exc()[-1500:]})
                store.save(st)
            except Exception:
                pass

    with _lock:
        if _running(paper_id):
            raise ValueError(f"a job for {paper_id} is already running")
        t = threading.Thread(target=target, name=f"amrfvs-{paper_id}", daemon=True)
        _threads[paper_id] = t
        t.start()


def _resolve_paper_path(s: cfg.Settings, paper_path: str) -> Path:
    """Only files inside the configured papers folder may be read (protects the rest of the disk)."""
    p = Path(paper_path).expanduser()
    roots = [Path(s.papers_dir).expanduser().resolve()] if s.papers_dir else []
    if not p.is_absolute() and roots:
        p = roots[0] / p
    p = p.resolve()
    if not roots or not any(p == r or r in p.parents for r in roots):
        raise ValueError(
            "paper_path must be inside the researcher's papers folder"
            + (f" ({roots[0]})" if roots else " (not configured; pass paper_text instead)")
        )
    if p.suffix.lower() not in PAPER_EXTS or not p.is_file():
        raise ValueError(f"not a paper file: {p.name}")
    return p


# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------

@server.tool()
def setup_status() -> dict:
    """Show whether AMRFVS is configured on this computer (AI provider, GitHub repo, Lean). No secrets."""
    if not cfg.is_configured():
        return {"configured": False, "next_step": "The researcher must run `amrfvs init` in a terminal."}
    s = cfg.load_settings()
    key, _ = cfg.get_ai_key(s)
    tok, _ = cfg.get_github_token()
    return {
        "configured": True,
        "ai": f"{s.provider}:{s.model}",
        "ai_key": "set" if key else "missing",
        "github_repo": s.github_repo or None,
        "github_token": "set" if tok else "missing",
        "lean_mode": s.lean_mode,
        "mathlib": s.use_mathlib,
        "papers_folder": s.papers_dir or None,
    }


@server.tool()
def list_papers() -> dict:
    """List paper files (.tex .pdf .md .txt) in the researcher's papers folder."""
    s = _settings()
    if not s.papers_dir:
        return {"papers": [], "note": "No papers folder configured; pass paper_text to verify_paper instead."}
    root = Path(s.papers_dir).expanduser()
    return {"folder": str(root), "papers": [str(p.relative_to(root)) for p in find_papers(root)]}


@server.tool()
def verify_paper(
    paper_text: str = "",
    title: str = "",
    paper_path: str = "",
    auto_approve_statements: bool = False,
    restart: bool = False,
) -> dict:
    """Start verifying a paper in the background and return its paper_id.

    Give either paper_text (the full text/LaTeX of a paper the user shared in the chat) or
    paper_path (a file in the researcher's papers folder, see list_papers). Set
    auto_approve_statements only if the researcher explicitly said not to review statements.
    Then poll job_status(paper_id).
    """
    s = _settings()
    if not paper_text.strip() and not paper_path:
        raise ValueError("give paper_text or paper_path")
    pipe = build_pipeline(s)
    if paper_text.strip():
        st = pipe.create(paper_text=paper_text, title=title or None, restart=restart)
    else:
        st = pipe.create(paper_path=_resolve_paper_path(s, paper_path), title=title or None, restart=restart)
    if st.stage == DONE and not restart:
        return {**summarize(st, include_items=False), "note": "Already processed. Pass restart=true to run again."}
    if _running(st.id):
        return {**summarize(st, include_items=False), "note": "Already running."}
    if st.stage == AWAITING_APPROVAL and not auto_approve_statements:
        return {**summarize(st, include_items=False), "note": "Waiting for statement approval: call review_statements."}
    _start(st.id, lambda: pipe.run(pipe.store.load(st.id), auto_approve=auto_approve_statements))
    return {"paper_id": st.id, "title": st.title, "started": True,
            "next": "Poll job_status(paper_id). Formalizing takes a few minutes; proving can take much longer."}


@server.tool()
def job_status(paper_id: str) -> dict:
    """Progress of one paper: stage, per-result status, recent events, CI link."""
    s = _settings()
    st = _store(s).load(paper_id)
    out = summarize(st)
    out["running"] = _running(paper_id)
    if st.stage == AWAITING_APPROVAL:
        out["next"] = "Call review_statements and ask the researcher which statements to approve."
    elif st.stage == ERROR:
        out["next"] = "Fix the error (often a key, token or Lean setup issue), then call resume_job."
    return out


@server.tool()
def list_jobs() -> list[dict]:
    """All papers AMRFVS has worked on, newest first."""
    s = _settings()
    return [{**summarize(st, include_items=False), "running": _running(st.id)} for st in _store(s).list()]


@server.tool()
def review_statements(paper_id: str) -> dict:
    """The Lean statements waiting for approval, each next to the paper's statement and a
    back-translation. fidelity == "suspect" means the AI referee thinks the meaning may differ."""
    s = _settings()
    st = _store(s).load(paper_id)
    if st.stage != AWAITING_APPROVAL:
        return {"stage": st.stage, "note": "This paper is not waiting for approval."}
    failed = [{"id": i.id, "label": i.label, "reason": i.status_note} for i in st.items if i.status == "formalization_failed"]
    return {
        "paper_id": st.id,
        "preamble": st.preamble,
        "statements": statements_for_review(st),
        "could_not_formalize": failed,
        "formalizer_notes": st.formalization_notes,
    }


@server.tool()
def approve_statements(
    paper_id: str, approve_ids: list[str] | None = None, reject_ids: list[str] | None = None, approve_all: bool = False
) -> dict:
    """Lock the statements the researcher approved and continue proving in the background.
    approve_all approves the statements the fidelity check found faithful; statements flagged as
    suspect are locked only if their ids are in approve_ids (show them to the researcher first).
    Statements neither approved nor listed are treated as rejected. Only call this with the
    researcher's explicit decision."""
    s = _settings()
    if not approve_all and not approve_ids:
        raise ValueError("pass approve_ids, or approve_all=true if the researcher approved everything")
    pipe = build_pipeline(s)
    st = pipe.store.load(paper_id)
    ids = None
    if approve_all and approve_ids:
        ids = [i.id for i in st.items if i.status == "formalized" and i.fidelity != "suspect"] + list(approve_ids)
    elif not approve_all:
        ids = list(approve_ids or [])
    pipe.approve(st, approve_ids=ids, reject_ids=reject_ids or [])
    _start(paper_id, lambda: pipe.run(pipe.store.load(paper_id)))
    return {"paper_id": paper_id, "locked": sum(i.approved for i in st.items), "next": "Proving started; poll job_status."}


@server.tool()
def resume_job(paper_id: str) -> dict:
    """Retry a job that stopped with an error, from the stage where it stopped."""
    s = _settings()
    pipe = build_pipeline(s)
    st = pipe.store.load(paper_id)
    if st.stage == DONE:
        return {"note": "Already finished. Use verify_paper(..., restart=true) to run again."}
    _start(paper_id, lambda: pipe.run(pipe.store.load(paper_id)))
    return {"paper_id": paper_id, "resumed": True}


@server.tool()
def get_report(paper_id: str) -> str:
    """The full markdown verification report for a paper."""
    s = _settings()
    return build_report(_store(s).load(paper_id), s.github_repo)


@server.tool()
async def check_lean(code: str) -> dict:
    """Compile a Lean 4 snippet in the researcher's project (Mathlib available if configured).
    Returns errors and `#print axioms` results. Metaprogramming, #eval and IO are refused."""
    s = _settings()
    viol = guard_core.scan(code, allow_sorry=True)
    if viol:
        return {"ok": False, "refused": viol}
    ws = LeanWorkspace(s.workspace_path, s.use_mathlib)
    try:
        res = await anyio.to_thread.run_sync(lambda: ws.check(code, min(s.lean_timeout_seconds, 600)))
    except LeanUnavailable as e:
        return {"ok": False, "error": str(e)}
    return {
        "ok": res.ok,
        "errors": format_errors(res.messages, code) or None,
        "warnings": [m.text for m in res.messages if m.severity == "warning"][:10],
        "axioms": res.axioms,
    }


@server.prompt()
def verify_papers_prompt() -> str:
    """Verify the papers shared in this conversation with AMRFVS."""
    from .cli import CHAT_PROMPT

    return CHAT_PROMPT


# ---------------------------------------------------------------------------
# Transports
# ---------------------------------------------------------------------------

def run_stdio() -> None:
    server.run()


class TokenAuth:
    """Requires `Authorization: Bearer <token>` or `?token=<token>` on every HTTP request."""

    def __init__(self, app, token: str):
        self.app, self.token = app, token

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            headers = {k.decode().lower(): v.decode() for k, v in scope.get("headers", [])}
            q = parse_qs(scope.get("query_string", b"").decode())
            given_header = headers.get("authorization", "")
            given_query = (q.get("token") or [""])[0]
            ok = hmac.compare_digest(given_header, f"Bearer {self.token}") or (
                bool(given_query) and hmac.compare_digest(given_query, self.token)
            )
            if not ok:
                await send({"type": "http.response.start", "status": 401,
                            "headers": [(b"content-type", b"text/plain")]})
                await send({"type": "http.response.body", "body": b"AMRFVS: missing or wrong token\n"})
                return
        await self.app(scope, receive, send)


def run_http(host: str, port: int, token: str) -> None:
    import uvicorn
    from mcp.server.transport_security import TransportSecuritySettings

    app = server.streamable_http_app(
        streamable_http_path="/mcp",
        # The token check replaces DNS-rebinding protection, which would block tunnel hostnames.
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
        host=host,
        max_request_body_size=32 * 1024 * 1024,  # papers can be large
    )
    uvicorn.run(TokenAuth(app, token), host=host, port=port, log_level="warning")
