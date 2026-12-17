"""Telling the researcher when something needs them or is finished."""
from __future__ import annotations

import subprocess
import sys

import httpx

from .config import Settings


def notify(settings: Settings, title: str, body: str, url: str | None = None) -> list[str]:
    """Send a notification through every configured channel. Returns the channels used."""
    used: list[str] = []
    if settings.notify_desktop and sys.platform == "darwin":
        try:
            def esc(s: str) -> str:
                return s.replace("\\", "\\\\").replace('"', '\\"')

            script = f'display notification "{esc(body[:200])}" with title "AMRFVS" subtitle "{esc(title[:100])}"'
            subprocess.run(["osascript", "-e", script], capture_output=True, timeout=10)
            used.append("desktop")
        except Exception:
            pass
    if settings.notify_webhook:
        text = f"*AMRFVS: {title}*\n{body}" + (f"\n{url}" if url else "")
        try:
            # `text` is read by Slack/Teams/Mattermost, `content` by Discord.
            httpx.post(settings.notify_webhook, json={"text": text, "content": text[:1900]}, timeout=20)
            used.append("webhook")
        except httpx.HTTPError:
            pass
    return used
