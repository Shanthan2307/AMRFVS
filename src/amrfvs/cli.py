"""`amrfvs` command line interface."""
from __future__ import annotations

import json
import secrets
import shutil
import sys
from pathlib import Path
from typing import List, Optional

import typer
from rich.console import Console
from rich.markdown import Markdown
from rich.panel import Panel
from rich.prompt import Confirm, IntPrompt, Prompt
from rich.syntax import Syntax
from rich.table import Table

from . import __version__
from . import config as cfg
from . import github as ghmod
from .ingest import find_papers
from .lean import LeanWorkspace, lean_available, local_lean_version
from .providers import LLMError, make_llm
from .state import AWAITING_APPROVAL, DONE, ERROR, PaperState

app = typer.Typer(
    help="AMRFVS: turn math papers into Lean 4 proofs, repair them automatically, and verify them on GitHub CI.",
    no_args_is_help=True,
    add_completion=False,
    rich_markup_mode="rich",
)
config_app = typer.Typer(help="Show or change settings.", no_args_is_help=True)
app.add_typer(config_app, name="config")
console = Console()

STATUS_STYLE = {
    "verified": "green", "conditional": "yellow", "failed": "red", "formalization_failed": "red",
    "rejected": "dim", "formalized": "cyan", "approved": "cyan", "unchecked": "cyan", "pending": "dim",
}


def _require_config() -> cfg.Settings:
    if not cfg.is_configured():
        console.print("[yellow]AMRFVS is not set up yet. Run [bold]amrfvs init[/bold] first.[/yellow]")
        raise typer.Exit(1)
    return cfg.load_settings()


def _printer(st: PaperState, msg: str) -> None:
    console.print(f"[dim]{st.log[-1]['t'][11:19]}[/dim] [cyan]{st.id}[/cyan] {msg}")


# ---------------------------------------------------------------------------
# init
# ---------------------------------------------------------------------------

