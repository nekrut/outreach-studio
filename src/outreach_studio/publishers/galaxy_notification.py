from __future__ import annotations

import datetime as dt
import json
import os
import re
import shlex
from typing import Any

import httpx

from outreach_studio.config import AccountConfig
from outreach_studio.publishers import PublishResult

DEFAULT_GALAXY_ADMIN_URL = "https://usegalaxy.org"
DEFAULT_SOURCE = "galaxy_outreach"
DEFAULT_VARIANT = "info"
DEFAULT_EXPIRATION_HOURS = 48
MAX_EXPIRATION_HOURS = 24 * 180  # Galaxy's 6-month broadcast ceiling
SUBJECT_MAX_LENGTH = 80
MESSAGE_MAX_LENGTH = 280
ACTION_LABEL_MAX_LENGTH = 48
VARIANTS = ("info", "warning", "urgent")
_LINK_RE = re.compile(r"^(?:https?://\S+|/\S*)$")


def galaxy_admin_settings(account: AccountConfig | None = None) -> tuple[str, str]:
    """Return (galaxy_admin_url, galaxy_admin_api_key) for broadcast publishing."""
    prefix = account.env_prefix if account else "GALAXY"
    url = (
        os.getenv(f"{prefix}_ADMIN_URL")
        or os.getenv("GALAXY_ADMIN_URL")
        or DEFAULT_GALAXY_ADMIN_URL
    ).strip().rstrip("/")
    key = (
        os.getenv(f"{prefix}_ADMIN_API_KEY")
        or os.getenv("GALAXY_ADMIN_API_KEY")
        or ""
    ).strip()
    return url, key


def has_galaxy_admin_credentials(account: AccountConfig | None = None) -> bool:
    url, key = galaxy_admin_settings(account)
    return bool(url and key)


def _normalize_action_links(raw_links: Any, default_url: str | None = None) -> list[dict[str, str]]:
    links: list[dict[str, str]] = []
    if isinstance(raw_links, list):
        for entry in raw_links:
            if not isinstance(entry, dict):
                continue
            # Galaxy's schema (galaxy.schema.notifications.ActionLink) uses `action_name` + `link`;
            # accept `link_name` or `label` from LLM drafts or hand-written JSON and normalize.
            label = str(
                entry.get("action_name")
                or entry.get("link_name")
                or entry.get("label")
                or ""
            ).strip()
            url = str(entry.get("link") or entry.get("url") or "").strip()
            if label or url:
                links.append({"action_name": label, "link": url})
    if not links and default_url:
        links.append({"action_name": "Learn more", "link": default_url.strip()})
    return links


def parse_or_format_galaxy_notification(
    raw: str | dict[str, Any],
    default_url: str | None = None,
) -> tuple[str, dict[str, Any]]:
    """Parse a Galaxy broadcast notification draft into canonical JSON + normalized dict.

    Accepts either a flat draft object (`subject`, `message`, `variant`, `expiration_hours`, `action_links`)
    or a full `/api/notifications/broadcast` request body (`content.subject`, `content.message`, ...).
    Raises ValueError if JSON syntax or field types are broken.
    """
    if isinstance(raw, dict):
        obj: dict[str, Any] = dict(raw)
    else:
        text = (raw or "").strip()
        if not text:
            raise ValueError("Galaxy notification draft is empty")
        if text.startswith("{"):
            try:
                parsed = json.loads(text)
            except json.JSONDecodeError as exc:
                raise ValueError(f"Galaxy notification draft is not valid JSON: {exc.msg} (line {exc.lineno})") from exc
            if not isinstance(parsed, dict):
                raise ValueError("Galaxy notification draft must be a JSON object")
            obj = parsed
        else:
            lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
            subject = lines[0][:SUBJECT_MAX_LENGTH] if lines else "Galaxy Update"
            message = " ".join(lines[1:]) if len(lines) > 1 else subject
            obj = {"subject": subject, "message": message}

    nested = obj.get("content") if isinstance(obj.get("content"), dict) else {}
    source = str(obj.get("source") or DEFAULT_SOURCE).strip() or DEFAULT_SOURCE
    variant = str(obj.get("variant") or DEFAULT_VARIANT).strip().lower() or DEFAULT_VARIANT

    raw_exp = obj.get("expiration_hours", DEFAULT_EXPIRATION_HOURS)
    try:
        expiration_hours = int(raw_exp)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"expiration_hours must be an integer, got {raw_exp!r}") from exc

    subject = " ".join(str(nested.get("subject") if "subject" in nested else obj.get("subject") or "").split())
    message = str(nested.get("message") if "message" in nested else obj.get("message") or "").strip()
    raw_links = nested.get("action_links") if "action_links" in nested else obj.get("action_links")
    action_links = _normalize_action_links(raw_links, default_url=default_url)

    normalized: dict[str, Any] = {
        "source": source,
        "variant": variant,
        "expiration_hours": expiration_hours,
        "subject": subject,
        "message": message,
        "action_links": action_links,
    }
    return json.dumps(normalized, ensure_ascii=False, indent=2), normalized


