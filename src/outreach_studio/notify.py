from __future__ import annotations

import os

import httpx
from rich.console import Console
from rich.markup import escape

DEFAULT_PUBLIC_URL = "http://localhost:8787"

console = Console()


def public_url(path: str = "") -> str:
    base = (os.getenv("OUTREACH_PUBLIC_URL") or "").strip().rstrip("/") or DEFAULT_PUBLIC_URL
    return base + path


def slack_escape(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def slack_link(url: str, label: str) -> str:
    return f"<{slack_escape(url).replace('|', '%7C')}|{slack_escape(label)}>"


def slack_notify(text: str) -> bool:
    """Post to the Slack incoming webhook; False if unconfigured or failed. Never raises."""
    webhook = (os.getenv("SLACK_WEBHOOK_URL") or "").strip()
    if not webhook:
        return False
    try:
        resp = httpx.post(webhook, json={"text": text}, timeout=10.0)
        if resp.status_code >= 400:
            # Don't log the webhook URL itself: it is the secret
            console.print(f"[red]Slack notification failed:[/red] HTTP {resp.status_code} {escape(resp.text[:200])}")
            return False
        return True
    except Exception as exc:
        detail = str(exc).replace(webhook, "<webhook>")
        console.print(f"[red]Slack notification failed:[/red] {escape(type(exc).__name__)}: {escape(detail)}")
        return False
