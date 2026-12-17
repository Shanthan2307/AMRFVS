"""GitHub: repo setup, pushing, waiting for CI, and reading CI errors back."""
from __future__ import annotations

import base64
import datetime as dt
import json
import re
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

import httpx

from . import guard_core

API = "https://api.github.com"


class GitHubError(RuntimeError):
    pass


class GitHub:
    def __init__(self, token: str, api: str = API):
        self.token = token
        self.http = httpx.Client(
            base_url=api,
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "amrfvs",
            },
            timeout=60,
            follow_redirects=True,
        )

    def _req(self, method: str, url: str, ok404: bool = False, **kw) -> httpx.Response | None:
        try:
            r = self.http.request(method, url, **kw)
        except httpx.HTTPError as e:
            raise GitHubError(f"GitHub request failed: {e}") from e
        if ok404 and r.status_code == 404:
            return None
        if r.status_code == 401:
            raise GitHubError("GitHub rejected the token (401). Run `amrfvs init` to connect GitHub again.")
        if r.status_code >= 400:
            try:
                msg = r.json().get("message", r.text)
            except Exception:
                msg = r.text
            raise GitHubError(f"GitHub {method} {url} failed ({r.status_code}): {msg}")
        return r

    # -- identity & repos -------------------------------------------------------
    def whoami(self) -> str:
        r = self._req("GET", "/user")
        assert r is not None
        return r.json()["login"]

    def token_scopes(self) -> list[str]:
        r = self._req("GET", "/user")
        assert r is not None
        return [s.strip() for s in r.headers.get("x-oauth-scopes", "").split(",") if s.strip()]

    def get_repo(self, full: str) -> dict | None:
        r = self._req("GET", f"/repos/{full}", ok404=True)
        return r.json() if r is not None else None

    def create_repo(self, full: str, private: bool = True) -> dict:
        owner, name = full.split("/", 1)
        body = {
            "name": name,
            "private": private,
            "description": "Lean 4 formal verification of research papers (managed by AMRFVS)",
            "auto_init": False,
        }
        url = "/user/repos" if owner.lower() == self.whoami().lower() else f"/orgs/{owner}/repos"
        r = self._req("POST", url, json=body)
        assert r is not None
        return r.json()

    # -- actions ----------------------------------------------------------------
    def runs_for_sha(self, full: str, sha: str) -> list[dict]:
        r = self._req("GET", f"/repos/{full}/actions/runs", params={"head_sha": sha, "per_page": 20})
        assert r is not None
        return r.json().get("workflow_runs", [])

    def dispatch(self, full: str, workflow_file: str, ref: str) -> None:
        self._req("POST", f"/repos/{full}/actions/workflows/{workflow_file}/dispatches", json={"ref": ref})

    def get_run(self, full: str, run_id: int) -> dict:
        r = self._req("GET", f"/repos/{full}/actions/runs/{run_id}")
        assert r is not None
        return r.json()

    def wait_for_run(
        self,
        full: str,
        sha: str,
        *,
        after: dt.datetime | None = None,
        timeout_s: int = 3600,
        poll_s: int = 20,
        on_update: Callable[[str], None] = lambda _: None,
    ) -> dict | None:
        """Wait until the newest workflow run for `sha` completes. Returns None on timeout."""
        deadline = time.monotonic() + timeout_s
        run_id = None
        last_status = None
        while time.monotonic() < deadline:
            if run_id is None:
                runs = self.runs_for_sha(full, sha)
                if after is not None:
                    runs = [r for r in runs if _parse_time(r["created_at"]) >= after - dt.timedelta(seconds=10)]
                if runs:
                    run = max(runs, key=lambda r: r["created_at"])
                    run_id = run["id"]
                    on_update(f"CI run started: {run['html_url']}")
            if run_id is not None:
                run = self.get_run(full, run_id)
                if run["status"] != last_status:
                    last_status = run["status"]
                    on_update(f"CI status: {run['status']}")
                if run["status"] == "completed":
                    return run
            time.sleep(poll_s)
        return None

    def failed_logs(self, full: str, run_id: int) -> str:
        r = self._req("GET", f"/repos/{full}/actions/runs/{run_id}/jobs")
        assert r is not None
        logs = []
        for job in r.json().get("jobs", []):
            if job.get("conclusion") in ("failure", "timed_out", "cancelled"):
                lr = self._req("GET", f"/repos/{full}/actions/jobs/{job['id']}/logs", ok404=True)
                if lr is not None:
                    logs.append(lr.text)
        return "\n".join(logs)

    def create_issue(self, full: str, title: str, body: str) -> str:
        r = self._req("POST", f"/repos/{full}/issues", json={"title": title, "body": body[:60000]})
        assert r is not None
        return r.json()["html_url"]


def _parse_time(s: str) -> dt.datetime:
    return dt.datetime.fromisoformat(s.replace("Z", "+00:00"))