def galaxy_notification_length(raw: str) -> int:
    """Character count of the notification's Markdown message body (the 280-char budget)."""
    try:
        _, data = parse_or_format_galaxy_notification(raw)
        return len(data["message"])
    except ValueError:
        return len((raw or "").strip())


def galaxy_notification_problems(raw: str) -> list[str]:
    """Human-readable validation issues against Galaxy's broadcast schema and outreach limits."""
    if not (raw or "").strip():
        return ["draft is empty"]
    try:
        _, data = parse_or_format_galaxy_notification(raw)
    except ValueError as exc:
        return [str(exc)]

    problems: list[str] = []
    subject = data["subject"]
    message = data["message"]
    variant = data["variant"]
    exp = data["expiration_hours"]
    links = data["action_links"]

    if not subject:
        problems.append("subject is empty")
    elif len(subject) > SUBJECT_MAX_LENGTH:
        problems.append(f"subject is {len(subject)} characters, over the {SUBJECT_MAX_LENGTH} limit")

    if not message:
        problems.append("message is empty")
    elif len(message) > MESSAGE_MAX_LENGTH:
        problems.append(f"message is {len(message)} characters, over the {MESSAGE_MAX_LENGTH} limit")

    if variant not in VARIANTS:
        problems.append(f"variant must be one of {', '.join(VARIANTS)} (got {variant!r})")

    if exp < 1 or exp > MAX_EXPIRATION_HOURS:
        problems.append(f"expiration_hours must be between 1 and {MAX_EXPIRATION_HOURS} (got {exp})")

    if not links:
        problems.append("add 1-2 action_links (button label + URL)")
    elif len(links) > 2:
        problems.append(f"{len(links)} action_links configured; keep at most 2 to avoid banner clutter")

    for idx, link in enumerate(links[:2], 1):
        label = link.get("action_name", "").strip()
        url = link.get("link", "").strip()
        if not label:
            problems.append(f"action link {idx} has no button label (action_name)")
        elif len(label) > ACTION_LABEL_MAX_LENGTH:
            problems.append(
                f"action link {idx} label is {len(label)} characters, over the {ACTION_LABEL_MAX_LENGTH} limit"
            )
        if not url:
            problems.append(f"action link {idx} has no URL")
        elif not _LINK_RE.match(url):
            problems.append(f"action link {idx} URL must start with https://, http://, or / (got {url!r})")
    return problems


def build_broadcast_payload(
    raw: str | dict[str, Any],
    now: dt.datetime | None = None,
) -> dict[str, Any]:
    """Build the exact JSON body expected by Galaxy `POST /api/notifications/broadcast`."""
    _, data = parse_or_format_galaxy_notification(raw)
    pub = (now or dt.datetime.now(dt.timezone.utc)).astimezone(dt.timezone.utc).replace(microsecond=0)
    exp = pub + dt.timedelta(hours=int(data["expiration_hours"]))
    return {
        "source": data["source"],
        "category": "broadcast",
        "variant": data["variant"],
        "publication_time": pub.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "expiration_time": exp.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "content": {
            "category": "broadcast",
            "subject": data["subject"],
            "message": data["message"],
            "action_links": [
                {"action_name": a["action_name"], "link": a["link"]}
                for a in data["action_links"]
                if a.get("action_name") and a.get("link")
            ],
        },
    }


def export_broadcast_json(raw: str | dict[str, Any], now: dt.datetime | None = None) -> str:
    return json.dumps(build_broadcast_payload(raw, now=now), ensure_ascii=False, indent=2)


