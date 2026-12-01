from __future__ import annotations

import os
import struct
import time
import zlib
from collections.abc import Callable
from pathlib import Path

import httpx
import pytest

from outreach_studio import config as config_mod
from outreach_studio.config import StudioConfig
from outreach_studio.publishers import galaxy_hub

REPO = Path(__file__).resolve().parents[1]

# Real credentials from .env must never reach a test (cli.py loads .env at import time)
_SECRET_PREFIXES = (
    "TWITTER_",
    "LINKEDIN_",
    "GALAXY_HUB_",
    "GALAXY_SOCIAL_",
    "GALAXY_ADMIN_",
    "GALAXY_API_",
    "GITHUB_OAUTH_",
    "SLACK_",
    "OUTREACH_",
)
_SECRET_NAMES = ("GH_TOKEN", "GITHUB_TOKEN", "ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY")


def _no_network(*args, **kwargs):
    raise RuntimeError("real network access is disabled in tests")


@pytest.fixture(autouse=True)
def isolated_env(tmp_path, monkeypatch):
    for name in list(os.environ):
        if name.startswith(_SECRET_PREFIXES) or name in _SECRET_NAMES:
            monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("OUTREACH_USERS_FILE", str(tmp_path / "users.json"))
    monkeypatch.setenv("OUTREACH_SESSIONS_FILE", str(tmp_path / "sessions.db"))
    # Tests never read the author's real writing repo; style tests build their own
    monkeypatch.setenv("OUTREACH_STYLE_PATH", str(tmp_path / "no-writing-repo"))
    # ...nor agy's private HOME, where a real Google sign-in may live
    monkeypatch.setenv("OUTREACH_AGY_HOME", str(tmp_path / "agy-home"))
    # ...nor the real Galaxy Hub checkout's contributor list (approval checks authors against it)
    monkeypatch.setattr(galaxy_hub, "DEFAULT_HUB_LOCAL_PATH", tmp_path / "no-hub")
    monkeypatch.setattr(config_mod, "load_dotenv", lambda *a, **k: False)
    # Module-level httpx helpers are what publishers/auth/notify use; tests patch them explicitly
    for fn in ("get", "post", "put", "patch", "delete", "request"):
        monkeypatch.setattr(httpx, fn, _no_network)


@pytest.fixture()
def cfg() -> StudioConfig:
    return StudioConfig.load(REPO / "tests" / "accounts.yaml")


def png_bytes(w: int = 2, h: int = 2) -> bytes:
    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    raw = b"".join(b"\x00" + b"\xff\x00\x00" * w for _ in range(h))
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(raw))
        + chunk(b"IEND", b"")
    )


JPEG = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00" + b"\x00" * 32 + b"\xff\xd9"
GIF = (
    b"GIF89a\x01\x00\x01\x00\x80\x00\x00\x00\x00\x00\xff\xff\xff!\xf9\x04\x01\x00\x00\x00\x00"
    b",\x00\x00\x00\x00\x01\x00\x01\x00\x00\x02\x02D\x01\x00;"
)


def wait_for(cond: Callable[[], object], timeout: float = 10.0, what: str = "condition") -> object:
    end = time.time() + timeout
    while time.time() < end:
        value = cond()
        if value:
            return value
        time.sleep(0.05)
    raise AssertionError(f"timed out waiting for {what}")


class FakeResponse:
    def __init__(self, status_code: int = 200, json_data=None, text: str = "", headers: dict | None = None):
        self.status_code = status_code
        self._json = json_data
        self.text = text or ("" if json_data is None else str(json_data))
        self.headers = httpx.Headers(headers or {})

    def json(self):
        if self._json is None:
            raise ValueError("no json")
        return self._json

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            request = httpx.Request("GET", "https://example.invalid")
            raise httpx.HTTPStatusError(
                f"HTTP {self.status_code}", request=request, response=httpx.Response(self.status_code, text=self.text)
            )