# ---------------------------------------------------------------------------
# git (the token is passed per command as an HTTP header, never written to disk)
# ---------------------------------------------------------------------------

def _auth_args(token: str | None) -> list[str]:
    if not token:
        return []
    basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
    return ["-c", f"http.https://github.com/.extraheader=AUTHORIZATION: basic {basic}"]


def git(args: list[str], cwd: Path, token: str | None = None, check: bool = True) -> subprocess.CompletedProcess:
    cmd = ["git", *_auth_args(token), *args]
    proc = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True)
    if check and proc.returncode != 0:
        shown = " ".join(args)
        raise GitHubError(f"git {shown} failed: {(proc.stderr or proc.stdout).strip()}")
    return proc


def remote_url(full: str) -> str:
    return f"https://github.com/{full}.git"


def ensure_git_repo(root: Path, full: str | None, branch: str) -> None:
    if not (root / ".git").exists():
        git(["init", "-b", branch], root)
    if full:
        url = remote_url(full)
        cur = git(["remote", "get-url", "origin"], root, check=False)
        if cur.returncode != 0:
            git(["remote", "add", "origin", url], root)
        elif cur.stdout.strip() != url:
            git(["remote", "set-url", "origin", url], root)
    # commits need an identity; use the user's global one if present, else a neutral one
    if git(["config", "user.email"], root, check=False).returncode != 0:
        git(["config", "user.email", "amrfvs@users.noreply.github.com"], root)
        git(["config", "user.name", "AMRFVS"], root)


def clone_into(full: str, root: Path, token: str | None) -> None:
    root.parent.mkdir(parents=True, exist_ok=True)
    git(["clone", remote_url(full), str(root)], root.parent, token=token)


def commit_all(root: Path, message: str) -> bool:
    git(["add", "-A"], root)
    if git(["diff", "--cached", "--quiet"], root, check=False).returncode == 0:
        return False
    git(["commit", "-m", message], root)
    return True


def head_sha(root: Path) -> str:
    return git(["rev-parse", "HEAD"], root).stdout.strip()


def push(root: Path, branch: str, token: str | None) -> None:
    proc = git(["push", "-u", "origin", f"HEAD:{branch}"], root, token=token, check=False)
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout).strip()
        hint = ""
        if "workflow" in err and "scope" in err:
            hint = (
                "\nYour GitHub token cannot push workflow files. Use a token with the `workflow` scope "
                "(classic) or 'Workflows: write' permission (fine-grained), or run `gh auth refresh -s workflow`."
            )
        elif "rejected" in err and "fetch first" in err:
            hint = "\nThe remote has commits that are not in your workspace. Run `git pull --rebase` in the workspace."
        raise GitHubError(f"git push failed: {err}{hint}")


# ---------------------------------------------------------------------------
# Reading CI logs
# ---------------------------------------------------------------------------

_TS = re.compile(r"^\d{4}-\d\d-\d\dT[\d:.]+Z ?")
_LEAN_ERR = re.compile(r"(?P<sev>error|warning):\s*(?:\./)*(?P<file>[\w./\-]+\.lean):(?P<line>\d+):(?P<col>\d+):\s*(?P<msg>.*)")


@dataclass
class CIReport:
    lean_errors: list[dict] = field(default_factory=list)  # {file, line, col, message}
    results: list[dict] = field(default_factory=list)  # guard results per theorem
    problems: list[str] = field(default_factory=list)
    excerpt: str = ""


def parse_ci_log(log: str) -> CIReport:
    lines = [_TS.sub("", ln) for ln in log.splitlines()]
    rep = CIReport()
    i = 0
    while i < len(lines):
        ln = lines[i]
        m = _LEAN_ERR.search(ln)
        if m and m.group("sev") == "error":
            msg = [m.group("msg")]
            j = i + 1
            # continuation lines of a multi-line Lean message
            while j < len(lines) and lines[j].strip() and not _LEAN_ERR.search(lines[j]) and not lines[j].startswith(("✖", "✔", "⣿", "Error:", "##[")):
                msg.append(lines[j])
                j += 1
            rep.lean_errors.append({
                "file": m.group("file"),
                "line": int(m.group("line")),
                "col": int(m.group("col")),
                "message": "\n".join(msg).strip()[:2000],
            })
            i = j
            continue
        if ln.startswith(guard_core.RESULT_PREFIX):
            try:
                rep.results.append(json.loads(ln[len(guard_core.RESULT_PREFIX):]))
            except json.JSONDecodeError:
                pass
        elif ln.startswith("AMRFVS-PROBLEM "):
            rep.problems.append(ln[len("AMRFVS-PROBLEM "):])
        i += 1
    tail = [ln for ln in lines if ln.strip()][-60:]
    rep.excerpt = "\n".join(tail)[-6000:]
    return rep
