from __future__ import annotations

import json
import os
import re
import secrets
import sqlite3
import threading
import time
import urllib.parse
from dataclasses import dataclass
from pathlib import Path

import httpx

USERS_FILE = Path(__file__).resolve().parents[2] / "users.json"
SESSIONS_FILE = Path(__file__).resolve().parents[2] / "sessions.db"
SESSION_TTL_SECONDS = 12 * 3600
OAUTH_STATE_TTL_SECONDS = 10 * 60
MAX_OAUTH_STATES = 1000
ROLES = ("approver", "editor")

GITHUB_AUTHORIZE_URL = "https://github.com/login/oauth/authorize"
GITHUB_TOKEN_URL = "https://github.com/login/oauth/access_token"
GITHUB_USER_URL = "https://api.github.com/user"

_LOGIN_RE = re.compile(r"^[a-z0-9](?:[a-z0-9]|-(?=[a-z0-9])){0,38}$")


def users_file() -> Path:
    return Path(os.getenv("OUTREACH_USERS_FILE") or USERS_FILE)


def sessions_file() -> Path:
    return Path(os.getenv("OUTREACH_SESSIONS_FILE") or SESSIONS_FILE)


def normalize_login(login: str) -> str:
    """Lowercase a GitHub handle (leading @ allowed); ValueError if it isn't a valid handle."""
    handle = (login or "").strip().lstrip("@").lower()
    if not _LOGIN_RE.match(handle):
        raise ValueError(f"Not a valid GitHub handle: {login!r}")
    return handle


def load_users(path: Path | None = None) -> dict[str, dict]:
    """Allowlist as {login: {"role": ...}}; entries without a known role (e.g. old password hashes) are ignored."""
    path = path or users_file()
    if not path.exists():
        return {}
    raw = json.loads(path.read_text(encoding="utf-8") or "{}")
    if not isinstance(raw, dict):
        raise ValueError(f"{path} must contain a JSON object")
    users: dict[str, dict] = {}
    for login, entry in raw.items():
        if isinstance(entry, dict) and entry.get("role") in ROLES:
            users[str(login).lower()] = dict(entry)
    return users


def save_users(users: dict[str, dict], path: Path | None = None) -> None:
    path = path or users_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(4)}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(users, indent=2, sort_keys=True) + "\n")
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)
    path.chmod(0o600)


def get_role(login: str | None, path: Path | None = None) -> str | None:
    if not login:
        return None
    entry = load_users(path).get(login.strip().lstrip("@").lower())
    return entry["role"] if entry else None


def role_for_github_user(login: str, user_id: int, path: Path | None = None) -> str | None:
    """Role for a GitHub sign-in. The account's numeric id is pinned at its first sign-in and must match later:
    GitHub frees the handle of a renamed or deleted account, and whoever registers it must not inherit the role.
    (To re-pin, e.g. after the person switched accounts: user-remove, then user-add.)"""
    users = load_users(path)
    entry = users.get((login or "").strip().lstrip("@").lower())
    if entry is None:
        return None
    if entry.get("github_id") is None:
        entry["github_id"] = user_id
        save_users(users, path)
    elif entry["github_id"] != user_id:
        return None
    return entry["role"]


def add_user(login: str, role: str = "editor", path: Path | None = None) -> None:
    """Allowlist a GitHub handle, or change the role of one already listed."""
    if role not in ROLES:
        raise ValueError(f"Unknown role {role!r}; expected one of {', '.join(ROLES)}")
    handle = normalize_login(login)
    users = load_users(path)
    users[handle] = {**users.get(handle, {}), "role": role}
    save_users(users, path)


def remove_user(login: str, path: Path | None = None) -> bool:
    handle = (login or "").strip().lstrip("@").lower()
    users = load_users(path)
    if users.pop(handle, None) is None:
        return False
    save_users(users, path)
    if path is None and sessions_file().exists():
        SessionStore().delete_user(handle)
    return True


