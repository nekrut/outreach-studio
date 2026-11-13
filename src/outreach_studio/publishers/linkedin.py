from __future__ import annotations

import os
import urllib.parse
from typing import Any

import httpx

from outreach_studio.config import AccountConfig
from outreach_studio.publishers import MediaFile, PublishResult

LINKEDIN_API_VERSION = os.getenv("LINKEDIN_API_VERSION") or "202610"
LINKEDIN_REST_URL = "https://api.linkedin.com/rest"
LINKEDIN_MAX_IMAGES = 20
LINKEDIN_MAX_ALT_TEXT = 4086
# Reserved characters of LinkedIn's "little text" format (same set galaxy-social escapes)
_LITTLE_TEXT_RESERVED = "\\|{}@[]()<>#*_~"
_LITTLE_TEXT_TABLE = {ord(c): f"\\{c}" for c in _LITTLE_TEXT_RESERVED}


def escape_little_text(text: str) -> str:
    """Backslash-escape little-text reserved characters so commentary is posted verbatim."""
    return text.translate(_LITTLE_TEXT_TABLE)


def _api_version() -> str:
    # Re-read at call time: .env is loaded after this module is imported
    return os.getenv("LINKEDIN_API_VERSION") or LINKEDIN_API_VERSION


def _rest_headers(access_token: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {access_token}",
        "X-Restli-Protocol-Version": "2.0.0",
        "LinkedIn-Version": _api_version(),
        "Content-Type": "application/json",
    }


def resolve_linkedin_author_urn(access_token: str) -> tuple[str | None, str]:
    """Resolve `urn:li:person:<sub_or_id>` using OpenID Connect /v2/userinfo or /v2/me."""
    headers = {
        "Authorization": f"Bearer {access_token}",
        "X-Restli-Protocol-Version": "2.0.0",
    }
    try:
        resp = httpx.get("https://api.linkedin.com/v2/userinfo", headers=headers, timeout=20.0)
        if resp.status_code == 200:
            data = resp.json()
            sub = data.get("sub")
            name = data.get("name", "")
            if sub:
                return f"urn:li:person:{sub}", f"{name} (urn:li:person:{sub})"
        # Fallback to legacy /v2/me
        resp_me = httpx.get("https://api.linkedin.com/v2/me", headers=headers, timeout=20.0)
        if resp_me.status_code == 200:
            data = resp_me.json()
            person_id = data.get("id")
            first = data.get("localizedFirstName", "")
            last = data.get("localizedLastName", "")
            if person_id:
                return f"urn:li:person:{person_id}", f"{first} {last} (urn:li:person:{person_id})"
        return None, f"HTTP {resp.status_code}: {resp.text}"
    except Exception as exc:
        return None, str(exc)


def verify_linkedin_account(account: AccountConfig) -> tuple[bool, str]:
    creds = account.get_linkedin_credentials()
    if not creds:
        return False, f"Missing {account.env_prefix}_ACCESS_TOKEN in environment"

    urn, info = resolve_linkedin_author_urn(creds["access_token"])
    if urn:
        configured_urn = creds.get("author_urn") or urn
        return True, f"Authenticated as {info} (active URN: {configured_urn})"
    if creds.get("author_urn"):
        return True, f"Token configured with explicit URN {creds['author_urn']} (userinfo check: {info})"
    return False, f"Could not verify token or resolve URN: {info}"


def _upload_image(access_token: str, author_urn: str, media: MediaFile) -> dict[str, str]:
    """Initialize an upload, PUT the bytes; returns {"id": image urn, "altText": ...}."""
    init = httpx.post(
        f"{LINKEDIN_REST_URL}/images?action=initializeUpload",
        headers=_rest_headers(access_token),
        json={"initializeUploadRequest": {"owner": author_urn}},
        timeout=30.0,
    )
    init.raise_for_status()
    value = init.json()["value"]
    put = httpx.put(
        value["uploadUrl"],
        headers={"Authorization": f"Bearer {access_token}"},
        content=media.path.read_bytes(),
        timeout=120.0,
    )
    put.raise_for_status()
    return {"id": value["image"], "altText": media.alt_text[:LINKEDIN_MAX_ALT_TEXT]}


