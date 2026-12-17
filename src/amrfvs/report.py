"""The human-readable verification report for one paper."""
from __future__ import annotations

from .prompts import FAILURE_CATEGORIES
from .state import ITEM_LABELS, PaperState

ICON = {
    "verified": "✅",
    "conditional": "🟡",
    "unchecked": "⏳",
    "failed": "❌",
    "formalization_failed": "⛔",
    "rejected": "🚫",
    "formalized": "📝",
    "approved": "⏳",
    "pending": "…",
}


def headline(st: PaperState) -> str:
    th = [i for i in st.theorems]
    ok = sum(i.status == "verified" for i in th)
    if st.stage == "awaiting_approval":
        return f"{len([i for i in st.items if i.status == 'formalized'])} statements are ready for your review"
    if st.stage == "error":
        return f"stopped with an error: {st.error}"
    if not th:
        return "no theorems found"
    return f"{ok} of {len(th)} results fully verified"


def build_report(st: PaperState, repo: str = "") -> str:
    L: list[str] = []
    L.append(f"# AMRFVS report: {st.title}")
    L.append("")
    L.append(f"- **Paper id:** `{st.id}`  ")
    L.append(f"- **Source:** {st.source}  ")
    L.append(f"- **Result:** {headline(st)}  ")
    if st.ci_url:
        L.append(f"- **GitHub CI:** [{st.ci_conclusion or 'running'}]({st.ci_url})  ")
    if repo:
        L.append(f"- **Lean file:** `AMRFVS/Papers/{st.id}.lean` in `{repo}`  ")
    appr = {"researcher": "approved by the researcher", "auto": "**auto-approved — not reviewed by a human**"}
    if st.approved_by:
        L.append(f"- **Statements:** {appr.get(st.approved_by, st.approved_by)}  ")
    L.append(f"- **Updated:** {st.updated}")
    L.append("")
    L.append("## Results")
    L.append("")
    L.append("| | Item | Lean name | Status | Attempts | Statement check |")
    L.append("|---|---|---|---|---|---|")
    for it in st.items:
        fid = {"faithful": "faithful", "suspect": "⚠️ suspect", "unchecked": "—"}.get(it.fidelity, it.fidelity)
        if not it.is_theorem and it.approved:
            icon, label = "📘", "definition (locked)"
        else:
            icon, label = ICON.get(it.status, ""), ITEM_LABELS.get(it.status, it.status)
        L.append(
            f"| {icon} | {it.label or it.id} | `{it.lean_name or '-'}` | "
            f"{label} | {it.attempts or ''} | {fid} |"
        )
    L.append("")
    L.append(
        "✅ = proved and checked by the Lean kernel with only the standard axioms. "
        "🟡 = this proof is complete, but it uses an earlier result that is not proved yet."
    )

    problems = [i for i in st.items if i.status in ("failed", "formalization_failed", "conditional") or i.fidelity == "suspect"]
    if problems:
        L.append("")
        L.append("## What needs a human")
        for it in problems:
            L.append("")
            L.append(f"### {it.label or it.id} — {ITEM_LABELS.get(it.status, it.status)}")
            if it.status == "formalization_failed":
                L.append(f"Could not be stated in Lean: {it.status_note}")
            if it.fidelity == "suspect":
                L.append(f"**The formal statement may not match the paper.** {it.fidelity_notes}")
                if it.back_translation:
                    L.append(f"\nLean statement says: _{it.back_translation}_")
            if it.status == "conditional":
                L.append(f"Proof complete, but depends on unproven results. {it.status_note}")
            if it.status == "failed":
                cat = FAILURE_CATEGORIES.get(it.failure_category, it.failure_category)
                if cat:
                    L.append(f"**Diagnosis:** {cat}.")
                if it.failure_summary:
                    L.append(f"\n{it.failure_summary}")
                if it.failure_details:
                    L.append(f"\n{it.failure_details}")
                if it.history and it.history[-1].get("errors"):
                    L.append("\n<details><summary>Last Lean errors</summary>\n\n```\n" + it.history[-1]["errors"][:3000] + "\n```\n</details>")

    L.append("")
    L.append("## Locked statements")
    L.append("")
    L.append("These are the formal statements that were proved. The AI cannot change them after approval.")
    L.append("")
    L.append("```lean")
    if st.preamble:
        L.append(st.preamble)
        L.append("")
    for it in st.items:
        if it.approved and it.lean_code:
            L.append(f"-- {it.label or it.id}")
            L.append(it.lean_code)
            L.append("")
    L.append("```")
    if st.formalization_notes:
        L.append("")
        L.append("### Modelling notes from the formalizer")
        L.append("")
        L.append(st.formalization_notes)
    if st.ci_excerpt and st.ci_conclusion not in ("", "success"):
        L.append("")
        L.append("<details><summary>CI log excerpt</summary>\n\n```\n" + st.ci_excerpt[-4000:] + "\n```\n</details>")
    return "\n".join(L) + "\n"