@app.command()
def init() -> None:
    """Interactive setup: AI provider + key, GitHub, Lean workspace, notifications."""
    s = cfg.load_settings()
    console.print(Panel.fit(
        "[bold]AMRFVS setup[/bold]\nAutomated Mathematical Research and Formal Verification System\n\n"
        "You will connect an AI provider and GitHub, and choose where the Lean project lives.\n"
        "Keys are stored in your OS keychain (or a private file), never in the project.",
        border_style="cyan",
    ))

    # 1. AI provider --------------------------------------------------------
    console.rule("[bold]1. AI provider")
    ids = list(cfg.PROVIDERS)
    for n, pid in enumerate(ids, 1):
        console.print(f"  [bold]{n}[/bold]. {cfg.PROVIDERS[pid]['label']}")
    default_n = ids.index(s.provider) + 1 if s.provider in ids else 1
    choice = IntPrompt.ask("Choose a provider", default=default_n, choices=[str(i) for i in range(1, len(ids) + 1)], show_choices=False)
    s.provider = ids[choice - 1]
    info = cfg.PROVIDERS[s.provider]
    if s.provider == "custom" or info.get("base_url"):
        s.base_url = Prompt.ask("API base URL", default=s.base_url or info.get("base_url") or "") if s.provider == "custom" else ""
    default_model = s.model if s.provider == cfg.load_settings().provider and s.model else info["model"]
    s.model = Prompt.ask("Model name", default=default_model or None)
    if info["kind"] == "anthropic":
        s.effort = Prompt.ask("Reasoning effort", default=s.effort or "high", choices=["low", "medium", "high", "xhigh", "max"])
    key, src = cfg.get_ai_key(s)
    if info.get("key"):
        if key and src.startswith("$"):
            console.print(f"Using the key from [bold]{src}[/bold].")
        else:
            hint = " (press Enter to keep the stored key)" if key else ""
            if info["kind"] == "anthropic" and not key:
                hint = " (or press Enter to use your `ant auth login` sign-in)"
            new = Prompt.ask(f"Paste your {info['label']} API key{hint}", password=True, default="", show_default=False)
            if new.strip():
                where = cfg.set_secret(cfg.SECRET_AI, new.strip())
                console.print(f"[green]Key saved to {where}.[/green]")
    if Confirm.ask("Send a tiny test request to check the AI connection?", default=True):
        try:
            reply = make_llm(s).complete("You are a connectivity check.", "Reply with exactly: OK")
            console.print(f"[green]AI connection works[/green] ({s.provider}:{s.model} replied {reply.strip()[:40]!r}).")
        except LLMError as e:
            console.print(f"[red]AI check failed:[/red] {e}\nYou can fix it later with `amrfvs init` or `amrfvs config set`.")

    # 2. GitHub ---------------------------------------------------------------
    console.rule("[bold]2. GitHub")
    token, tsrc = cfg.get_github_token()
    login = None
    if token:
        try:
            login = ghmod.GitHub(token).whoami()
        except ghmod.GitHubError:
            token = None
    if token and login and Confirm.ask(f"Use the GitHub account [bold]{login}[/bold] (from {tsrc})?", default=True):
        pass
    else:
        console.print(
            "Create a token at https://github.com/settings/tokens\n"
            "  • classic token: scopes [bold]repo[/bold] and [bold]workflow[/bold]\n"
            "  • fine-grained token: Contents, Workflows, Issues = read/write; Actions = read; "
            "Administration = read/write (only to let AMRFVS create the repo)\n"
            "Leave empty to skip GitHub (proofs are then only checked on this computer)."
        )
        new = Prompt.ask("Paste your GitHub token", password=True, default="", show_default=False).strip()
        token, login = None, None
        if new:
            try:
                login = ghmod.GitHub(new).whoami()
                cfg.set_secret(cfg.SECRET_GITHUB, new)
                token = new
                console.print(f"[green]Connected as {login}.[/green]")
            except ghmod.GitHubError as e:
                console.print(f"[red]{e}[/red]")
    if token and login:
        s.github_repo = Prompt.ask("Repository for the Lean proofs (owner/name)", default=s.github_repo or f"{login}/amrfvs-proofs")
        s.auto_push = True
        gh = ghmod.GitHub(token)
        repo = gh.get_repo(s.github_repo)
        if repo is None:
            if Confirm.ask(f"[bold]{s.github_repo}[/bold] does not exist. Create it as a [bold]private[/bold] repository?", default=True):
                gh.create_repo(s.github_repo, private=True)
                console.print(f"[green]Created https://github.com/{s.github_repo}[/green]")
            else:
                s.auto_push = False
        elif not repo.get("private"):
            console.print("[yellow]Note: this repository is public; your Lean files and reports will be visible to everyone.[/yellow]")
    else:
        s.github_repo, s.auto_push = "", False

    # 3. Folders & Lean -------------------------------------------------------
    console.rule("[bold]3. Folders and Lean")
    s.workspace = Prompt.ask("Where should the Lean project (the git repo) live?", default=s.workspace)
    s.papers_dir = Prompt.ask("Folder that holds your papers (.tex, .pdf, .md, .txt) — optional", default=s.papers_dir or "")
    s.use_mathlib = Confirm.ask("Use Mathlib (needed for almost all real mathematics)?", default=s.use_mathlib)
    if lean_available():
        console.print(f"Lean {local_lean_version() or ''} found: every proof attempt will be checked locally, then on GitHub CI.")
        s.lean_mode = "local"
    else:
        console.print(
            "[yellow]Lean is not installed on this computer.[/yellow] AMRFVS will use GitHub CI as the checker "
            "(slower: minutes per round instead of seconds).\nTo install Lean later: "
            "https://lean-lang.org/install/ , then run `amrfvs config set lean_mode local`."
        )
        s.lean_mode = "ci"
        s.max_ci_rounds = max(s.max_ci_rounds, 5)

    # 4. Notifications --------------------------------------------------------
    console.rule("[bold]4. Notifications")
    if sys.platform == "darwin":
        s.notify_desktop = Confirm.ask("Show desktop notifications?", default=s.notify_desktop)
    s.notify_webhook = Prompt.ask("Slack/Discord/Teams webhook URL (optional)", default=s.notify_webhook or "")
    if s.github_repo:
        s.notify_github_issue = Confirm.ask("Open a GitHub issue with the report when a paper finishes (GitHub emails you)?", default=s.notify_github_issue)

    path = cfg.save_settings(s)
    console.print(f"[green]Settings saved to {path}[/green]")

    # 5. Workspace ------------------------------------------------------------
    console.rule("[bold]5. Lean workspace")
    _setup_workspace(s, token)
    console.print(Panel.fit(
        "[bold green]AMRFVS is ready.[/bold green]\n\n"
        f"Verify your papers:     [bold]amrfvs verify {s.papers_dir or '<folder-or-file>'}[/bold]\n"
        "Check the setup:        [bold]amrfvs doctor[/bold]\n"
        "Use it from ChatGPT/Claude: [bold]amrfvs connect[/bold]",
        border_style="green",
    ))