def publish_to_linkedin(
    account: AccountConfig, content: str, dry_run: bool = False, media: list[MediaFile] | None = None
) -> PublishResult:
    def fail(error: str) -> PublishResult:
        return PublishResult(
            account_id=account.id,
            account_name=account.name,
            platform="linkedin",
            success=False,
            error=error,
            content=content,
        )

    if dry_run:
        return PublishResult(
            account_id=account.id,
            account_name=account.name,
            platform="linkedin",
            success=True,
            dry_run=True,
            post_id="urn:li:share:dry-run-id",
            url="https://www.linkedin.com/feed/update/urn:li:share:dry-run-id/",
            content=content,
        )

    creds = account.get_linkedin_credentials()
    if not creds:
        return fail(f"Missing credentials for {account.id} ({account.env_prefix}_ACCESS_TOKEN)")

    access_token = creds["access_token"]
    author_urn = creds.get("author_urn", "")
    if not author_urn:
        resolved_urn, err = resolve_linkedin_author_urn(access_token)
        if not resolved_urn:
            return fail(f"Could not resolve LinkedIn Author URN: {err}")
        author_urn = resolved_urn
    elif not author_urn.startswith("urn:li:"):
        author_urn = f"urn:li:person:{author_urn}"

    payload: dict[str, Any] = {
        "author": author_urn,
        "commentary": escape_little_text(content),
        "visibility": "PUBLIC",
        "distribution": {
            "feedDistribution": "MAIN_FEED",
            "targetEntities": [],
            "thirdPartyDistributionChannels": [],
        },
        "lifecycleState": "PUBLISHED",
        "isReshareDisabledByAuthor": False,
    }

    try:
        if media:
            if len(media) > LINKEDIN_MAX_IMAGES:
                return fail(f"LinkedIn allows at most {LINKEDIN_MAX_IMAGES} images per post, got {len(media)}")
            images = [_upload_image(access_token, author_urn, m) for m in media]
            payload["content"] = {"media": images[0]} if len(images) == 1 else {"multiImage": {"images": images}}
    except httpx.HTTPStatusError as exc:
        return fail(f"LinkedIn image upload HTTP {exc.response.status_code}: {exc.response.text}")
    except Exception as exc:
        return fail(f"LinkedIn image upload failed: {exc}")

    try:
        resp = httpx.post(
            f"{LINKEDIN_REST_URL}/posts",
            headers=_rest_headers(access_token),
            json=payload,
            timeout=30.0,
        )
        if resp.status_code in (200, 201):
            post_urn = resp.headers.get("x-restli-id") or ""
            return PublishResult(
                account_id=account.id,
                account_name=account.name,
                platform="linkedin",
                success=True,
                post_id=post_urn or None,
                url=f"https://www.linkedin.com/feed/update/{post_urn}/" if post_urn else None,
                content=content,
            )
        return fail(f"LinkedIn API HTTP {resp.status_code}: {resp.text}")
    except Exception as exc:
        return fail(str(exc))


def build_linkedin_oauth_url(
    client_id: str,
    redirect_uri: str = "http://localhost:8765/callback",
    scopes: str = "openid profile w_member_social",
) -> str:
    params = {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "scope": scopes,
        "state": "outreach_studio",
    }
    return f"https://www.linkedin.com/oauth/v2/authorization?{urllib.parse.urlencode(params)}"


def exchange_linkedin_code(
    client_id: str,
    client_secret: str,
    code: str,
    redirect_uri: str = "http://localhost:8765/callback",
) -> dict[str, Any]:
    """Returns the token JSON (access_token, expires_in seconds, ...)."""
    resp = httpx.post(
        "https://www.linkedin.com/oauth/v2/accessToken",
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": redirect_uri,
            "client_id": client_id,
            "client_secret": client_secret,
        },
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        timeout=20.0,
    )
    resp.raise_for_status()
    return resp.json()


def introspect_linkedin_token(client_id: str, client_secret: str, token: str) -> dict[str, Any]:
    """Token introspection (active, status, expires_at epoch seconds). Raises httpx errors."""
    resp = httpx.post(
        "https://www.linkedin.com/oauth/v2/introspectToken",
        data={"client_id": client_id, "client_secret": client_secret, "token": token},
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        timeout=20.0,
    )
    resp.raise_for_status()
    return resp.json()


def linkedin_token_expiry(account: AccountConfig) -> dict[str, Any] | None:
    """{"active", "expires_at", "status"} for a LinkedIn account's token, or None if not checkable."""
    if account.platform != "linkedin":
        return None
    creds = account.get_linkedin_credentials()
    client_id = (os.getenv("LINKEDIN_CLIENT_ID") or "").strip()
    client_secret = (os.getenv("LINKEDIN_CLIENT_SECRET") or "").strip()
    if not creds or not client_id or not client_secret:
        return None
    try:
        data = introspect_linkedin_token(client_id, client_secret, creds["access_token"])
        active = bool(data.get("active"))
        expires_at = data.get("expires_at")
        return {
            "active": active,
            "expires_at": int(expires_at) if expires_at is not None else None,
            "status": str(data.get("status") or ("active" if active else "inactive")),
        }
    except Exception:
        return None
