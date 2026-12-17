"""Reading papers from disk (or from text pasted by a chat assistant)."""
from __future__ import annotations

import re
from pathlib import Path

PAPER_EXTS = {".tex", ".md", ".markdown", ".txt", ".pdf"}


def find_papers(path: Path) -> list[Path]:
    path = path.expanduser()
    if path.is_file():
        return [path] if path.suffix.lower() in PAPER_EXTS else []
    if not path.is_dir():
        return []
    return sorted(p for p in path.rglob("*") if p.is_file() and p.suffix.lower() in PAPER_EXTS and not p.name.startswith("."))


def read_paper(path: Path) -> str:
    if path.suffix.lower() == ".pdf":
        from pypdf import PdfReader

        reader = PdfReader(str(path))
        pages = [(p.extract_text() or "") for p in reader.pages]
        text = "\n\n".join(f"[page {i + 1}]\n{t}" for i, t in enumerate(pages))
        if len(text.strip()) < 200:
            raise ValueError(
                f"{path.name}: almost no text could be extracted from this PDF (it may be scanned). "
                "Export the LaTeX source or a text version and try again."
            )
        return text
    return path.read_text(errors="replace")


def guess_title(text: str, fallback: str) -> str:
    m = re.search(r"\\title\s*(?:\[[^\]]*\])?\s*\{(.+?)\}\s*$", text, re.M | re.S)
    if m:
        return " ".join(re.sub(r"\\[a-zA-Z]+|[{}]", " ", m.group(1)).split())[:120]
    m = re.search(r"^#\s+(.+)$", text, re.M)
    if m:
        return m.group(1).strip()[:120]
    return fallback


def module_name(title: str) -> str:
    """A Lean-safe CamelCase module name, also used as the paper id."""
    words = re.findall(r"[A-Za-z0-9]+", title)
    if title.isupper():  # an all-caps title would give an unreadable id
        words = [w.capitalize() for w in words]
    name = "".join(w[:1].upper() + w[1:] for w in words)[:60] or "Paper"
    if not name[0].isalpha():
        name = "P" + name
    return name