def _setup_workspace(s: cfg.Settings, token: str | None) -> None:
    ws = LeanWorkspace(s.workspace_path, s.use_mathlib, s.github_branch)
    if s.github_repo and token and not ws.root.exists():
        gh = ghmod.GitHub(token)
        repo = gh.get_repo(s.github_repo)
        if repo and repo.get("size", 0) > 0:
            console.print(f"Cloning {s.github_repo} into {ws.root} ...")
            ghmod.clone_into(s.github_repo, ws.root, token)
    created = ws.scaffold()
    ghmod.ensure_git_repo(ws.root, s.github_repo or None, s.github_branch)
    if created:
        console.print("Created: " + ", ".join(created))
    if s.use_mathlib and lean_available() and not ws.deps_ready():
        if Confirm.ask("Download Mathlib and its prebuilt cache now? (about 5 GB, usually 5–15 minutes)", default=True):
            ws.install_dependencies(lambda line: console.print(f"[dim]{line}[/dim]"))
        else:
            console.print("Later, run: [bold]amrfvs setup-lean[/bold]")
    if s.github_repo and token and s.auto_push:
        if ghmod.commit_all(ws.root, "AMRFVS: set up Lean workspace"):
            ghmod.push(ws.root, s.github_branch, token)
            console.print(f"[green]Pushed the workspace to https://github.com/{s.github_repo}[/green]")


@app.command("setup-lean")
def setup_lean() -> None:
    """(Re)create the Lean workspace files and download Mathlib."""
    s = _require_config()
    token, _ = cfg.get_github_token()
    _setup_workspace(s, token)


# ---------------------------------------------------------------------------
# verify / approve / resume
# ---------------------------------------------------------------------------

def _show_statements(st: PaperState) -> None:
    for it in [i for i in st.items if i.status == "formalized"]:
        flag = "[green]faithful[/green]" if it.fidelity == "faithful" else "[bold yellow]⚠ suspect[/bold yellow]" if it.fidelity == "suspect" else ""
        console.rule(f"[bold]{it.label}[/bold]  [dim]({it.id})[/dim]  {flag}", align="left")
        console.print("[bold]Paper:[/bold] " + it.statement_tex.strip())
        console.print(Syntax(it.lean_code, "lean", theme="ansi_dark", word_wrap=True))
        if it.back_translation:
            console.print("[bold]Lean says:[/bold] " + it.back_translation)
        if it.fidelity == "suspect" and it.fidelity_notes:
            console.print("[yellow]Issues:[/yellow] " + it.fidelity_notes)
    failed = [i for i in st.items if i.status == "formalization_failed"]
    if failed:
        console.rule("[red]Could not be formalized[/red]", align="left")
        for it in failed:
            console.print(f"  • {it.label}: {it.status_note[:300]}")
    if st.formalization_notes:
        console.rule("Formalizer notes", align="left")
        console.print(st.formalization_notes)


