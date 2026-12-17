"""Persistent job state: one JSON file per paper in <workspace>/.amrfvs/state/."""
from __future__ import annotations

import datetime as dt
import json
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path

THEOREM_KINDS = {"theorem", "lemma", "proposition", "corollary", "claim"}

# Paper stages
NEW, EXTRACTING, FORMALIZING, AWAITING_APPROVAL, PROVING, ASSEMBLING, PUBLISHING, DONE, ERROR = (
    "new", "extracting", "formalizing", "awaiting_approval", "proving", "assembling", "publishing", "done", "error",
)

# Item statuses
ITEM_LABELS = {
    "pending": "pending",
    "formalized": "statement ready for review",
    "formalization_failed": "could not be formalized",
    "rejected": "statement rejected by researcher",
    "approved": "approved, waiting to be proved",
    "verified": "proved and verified",
    "conditional": "proved, but relies on an unproven earlier result",
    "unchecked": "proof written, waiting for CI",
    "failed": "not proved",
}


def now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


@dataclass
class Item:
    id: str
    kind: str
    label: str
    statement_tex: str
    proof_tex: str = ""
    depends_on: list[str] = field(default_factory=list)
    lean_name: str = ""
    lean_code: str = ""  # definitions: full code; theorems: header without `:=`
    back_translation: str = ""
    fidelity: str = "unchecked"  # faithful | suspect | unchecked
    fidelity_notes: str = ""
    status: str = "pending"
    status_note: str = ""
    helpers: str = ""
    proof: str = ""
    attempts: int = 0
    history: list[dict] = field(default_factory=list)
    reflections: list[str] = field(default_factory=list)
    ci_status: str = ""  # verified | unproven | untrusted | build_error | ""
    failure_category: str = ""
    failure_summary: str = ""
    failure_details: str = ""

    @property
    def is_theorem(self) -> bool:
        return self.kind in THEOREM_KINDS

    @property
    def approved(self) -> bool:
        return self.status not in ("pending", "formalized", "formalization_failed", "rejected")


@dataclass
class PaperState:
    id: str  # Lean module name, also the job id
    title: str
    source: str  # file path or "chat"
    stage: str = NEW
    namespace: str = ""
    preamble: str = ""
    formalization_notes: str = ""
    items: list[Item] = field(default_factory=list)
    approved_by: str = ""
    line_map: list[list] = field(default_factory=list)  # [start, end, item_id] in the published file
    ci_rounds: int = 0
    ci_url: str = ""
    ci_conclusion: str = ""
    ci_excerpt: str = ""
    outcome: str = ""  # verified | partial | failed | ""
    error: str = ""
    resume_stage: str = ""
    report_path: str = ""
    log: list[dict] = field(default_factory=list)
    created: str = field(default_factory=now)
    updated: str = field(default_factory=now)

    def item(self, item_id: str) -> Item | None:
        return next((i for i in self.items if i.id == item_id), None)

    @property
    def theorems(self) -> list[Item]:
        return [i for i in self.items if i.is_theorem]

    def counts(self) -> dict[str, int]:
        c: dict[str, int] = {}
        for i in self.items:
            c[i.status] = c.get(i.status, 0) + 1
        return c

    def to_json(self) -> str:
        return json.dumps(asdict(self), indent=2, ensure_ascii=False)

    @classmethod
    def from_dict(cls, d: dict) -> "PaperState":
        item_fields = {f.name for f in fields(Item)}
        items = [Item(**{k: v for k, v in it.items() if k in item_fields}) for it in d.get("items", [])]
        known = {f.name for f in fields(cls)} - {"items"}
        st = cls(**{k: v for k, v in d.items() if k in known})
        st.items = items
        return st


class StateStore:
    def __init__(self, state_dir: Path):
        self.dir = state_dir

    def path(self, paper_id: str) -> Path:
        return self.dir / f"{paper_id}.json"

    def text_path(self, paper_id: str) -> Path:
        return self.dir / f"{paper_id}.paper.txt"

    def exists(self, paper_id: str) -> bool:
        return self.path(paper_id).exists()

    def save(self, st: PaperState) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        st.updated = now()
        tmp = self.path(st.id).with_suffix(".tmp")
        tmp.write_text(st.to_json())
        tmp.replace(self.path(st.id))

    def load(self, paper_id: str) -> PaperState:
        p = self.path(paper_id)
        if not p.exists():
            raise KeyError(f"no job for paper {paper_id!r}")
        return PaperState.from_dict(json.loads(p.read_text()))

    def list(self) -> list[PaperState]:
        if not self.dir.exists():
            return []
        out = []
        for p in sorted(self.dir.glob("*.json")):
            try:
                out.append(PaperState.from_dict(json.loads(p.read_text())))
            except Exception:
                continue
        return sorted(out, key=lambda s: s.updated, reverse=True)

    def save_text(self, paper_id: str, text: str) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        self.text_path(paper_id).write_text(text)

    def load_text(self, paper_id: str) -> str:
        return self.text_path(paper_id).read_text()