def export_broadcast_curl(
    raw: str | dict[str, Any],
    galaxy_url: str | None = None,
    now: dt.datetime | None = None,
) -> str:
    """Export a ready-to-run curl command using `$GALAXY_ADMIN_API_KEY` (never inlines real secrets)."""
    base = (galaxy_url or galaxy_admin_settings()[0] or DEFAULT_GALAXY_ADMIN_URL).rstrip("/")
    endpoint = f"{base}/api/notifications/broadcast"
    payload = json.dumps(build_broadcast_payload(raw, now=now), ensure_ascii=False)
    return (
        f"curl -sS -X POST {shlex.quote(endpoint)} \\\n"
        '  -H "Content-Type: application/json" \\\n'
        '  -H "x-api-key: $GALAXY_ADMIN_API_KEY" \\\n'
        f"  -d {shlex.quote(payload)}"
    )


def verify_galaxy_notification_account(account: AccountConfig) -> tuple[bool, str]:
    """Check Galaxy admin credentials without sending any notification (`GET /api/users/current`)."""
    url, key = galaxy_admin_settings(account)
    if not key:
        return (
            False,
            f"Missing GALAXY_ADMIN_API_KEY for {url}/api/notifications/broadcast "
            "(JSON/curl export & dry-run ready; set key for direct approver publish)",
        )
    try:
        resp = httpx.get(
            f"{url}/api/users/current",
            headers={"x-api-key": key, "Accept": "application/json"},
            timeout=15.0,
        )
        if resp.status_code != 200:
            return False, f"Galaxy API {url}/api/users/current returned HTTP {resp.status_code}"
        user = resp.json()
    except (httpx.HTTPError, ValueError) as exc:
        return False, f"Could not verify Galaxy admin key on {url}: {type(exc).__name__}"
    if not isinstance(user, dict) or not user.get("is_admin"):
        username = user.get("username") if isinstance(user, dict) else "unknown"
        return False, f"API key on {url} belongs to '{username}', which is not a Galaxy admin (is_admin=False)"
    return True, f"Authenticated as Galaxy admin '{user.get('username', 'admin')}' on {url}"


def publish_to_galaxy_notification(
    account: AccountConfig,
    content: str,
    dry_run: bool = False,
) -> PublishResult:
    """POST a validated broadcast notification to Galaxy `/api/notifications/broadcast`."""
    url, key = galaxy_admin_settings(account)
    problems = galaxy_notification_problems(content)
    if problems:
        return PublishResult(
            account_id=account.id,
            account_name=account.name,
            platform="galaxy_notification",
            success=False,
            dry_run=dry_run,
            error="; ".join(problems),
            content=content,
        )

    payload = build_broadcast_payload(content)
    payload_json = json.dumps(payload, ensure_ascii=False, indent=2)
    endpoint = f"{url}/api/notifications/broadcast"

    if dry_run:
        return PublishResult(
            account_id=account.id,
            account_name=account.name,
            platform="galaxy_notification",
            success=True,
            dry_run=True,
            post_id="dry-run-galaxy-broadcast",
            url=endpoint,
            content=payload_json,
        )

    if not key:
        return PublishResult(
            account_id=account.id,
            account_name=account.name,
            platform="galaxy_notification",
            success=False,
            error=f"Missing GALAXY_ADMIN_API_KEY for {endpoint} (copy the JSON/curl payload instead)",
            content=payload_json,
        )

    try:
        resp = httpx.post(
            endpoint,
            headers={"Content-Type": "application/json", "Accept": "application/json", "x-api-key": key},
            json=payload,
            timeout=20.0,
        )
        if resp.status_code in (200, 201):
            data = resp.json() if resp.text.strip() else {}
            notif = data.get("notification") if isinstance(data, dict) else None
            notif_id = str(notif.get("id")) if isinstance(notif, dict) and notif.get("id") else "broadcast"
            return PublishResult(
                account_id=account.id,
                account_name=account.name,
                platform="galaxy_notification",
                success=True,
                post_id=notif_id,
                url=f"{url}/admin/notifications",
                content=payload_json,
            )
        return PublishResult(
            account_id=account.id,
            account_name=account.name,
            platform="galaxy_notification",
            success=False,
            error=f"Galaxy API HTTP {resp.status_code}: {resp.text[:300]}",
            content=payload_json,
        )
    except httpx.HTTPError as exc:
        return PublishResult(
            account_id=account.id,
            account_name=account.name,
            platform="galaxy_notification",
            success=False,
            error=f"Galaxy broadcast request failed: {type(exc).__name__}",
            content=payload_json,
        )