def _interactive_approval(pipe, st: PaperState) -> PaperState | None:
    _show_statements(st)
    console.print()
    console.print("The AI may only change [bold]proofs[/bold] from now on; the approved statements are locked.")
    pending = [i for i in st.items if i.status == "formalized"]
    flagged = [i for i in pending if i.fidelity == "suspect"]
    if flagged:
        console.print(f"[bold yellow]⚠ {len(flagged)} of {len(pending)} statements were flagged as suspect[/bold yellow]"
                      " (see Issues above). [bold]a[/bold] approves only the others.")
    if len(flagged) == len(pending):
        choice = Prompt.ask("[bold]r[/bold]eview one by one, or decide [bold]l[/bold]ater?", choices=["r", "l"], default="l")
    else:
        choice = Prompt.ask(
            f"Approve [bold]a[/bold]ll {'faithful ' if flagged else ''}({len(pending) - len(flagged)}), "
            "[bold]r[/bold]eview one by one, or decide [bold]l[/bold]ater?",
            choices=["a", "r", "l"], default="r" if flagged else "a")
    if choice == "l":
        console.print(f"Later: [bold]amrfvs approve {st.id} --all[/bold]  (or --item <id> / --reject <id>)")
        return None
    if choice == "a":
        return pipe.approve(st)
    ok, bad = [], []
    for it in [i for i in st.items if i.status == "formalized"]:
        (ok if Confirm.ask(f"Approve {it.label} ({it.id})?", default=it.fidelity != "suspect") else bad).append(it.id)
    return pipe.approve(st, approve_ids=ok, reject_ids=bad)


def _run_job(pipe, st: PaperState, yes: bool) -> PaperState:
    st = pipe.run(st, auto_approve=yes)
    if st.stage == AWAITING_APPROVAL:
        approved = _interactive_approval(pipe, st)
        if approved is None:
            return st
        st = pipe.run(approved)
    return st


def _final_line(st: PaperState) -> None:
    from .report import headline

    if st.stage == DONE:
        color = {"verified": "green", "partial": "yellow", "failed": "red"}.get(st.outcome, "white")
        console.print(Panel.fit(
            f"[bold {color}]{st.title}: {headline(st)}[/bold {color}]\n"
            + (f"CI: {st.ci_url}\n" if st.ci_url else "")
            + f"Report: {st.report_path}",
            border_style=color,
        ))
    elif st.stage == ERROR:
        console.print(Panel.fit(f"[bold red]{st.title}: stopped[/bold red]\n{st.error}\n\nFix the problem, then: amrfvs resume {st.id}", border_style="red"))


