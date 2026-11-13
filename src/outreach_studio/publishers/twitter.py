from __future__ import annotations

import base64
import hashlib
import hmac
import re
import secrets
import time
import unicodedata
import urllib.parse
from typing import Any

import httpx

from outreach_studio.config import AccountConfig
from outreach_studio.publishers import MediaFile, PublishResult

X_MAX_IMAGES = 4
X_URL_LENGTH = 23
# twitter-text: a link never ends in . , ) ! ? ' " etc.; X counts that trailing character on its own
_URL_END = r"[a-z0-9=_#/+&-]"
_LABEL = r"[a-z0-9][a-z0-9-]*\."
# Bare domains X links on their own (no path needed); other two-letter (country) TLDs need a path or a label in
# front: bit.ly/x and galaxy.ac.uk are links, bit.ly is not
_BARE_TLDS = (
    "org|com|net|edu|gov|mil|int|info|biz|app|dev|science|xyz|online|site|tech|news|blog|cloud|page|link|live|bio"
    "|academy|community|tools|training|software|network|systems|institute|foundation|education|health|email"
    "|world|global|social|media|digital|events|io|eu|de|ai|co|tv"
)
# Links X shortens to t.co (23 chars), after twitter-text. Never starts right after a letter, digit, @, $, # (or,
# for bare domains, after - _ . /): emails and mid-word dots are not links, and each run of dotted words is tried
# from its start only, which keeps this linear (it was quadratic on "a.a.a.a…").
X_URL_RE = re.compile(
    rf"(?<![a-z0-9@$#])https?://\S*{_URL_END}"
    rf"|(?<![a-z0-9@$#_./-])"
    rf"(?:(?:{_LABEL}){{2,}}[a-z]{{2}}|{_LABEL}[a-z]{{2}}(?=/)|(?:{_LABEL})+(?:{_BARE_TLDS}))(?![a-z0-9@+-])"
    rf"(?:/(?:\S*{_URL_END})?)?",
    re.IGNORECASE,
)


def _x_weight(text: str) -> int:
    # twitter-text v3: these code point ranges count 1, everything else (CJK, emoji, ...) counts 2
    return sum(
        1 if cp <= 4351 or 8192 <= cp <= 8205 or 8208 <= cp <= 8223 or 8242 <= cp <= 8247 else 2
        for cp in map(ord, text)
    )


def x_weighted_length(text: str) -> int:
    """Length as X counts it toward the 280 limit."""
    text = unicodedata.normalize("NFC", text)
    total, pos = 0, 0
    for m in X_URL_RE.finditer(text):
        total += _x_weight(text[pos : m.start()]) + X_URL_LENGTH
        pos = m.end()
    return total + _x_weight(text[pos:])


def _percent_encode(val: str) -> str:
    return urllib.parse.quote(str(val), safe="-._~")


def build_oauth1_header(
    method: str,
    url: str,
    api_key: str,
    api_secret: str,
    access_token: str = "",
    access_token_secret: str = "",
    extra_oauth_params: dict[str, str] | None = None,
    query_params: dict[str, str] | None = None,
) -> str:
    oauth_params: dict[str, str] = {
        "oauth_consumer_key": api_key,
        "oauth_nonce": secrets.token_hex(16),
        "oauth_signature_method": "HMAC-SHA1",
        "oauth_timestamp": str(int(time.time())),
        "oauth_version": "1.0",
    }
    if access_token:
        oauth_params["oauth_token"] = access_token
    if extra_oauth_params:
        oauth_params.update(extra_oauth_params)

    all_params: dict[str, str] = {**oauth_params}
    if query_params:
        all_params.update(query_params)

    sorted_items = sorted((_percent_encode(k), _percent_encode(v)) for k, v in all_params.items())
    param_str = "&".join(f"{k}={v}" for k, v in sorted_items)

    parsed = urllib.parse.urlsplit(url)
    base_url = f"{parsed.scheme}://{parsed.netloc}{parsed.path}"
    base_string = "&".join(
        [
            method.upper(),
            _percent_encode(base_url),
            _percent_encode(param_str),
        ]
    )
    signing_key = f"{_percent_encode(api_secret)}&{_percent_encode(access_token_secret)}"
    digest = hmac.new(signing_key.encode("utf-8"), base_string.encode("utf-8"), hashlib.sha1).digest()
    signature = base64.b64encode(digest).decode("utf-8")
    oauth_params["oauth_signature"] = signature

    header_parts = [f'{_percent_encode(k)}="{_percent_encode(v)}"' for k, v in sorted(oauth_params.items())]
    return "OAuth " + ", ".join(header_parts)


def verify_twitter_account(account: AccountConfig) -> tuple[bool, str]:
    creds = account.get_twitter_credentials()
    if not creds:
        return False, f"Missing {account.env_prefix}_* credentials in environment"

    url = "https://api.x.com/2/users/me"
    auth_header = build_oauth1_header(
        "GET",
        url,
        api_key=creds["api_key"],
        api_secret=creds["api_secret"],
        access_token=creds["access_token"],
        access_token_secret=creds["access_token_secret"],
    )
    try:
        resp = httpx.get(url, headers={"Authorization": auth_header}, timeout=20.0)
        if resp.status_code == 200:
            data = resp.json().get("data", {})
            username = data.get("username", "unknown")
            name = data.get("name", "")
            return True, f"Authenticated as @{username} ({name})"
        return False, f"HTTP {resp.status_code}: {resp.text}"
    except Exception as exc:
        return False, str(exc)


