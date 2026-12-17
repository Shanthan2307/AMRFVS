"""Wiring shared by the CLI and the MCP server."""
from __future__ import annotations

from typing import Callable

from .config import Settings, get_github_token, load_settings
from .github import GitHub
from .pipeline import Pipeline
from .providers import make_llm
from .state import PaperState


def build_pipeline(
    settings: Settings | None = None,
    on_event: Callable[[PaperState, str], None] | None = None,
    need_llm: bool = True,
) -> Pipeline:
    s = settings or load_settings()
    llm = make_llm(s) if need_llm else None
    token, _ = get_github_token()
    gh = GitHub(token) if (token and s.github_repo) else None
    return Pipeline(s, llm, gh=gh, gh_token=token, on_event=on_event)


def summarize(st: PaperState, include_items: bool = True) -> dict:
    """A JSON-friendly view of a job (no paper text, no secrets)."""
    from .report import headline

    out: dict = {
        "paper_id": st.id,
        "title": st.title,
        "stage": st.stage,
        "headline": headline(st),
        "outcome": st.outcome or None,
        "ci_url": st.ci_url or None,
        "ci_conclusion": st.ci_conclusion or None,
        "error": st.error or None,
        "report_path": st.report_path or None,
        "recent_events": [f"{e['t']} {e['msg']}" for e in st.log[-12:]],
    }
    if include_items:
        out["items"] = [
            {
                "id": i.id,
                "label": i.label,
                "kind": i.kind,
                "status": i.status,
                "attempts": i.attempts,
                "fidelity": i.fidelity,
                **({"failure": f"{i.failure_category}: {i.failure_summary}"} if i.failure_category else {}),
            }
            for i in st.items
        ]
    return out


def statements_for_review(st: PaperState) -> list[dict]:
    return [
        {
            "id": i.id,
            "label": i.label,
            "paper_statement": i.statement_tex,
            "lean": i.lean_code,
            "lean_says": i.back_translation,
            "fidelity": i.fidelity,
            "fidelity_notes": i.fidelity_notes,
        }
        for i in st.items
        if i.status == "formalized"
    ]