@app.command()
def verify(
    path: Optional[Path] = typer.Argument(None, help="A paper file or a folder of papers. Defaults to your papers folder."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Approve the Lean statements without asking (marked as auto-approved in the report)."),
    no_push: bool = typer.Option(False, "--no-push", help="Only check locally; do not push to GitHub."),
    restart: bool = typer.Option(False, "--restart", help="Start over even if this paper was processed before."),
) -> None:
    """Verify one paper or every paper in a folder."""
    s = _require_config()
    if no_push:
        s.auto_push = False
    target = path or (Path(s.papers_dir) if s.papers_dir else None)
    if target is None:
        console.print("[red]Give a paper or folder, or set papers_dir with `amrfvs config set papers_dir <folder>`.[/red]")
        raise typer.Exit(1)
    papers = find_papers(target)
    if not papers:
        console.print(f"[red]No papers (.tex .pdf .md .txt) found at {target}[/red]")
        raise typer.Exit(1)
    try:
        from .service import build_pipeline

        pipe = build_pipeline(s, on_event=_printer)
    except LLMError as e:
        console.print(f"[red]{e}[/red]")
        raise typer.Exit(1)
    console.print(f"Found {len(papers)} paper(s): " + ", ".join(p.name for p in papers))
    for p in papers:
        console.rule(f"[bold]{p.name}")
        try:
            st = pipe.create(paper_path=p, restart=restart)
        except ValueError as e:
            console.print(f"[red]{p.name}: {e}[/red]")
            continue
        if st.stage == DONE and not restart:
            console.print(f"Already processed ({st.outcome}). Use --restart to run it again.")
            _final_line(st)
            continue
        st = _run_job(pipe, st, yes)
        _final_line(st)


@app.command()
def approve(
    paper_id: str = typer.Argument(..., help="Paper id (see `amrfvs status`)."),
    all_: bool = typer.Option(False, "--all", help="Approve every statement the fidelity check found faithful."),
    include_suspect: bool = typer.Option(False, "--include-suspect", help="With --all: also approve flagged statements."),
    item: Optional[List[str]] = typer.Option(None, "--item", "-i", help="Approve only these item ids (repeatable)."),
    reject: Optional[List[str]] = typer.Option(None, "--reject", "-r", help="Reject these item ids (repeatable)."),
    show: bool = typer.Option(False, "--show", help="Only show the statements."),
    run: bool = typer.Option(True, "--run/--no-run", help="Continue proving right away."),
) -> None:
    """Review and lock the Lean statements of a paper, then continue."""
    s = _require_config()
    from .service import build_pipeline

    pipe = build_pipeline(s, on_event=_printer, need_llm=run)
    st = pipe.store.load(paper_id)
    if show or not (all_ or item or reject):
        _show_statements(st)
        if not (all_ or item or reject):
            console.print(f"\nApprove with: amrfvs approve {paper_id} --all   (or --item <id> / --reject <id>)")
        return
    ids = None if all_ and not item else list(item or [])
    if all_ and item:  # --all plus explicit ids: the faithful ones and the ones named
        ids = [i.id for i in st.items if i.status == "formalized" and (i.fidelity != "suspect" or include_suspect)] + ids
    try:
        st = pipe.approve(st, approve_ids=ids, reject_ids=list(reject or []), include_suspect=include_suspect)
    except ValueError as e:
        console.print(f"[red]{e}[/red]")
        raise typer.Exit(1)
    if run:
        st = pipe.run(st)
        _final_line(st)


@app.command()
def resume(paper_id: str, yes: bool = typer.Option(False, "--yes", "-y")) -> None:
    """Continue a paper that stopped (error, approval, interrupted run)."""
    s = _require_config()
    from .service import build_pipeline

    pipe = build_pipeline(s, on_event=_printer)
    st = _run_job(pipe, pipe.store.load(paper_id), yes)
    _final_line(st)


@app.command()
def status(paper_id: Optional[str] = typer.Argument(None)) -> None:
    """Show all jobs, or the details of one paper."""
    s = _require_config()
    from .state import StateStore

    store = StateStore(LeanWorkspace(s.workspace_path).state_dir)
    if paper_id is None:
        t = Table("Paper id", "Title", "Stage", "Result", "Updated")
        from .report import headline

        for st in store.list():
            t.add_row(st.id, st.title[:50], st.stage, headline(st), st.updated[:16].replace("T", " "))
        console.print(t)
        return
    st = store.load(paper_id)
    t = Table("Item", "Kind", "Status", "Attempts", "Statement check", title=f"{st.title} — {st.stage}")
    for it in st.items:
        t.add_row(it.label or it.id, it.kind, f"[{STATUS_STYLE.get(it.status, 'white')}]{it.status}[/]", str(it.attempts or ""), it.fidelity)
    console.print(t)
    if st.ci_url:
        console.print(f"CI: {st.ci_url} ({st.ci_conclusion})")
    if st.error:
        console.print(f"[red]Error:[/red] {st.error}")
    for e in st.log[-8:]:
        console.print(f"[dim]{e['t'][:19]}[/dim] {e['msg']}")


@app.command()
def report(paper_id: str, raw: bool = typer.Option(False, "--raw", help="Print markdown source.")) -> None:
    """Print the verification report of a paper."""
    s = _require_config()
    from .report import build_report
    from .state import StateStore

    st = StateStore(LeanWorkspace(s.workspace_path).state_dir).load(paper_id)
    md = build_report(st, s.github_repo)
    console.print(md if raw else Markdown(md))


# ---------------------------------------------------------------------------
# doctor / config
# ---------------------------------------------------------------------------

@app.command()
def doctor(ping: bool = typer.Option(False, "--ping", help="Also send a tiny request to the AI provider.")) -> None:
    """Check that everything is connected."""
    s = _require_config()
    ok = True

    def line(good: bool, what: str, detail: str = "") -> None:
        nonlocal ok
        ok &= good
        console.print(f"{'[green]✓[/green]' if good else '[red]✗[/red]'} {what}" + (f" [dim]{detail}[/dim]" if detail else ""))

    key, src = cfg.get_ai_key(s)
    if not key and s.provider_info["kind"] == "anthropic":
        src = "none stored; will use ANTHROPIC_API_KEY or your `ant auth login` sign-in (check with --ping)"
    line(bool(key) or s.provider_info["kind"] == "anthropic" or not s.provider_info.get("key"),
         f"AI provider: {s.provider}:{s.model}", f"key: {src}")
    if ping:
        try:
            make_llm(s).complete("You are a connectivity check.", "Reply with exactly: OK")
            line(True, "AI provider answered")
        except LLMError as e:
            line(False, "AI provider request", str(e))
    token, tsrc = cfg.get_github_token()
    if s.github_repo:
        try:
            gh = ghmod.GitHub(token or "")
            login = gh.whoami()
            line(True, f"GitHub login {login}", tsrc)
            repo = gh.get_repo(s.github_repo)
            line(repo is not None, f"GitHub repo {s.github_repo}", "private" if repo and repo.get("private") else "")
            scopes = gh.token_scopes()
            if scopes:
                line("workflow" in scopes, "token can push workflow files", ", ".join(scopes))
        except ghmod.GitHubError as e:
            line(False, "GitHub", str(e))
    else:
        console.print("[yellow]•[/yellow] GitHub not connected (local checking only)")
    line(lean_available() or s.lean_mode == "ci", f"Lean ({s.lean_mode} mode)", local_lean_version() or "not installed")
    ws = LeanWorkspace(s.workspace_path, s.use_mathlib)
    line(ws.is_scaffolded(), f"Workspace {ws.root}")
    if s.lean_mode == "local":
        line(ws.deps_ready(), "Mathlib downloaded" if s.use_mathlib else "No Mathlib needed", "" if ws.deps_ready() else "run `amrfvs setup-lean`")
    console.print("[bold green]All good.[/bold green]" if ok else "[bold yellow]Some checks failed.[/bold yellow]")
    if not ok:
        raise typer.Exit(1)


@config_app.command("show")
def config_show() -> None:
    """Print the current settings (no secrets)."""
    from dataclasses import asdict

    s = cfg.load_settings()
    console.print_json(json.dumps(asdict(s)))
    key, src = cfg.get_ai_key(s)
    tok, tsrc = cfg.get_github_token()
    console.print(f"AI key: {'set' if key else 'missing'} ({src})   GitHub token: {'set' if tok else 'missing'} ({tsrc})")


@config_app.command("set")
def config_set(key: str, value: str) -> None:
    """Change one setting, e.g. `amrfvs config set max_proof_attempts 10`."""
    s = cfg.load_settings()
    try:
        cfg.set_setting(s, key, value)
    except (KeyError, ValueError) as e:
        console.print(f"[red]{e}[/red]")
        raise typer.Exit(1)
    cfg.save_settings(s)
    console.print(f"[green]{key} = {getattr(s, key)!r}[/green]")


@config_app.command("set-key")
def config_set_key(which: str = typer.Argument(..., help="ai or github")) -> None:
    """Store a new AI key or GitHub token (asked for without echo)."""
    name = {"ai": cfg.SECRET_AI, "github": cfg.SECRET_GITHUB}.get(which)
    if not name:
        console.print("[red]Use `ai` or `github`.[/red]")
        raise typer.Exit(1)
    value = ""
    for _ in range(3):
        value = Prompt.ask("Paste the value (it stays hidden), then press Enter", password=True).strip()
        if value:
            break
        console.print("[yellow]Nothing was received. Paste again (Cmd+V), then press Enter.[/yellow]")
    if not value:
        console.print("[red]No value entered; nothing was saved.[/red]")
        raise typer.Exit(1)
    where = cfg.set_secret(name, value)
    console.print(f"[green]Saved {len(value)} characters to {where}.[/green]")


# ---------------------------------------------------------------------------
# MCP
# ---------------------------------------------------------------------------

def _mcp_token() -> str:
    tok = cfg._stored_secret("mcp_token")
    if not tok:
        tok = secrets.token_urlsafe(24)
        cfg.set_secret("mcp_token", tok)
    return tok


@app.command()
def mcp(
    http: bool = typer.Option(False, "--http", help="Serve over HTTP (needed for ChatGPT) instead of stdio."),
    host: str = typer.Option("127.0.0.1", help="HTTP host."),
    port: int = typer.Option(8765, help="HTTP port."),
) -> None:
    """Run AMRFVS as an MCP server (stdio for Claude Desktop/Code/Cursor, --http for ChatGPT)."""
    from .mcp_server import run_http, run_stdio

    if not http:
        run_stdio()
        return
    token = _mcp_token()
    print(f"AMRFVS MCP server on http://{host}:{port}/mcp", file=sys.stderr)
    print(f"Access token: {token}   (send as `Authorization: Bearer <token>` or `?token=<token>`)", file=sys.stderr)
    run_http(host, port, token)


@app.command()
def connect(client: str = typer.Argument("all", help="claude | claude-code | cursor | chatgpt | all")) -> None:
    """Print copy-paste instructions to use AMRFVS from a chat assistant."""
    exe = shutil.which("amrfvs") or str(Path(sys.argv[0]).resolve())
    desktop = json.dumps({"mcpServers": {"amrfvs": {"command": exe, "args": ["mcp"]}}}, indent=2)
    if client in ("claude", "all"):
        console.rule("[bold]Claude Desktop")
        console.print("Settings → Developer → Edit Config, merge this into claude_desktop_config.json, restart Claude:")
        console.print(Syntax(desktop, "json", theme="ansi_dark"))
    if client in ("claude-code", "all"):
        console.rule("[bold]Claude Code")
        console.print(Syntax(f"claude mcp add amrfvs -- {exe} mcp", "bash", theme="ansi_dark"))
    if client in ("cursor", "all"):
        console.rule("[bold]Cursor")
        console.print("Add to ~/.cursor/mcp.json:")
        console.print(Syntax(desktop, "json", theme="ansi_dark"))
    if client in ("chatgpt", "all"):
        token = _mcp_token()
        console.rule("[bold]ChatGPT")
        console.print(
            "ChatGPT only talks to MCP servers over HTTPS, so run the server and expose it with a tunnel:\n"
            "  1. [bold]amrfvs mcp --http[/bold]   (keep it running)\n"
            "  2. [bold]cloudflared tunnel --url http://localhost:8765[/bold]   (prints an https://….trycloudflare.com URL)\n"
            "  3. In ChatGPT: Settings → Apps & Connectors → Advanced → turn on Developer mode → Create,\n"
            "     URL: [bold]https://<your-tunnel>/mcp?token=" + token + "[/bold], authentication: none.\n"
            "     (Menu names may differ slightly between ChatGPT versions.)\n"
            "Keep the token secret: anyone with the URL can run jobs on your machine."
        )
    console.rule("[bold]Then paste this into the chat")
    console.print(Panel(CHAT_PROMPT, border_style="cyan"))


CHAT_PROMPT = """Use the AMRFVS tools to formally verify the paper(s) I shared in this chat.
For each paper:
1. Call verify_paper with the paper's full text (paper_text) and its title.
2. Poll job_status every minute or so. When it says the statements are ready, call
   review_statements and show me each Lean statement next to the paper's statement,
   pointing out anything marked "suspect". Wait for my approval, then call
   approve_statements with exactly the ids I approve.
3. Keep polling until the job is done, then call get_report and summarise: what was
   fully verified, what was not, and why. Link the GitHub CI run."""


@app.command()
def version() -> None:
    """Print the AMRFVS version."""
    console.print(f"amrfvs {__version__}")


if __name__ == "__main__":
    app()
