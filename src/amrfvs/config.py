"""Settings and secret storage.

Settings live in ~/.config/amrfvs/config.json (override with AMRFVS_CONFIG_DIR).
Secrets (AI key, GitHub token) go to the OS keychain when available, otherwise to
~/.config/amrfvs/credentials.json with 0600 permissions. Environment variables always win.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
from dataclasses import asdict, dataclass, fields
from pathlib import Path

KEYRING_SERVICE = "amrfvs"
SECRET_AI = "ai_api_key"
SECRET_GITHUB = "github_token"


def config_dir() -> Path:
    return Path(os.environ.get("AMRFVS_CONFIG_DIR", Path.home() / ".config" / "amrfvs")).expanduser()


# provider id -> how to reach it. Every non-Anthropic provider is spoken to through the
# OpenAI-compatible Chat Completions API, which all of these expose.
PROVIDERS: dict[str, dict] = {
    "anthropic": {"label": "Anthropic (Claude)", "model": "claude-opus-5-5", "base_url": None,
                  "env": "ANTHROPIC_API_KEY", "key": True, "kind": "anthropic"},
    "openai": {"label": "OpenAI", "model": "gpt-5", "base_url": None,
               "env": "OPENAI_API_KEY", "key": True, "kind": "openai"},
    "gemini": {"label": "Google Gemini", "model": "gemini-2.5-pro",
               "base_url": "https://generativelanguage.googleapis.com/v1beta/openai/",
               "env": "GEMINI_API_KEY", "key": True, "kind": "openai"},
    "openrouter": {"label": "OpenRouter (any model)", "model": "", "base_url": "https://openrouter.ai/api/v1",
                   "env": "OPENROUTER_API_KEY", "key": True, "kind": "openai"},
    "deepseek": {"label": "DeepSeek", "model": "deepseek-reasoner", "base_url": "https://api.deepseek.com",
                 "env": "DEEPSEEK_API_KEY", "key": True, "kind": "openai"},
    "mistral": {"label": "Mistral", "model": "", "base_url": "https://api.mistral.ai/v1",
                "env": "MISTRAL_API_KEY", "key": True, "kind": "openai"},
    "groq": {"label": "Groq", "model": "", "base_url": "https://api.groq.com/openai/v1",
             "env": "GROQ_API_KEY", "key": True, "kind": "openai"},
    "featherless": {"label": "Featherless (open models)", "model": "deepseek-ai/DeepSeek-V4-Pro",
                    "base_url": "https://api.featherless.ai/v1",
                    "env": "FEATHERLESS_API_KEY", "key": True, "kind": "openai"},
    "ollama": {"label": "Ollama (local models, no key)", "model": "", "base_url": "http://localhost:11434/v1",
               "env": "", "key": False, "kind": "openai"},
    "custom": {"label": "Other OpenAI-compatible endpoint", "model": "", "base_url": "",
               "env": "", "key": True, "kind": "openai"},
}


@dataclass
class Settings:
    # AI
    provider: str = "anthropic"
    model: str = "claude-opus-5-5"
    base_url: str = ""
    effort: str = "high"  # Anthropic only: low | medium | high | xhigh | max
    # GitHub
    github_repo: str = ""  # owner/name
    github_branch: str = "main"
    auto_push: bool = True
    # Local
    workspace: str = str(Path.home() / "amrfvs-workspace")
    papers_dir: str = ""
    use_mathlib: bool = True
    lean_mode: str = "local"  # local: check every attempt with Lean on this machine; ci: GitHub only
    # Loop budgets
    max_statement_attempts: int = 4
    max_proof_attempts: int = 6
    max_ci_rounds: int = 3
    ci_timeout_minutes: int = 60
    lean_timeout_seconds: int = 900
    max_output_tokens: int = 32768
    extract_chunk_chars: int = 30000  # papers longer than this are read section by section; 0 = whole
    # Notifications
    notify_desktop: bool = True
    notify_webhook: str = ""  # Slack / Discord / Teams incoming webhook
    notify_github_issue: bool = True

    @property
    def workspace_path(self) -> Path:
        return Path(self.workspace).expanduser()

    @property
    def provider_info(self) -> dict:
        return PROVIDERS.get(self.provider, PROVIDERS["custom"])

    def resolved_base_url(self) -> str | None:
        return self.base_url or self.provider_info.get("base_url") or None


def _config_file() -> Path:
    return config_dir() / "config.json"


def load_settings() -> Settings:
    path = _config_file()
    s = Settings()
    if path.exists():
        data = json.loads(path.read_text())
        known = {f.name for f in fields(Settings)}
        for k, v in data.items():
            if k in known:
                setattr(s, k, v)
    return s


def save_settings(s: Settings) -> Path:
    path = _config_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(asdict(s), indent=2) + "\n")
    return path


def is_configured() -> bool:
    return _config_file().exists()


def set_setting(s: Settings, key: str, value: str) -> None:
    known = {f.name: f for f in fields(Settings)}
    if key not in known:
        raise KeyError(f"unknown setting {key!r}; known: {', '.join(sorted(known))}")
    current = getattr(s, key)
    if isinstance(current, bool):
        parsed: object = value.strip().lower() in ("1", "true", "yes", "on", "y")
    elif isinstance(current, int):
        parsed = int(value)
    else:
        parsed = value
    setattr(s, key, parsed)


# ---------------------------------------------------------------------------
# Secrets
# ---------------------------------------------------------------------------

def _keyring():
    if os.environ.get("AMRFVS_NO_KEYRING"):
        return None
    try:
        import keyring  # type: ignore
        from keyring.backends import fail  # type: ignore

        if isinstance(keyring.get_keyring(), fail.Keyring):
            return None
        return keyring
    except Exception:
        return None


def _cred_file() -> Path:
    return config_dir() / "credentials.json"


def _file_secrets() -> dict:
    p = _cred_file()
    if p.exists():
        try:
            return json.loads(p.read_text())
        except json.JSONDecodeError:
            return {}
    return {}


def set_secret(name: str, value: str) -> str:
    """Store a secret. Returns where it was stored ('keychain' or a file path)."""
    if not value or not value.strip():
        raise ValueError("refusing to store an empty secret")
    kr = _keyring()
    if kr is not None:
        try:
            kr.set_password(KEYRING_SERVICE, name, value)
            # make sure an older plaintext copy does not linger
            data = _file_secrets()
            if name in data:
                data.pop(name)
                _write_cred_file(data)
            return "OS keychain"
        except Exception:
            pass
    data = _file_secrets()
    data[name] = value
    _write_cred_file(data)
    return str(_cred_file())


def _write_cred_file(data: dict) -> None:
    p = _cred_file()
    p.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        json.dump(data, fh)
    os.chmod(p, 0o600)


def _stored_secret(name: str) -> str | None:
    kr = _keyring()
    if kr is not None:
        try:
            v = kr.get_password(KEYRING_SERVICE, name)
            if v:
                return v
        except Exception:
            pass
    return _file_secrets().get(name) or None


def get_ai_key(s: Settings) -> tuple[str | None, str]:
    """Return (key, source). Env vars win over stored keys."""
    for env in ("AMRFVS_AI_API_KEY", s.provider_info.get("env") or ""):
        if env and os.environ.get(env):
            return os.environ[env], f"${env}"
    v = _stored_secret(SECRET_AI)
    return (v, "stored") if v else (None, "missing")


def gh_cli_token() -> str | None:
    if not shutil.which("gh"):
        return None
    try:
        out = subprocess.run(["gh", "auth", "token"], capture_output=True, text=True, timeout=10)
    except Exception:
        return None
    tok = out.stdout.strip()
    return tok or None


def get_github_token() -> tuple[str | None, str]:
    for env in ("AMRFVS_GITHUB_TOKEN", "GITHUB_TOKEN", "GH_TOKEN"):
        if os.environ.get(env):
            return os.environ[env], f"${env}"
    v = _stored_secret(SECRET_GITHUB)
    if v:
        return v, "stored"
    v = gh_cli_token()
    if v:
        return v, "GitHub CLI login"
    return None, "missing"