def _upload_image(creds: dict[str, str], media: MediaFile) -> str:
    """Upload one image (v2 simple upload) and set its alt text; returns the media id."""
    url = "https://api.x.com/2/media/upload"
    # Multipart body params are not part of the OAuth1 signature, only oauth_* params
    resp = httpx.post(
        url,
        headers={"Authorization": build_oauth1_header("POST", url, **creds)},
        files={"media": (media.name, media.path.read_bytes(), media.content_type)},
        data={"media_category": "tweet_image"},
        timeout=120.0,
    )
    resp.raise_for_status()
    media_id = str(resp.json()["data"]["id"])
    if media.alt_text:
        meta_url = "https://api.x.com/2/media/metadata"
        meta = httpx.post(
            meta_url,
            headers={"Authorization": build_oauth1_header("POST", meta_url, **creds)},
            json={"id": media_id, "metadata": {"alt_text": {"text": media.alt_text[:1000]}}},
            timeout=30.0,
        )
        meta.raise_for_status()
    return media_id


def publish_to_twitter(
    account: AccountConfig, content: str, dry_run: bool = False, media: list[MediaFile] | None = None
) -> PublishResult:
    if dry_run:
        return PublishResult(
            account_id=account.id,
            account_name=account.name,
            platform="twitter",
            success=True,
            dry_run=True,
            post_id="dry-run-tweet-id",
            url="https://x.com/i/web/status/dry-run-tweet-id",
            content=content,
        )

    creds = account.get_twitter_credentials()
    if not creds:
        return PublishResult(
            account_id=account.id,
            account_name=account.name,
            platform="twitter",
            success=False,
            error=f"Missing credentials for {account.id} ({account.env_prefix}_*)",
            content=content,
        )

    url = "https://api.x.com/2/tweets"
    try:
        payload: dict[str, Any] = {"text": content}
        if media:
            if len(media) > X_MAX_IMAGES:
                raise ValueError(f"X allows at most {X_MAX_IMAGES} images per post, got {len(media)}")
            payload["media"] = {"media_ids": [_upload_image(creds, m) for m in media]}
        resp = httpx.post(
            url,
            headers={
                "Authorization": build_oauth1_header("POST", url, **creds),
                "Content-Type": "application/json",
            },
            json=payload,
            timeout=30.0,
        )
        if resp.status_code in (200, 201):
            data: dict[str, Any] = resp.json().get("data", {})
            tweet_id = str(data.get("id", ""))
            return PublishResult(
                account_id=account.id,
                account_name=account.name,
                platform="twitter",
                success=True,
                post_id=tweet_id,
                url=f"https://x.com/i/web/status/{tweet_id}" if tweet_id else None,
                content=content,
            )
        return PublishResult(
            account_id=account.id,
            account_name=account.name,
            platform="twitter",
            success=False,
            error=f"X API HTTP {resp.status_code}: {resp.text}",
            content=content,
        )
    except httpx.HTTPStatusError as exc:
        return PublishResult(
            account_id=account.id,
            account_name=account.name,
            platform="twitter",
            success=False,
            error=f"X media upload HTTP {exc.response.status_code}: {exc.response.text}",
            content=content,
        )
    except Exception as exc:
        return PublishResult(
            account_id=account.id,
            account_name=account.name,
            platform="twitter",
            success=False,
            error=str(exc),
            content=content,
        )


def start_twitter_pin_oauth(api_key: str, api_secret: str) -> tuple[str, str, str]:
    """Step 1 of OAuth 1.0a PIN flow to authorize a 2nd Twitter account using the same X App."""
    req_url = "https://api.x.com/oauth/request_token"
    auth_header = build_oauth1_header(
        "POST",
        req_url,
        api_key=api_key,
        api_secret=api_secret,
        extra_oauth_params={"oauth_callback": "oob"},
    )
    resp = httpx.post(req_url, headers={"Authorization": auth_header}, timeout=20.0)
    resp.raise_for_status()
    parsed = dict(urllib.parse.parse_qsl(resp.text))
    oauth_token = parsed["oauth_token"]
    oauth_token_secret = parsed["oauth_token_secret"]
    authorize_url = f"https://api.x.com/oauth/authorize?oauth_token={oauth_token}"
    return authorize_url, oauth_token, oauth_token_secret


def finish_twitter_pin_oauth(
    api_key: str,
    api_secret: str,
    oauth_token: str,
    oauth_token_secret: str,
    pin_verifier: str,
) -> dict[str, str]:
    """Step 2 of OAuth 1.0a PIN flow: exchange PIN verifier for permanent Access Token & Secret."""
    acc_url = "https://api.x.com/oauth/access_token"
    auth_header = build_oauth1_header(
        "POST",
        acc_url,
        api_key=api_key,
        api_secret=api_secret,
        access_token=oauth_token,
        access_token_secret=oauth_token_secret,
        extra_oauth_params={"oauth_verifier": pin_verifier.strip()},
    )
    resp = httpx.post(acc_url, headers={"Authorization": auth_header}, timeout=20.0)
    resp.raise_for_status()
    return dict(urllib.parse.parse_qsl(resp.text))