@dataclass
class Session:
    token: str
    user: str
    csrf: str
    expires: float


_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS sessions (
    token TEXT PRIMARY KEY,
    user TEXT NOT NULL,
    csrf TEXT NOT NULL,
    expires REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_sessions_expires ON sessions (expires);
CREATE INDEX IF NOT EXISTS idx_sessions_user ON sessions (lower(user));
CREATE TABLE IF NOT EXISTS oauth_states (
    state TEXT PRIMARY KEY,
    expires REAL NOT NULL,
    created REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_oauth_states_expires ON oauth_states (expires);
"""


class SessionStore:
    """SQLite-backed sessions and OAuth states; survives server restarts with 0600 file permissions."""

    def __init__(
        self,
        ttl: float = SESSION_TTL_SECONDS,
        path: Path | str | None = None,
        state_ttl: float = OAUTH_STATE_TTL_SECONDS,
    ) -> None:
        self._ttl = ttl
        self._state_ttl = state_ttl
        self._path = Path(path) if path is not None else sessions_file()
        self._lock = threading.Lock()
        self._init_db()

    @property
    def path(self) -> Path:
        return self._path

    def _ensure_file_mode(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self._path, os.O_CREAT | os.O_RDWR, 0o600)
        os.close(fd)
        self._path.chmod(0o600)

    def _connect(self) -> sqlite3.Connection:
        self._ensure_file_mode()
        conn = sqlite3.connect(self._path, timeout=10.0)
        conn.execute("PRAGMA journal_mode=TRUNCATE")
        return conn

    def _init_db(self) -> None:
        with self._lock:
            conn = self._connect()
            try:
                with conn:
                    conn.executescript(_SCHEMA_SQL)
            finally:
                conn.close()
            self._path.chmod(0o600)

    def prune_expired(self, now: float | None = None) -> int:
        ts = time.time() if now is None else now
        with self._lock:
            conn = self._connect()
            try:
                with conn:
                    cur = conn.execute("DELETE FROM sessions WHERE expires < ?", (ts,))
                    conn.execute("DELETE FROM oauth_states WHERE expires < ?", (ts,))
                    return cur.rowcount
            finally:
                conn.close()

    def create(self, user: str) -> Session:
        now = time.time()
        session = Session(
            token=secrets.token_urlsafe(32),
            user=user,
            csrf=secrets.token_urlsafe(32),
            expires=now + self._ttl,
        )
        with self._lock:
            conn = self._connect()
            try:
                with conn:
                    conn.execute("DELETE FROM sessions WHERE expires < ?", (now,))
                    conn.execute(
                        "INSERT INTO sessions (token, user, csrf, expires) VALUES (?, ?, ?, ?)",
                        (session.token, session.user, session.csrf, session.expires),
                    )
            finally:
                conn.close()
        return session

    def get(self, token: str | None) -> Session | None:
        if not token:
            return None
        now = time.time()
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT token, user, csrf, expires FROM sessions WHERE token = ?",
                    (token,),
                ).fetchone()
                if row is None:
                    return None
                if row[3] < now:
                    with conn:
                        conn.execute("DELETE FROM sessions WHERE token = ?", (token,))
                    return None
                return Session(token=row[0], user=row[1], csrf=row[2], expires=row[3])
            finally:
                conn.close()

    def delete(self, token: str | None) -> None:
        if not token:
            return
        with self._lock:
            conn = self._connect()
            try:
                with conn:
                    conn.execute("DELETE FROM sessions WHERE token = ?", (token,))
            finally:
                conn.close()

    def delete_user(self, user: str) -> int:
        handle = (user or "").strip().lstrip("@").lower()
        if not handle:
            return 0
        with self._lock:
            conn = self._connect()
            try:
                with conn:
                    cur = conn.execute("DELETE FROM sessions WHERE lower(user) = ?", (handle,))
                    return cur.rowcount
            finally:
                conn.close()

    def create_oauth_state(self) -> str:
        now = time.time()
        state = secrets.token_urlsafe(32)
        with self._lock:
            conn = self._connect()
            try:
                with conn:
                    conn.execute("DELETE FROM oauth_states WHERE expires < ?", (now,))
                    count = conn.execute("SELECT COUNT(*) FROM oauth_states").fetchone()[0]
                    if count >= MAX_OAUTH_STATES:
                        overflow = count - MAX_OAUTH_STATES + 1
                        conn.execute(
                            "DELETE FROM oauth_states WHERE state IN ("
                            "SELECT state FROM oauth_states ORDER BY created ASC, rowid ASC LIMIT ?"
                            ")",
                            (overflow,),
                        )
                    conn.execute(
                        "INSERT INTO oauth_states (state, expires, created) VALUES (?, ?, ?)",
                        (state, now + self._state_ttl, now),
                    )
            finally:
                conn.close()
        return state

    def consume_oauth_state(self, state: str | None) -> bool:
        if not state:
            return False
        now = time.time()
        with self._lock:
            conn = self._connect()
            try:
                with conn:
                    row = conn.execute("SELECT expires FROM oauth_states WHERE state = ?", (state,)).fetchone()
                    conn.execute("DELETE FROM oauth_states WHERE state = ?", (state,))
                return row is not None and row[0] >= now
            finally:
                conn.close()


def oauth_settings() -> tuple[str, str, str]:
    return (
        (os.getenv("GITHUB_OAUTH_CLIENT_ID") or "").strip(),
        (os.getenv("GITHUB_OAUTH_CLIENT_SECRET") or "").strip(),
        (os.getenv("OUTREACH_PUBLIC_URL") or "").strip().rstrip("/"),
    )


def redirect_uri(public_url: str) -> str:
    return public_url.rstrip("/") + "/auth/callback"


def github_authorize_url(client_id: str, redirect_uri: str, state: str) -> str:
    query = urllib.parse.urlencode(
        {"client_id": client_id, "redirect_uri": redirect_uri, "state": state, "allow_signup": "false"}
    )
    return f"{GITHUB_AUTHORIZE_URL}?{query}"


def github_exchange_code(client_id: str, client_secret: str, code: str, redirect_uri: str) -> str:
    """Trade the callback code for an access token; ValueError on any failure."""
    try:
        resp = httpx.post(
            GITHUB_TOKEN_URL,
            data={"client_id": client_id, "client_secret": client_secret, "code": code, "redirect_uri": redirect_uri},
            headers={"Accept": "application/json"},
            timeout=15.0,
        )
        resp.raise_for_status()
        data = resp.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise ValueError(f"GitHub token exchange failed: {type(exc).__name__}") from exc
    if not isinstance(data, dict):
        raise ValueError("GitHub token exchange failed: unexpected response")
    if data.get("error"):
        raise ValueError(f"GitHub token exchange failed: {data.get('error_description') or data['error']}")
    token = data.get("access_token")
    if not token:
        raise ValueError("GitHub token exchange failed: no access token in response")
    return token


def github_user(access_token: str) -> tuple[str, int]:
    """(login, numeric id) of the token's owner; ValueError on any failure."""
    try:
        resp = httpx.get(
            GITHUB_USER_URL,
            headers={"Authorization": f"Bearer {access_token}", "Accept": "application/vnd.github+json"},
            timeout=15.0,
        )
        resp.raise_for_status()
        data = resp.json()
        login, user_id = data.get("login"), data.get("id")
    except (httpx.HTTPError, ValueError, AttributeError) as exc:
        raise ValueError(f"Could not read GitHub user: {type(exc).__name__}") from exc
    if not isinstance(login, str) or not login or type(user_id) is not int:
        raise ValueError("Could not read GitHub user: no login or id in response")
    return login, user_id
