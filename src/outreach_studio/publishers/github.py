from __future__ import annotations

import base64
import os
import subprocess
from typing import Any

import httpx


def get_github_token(env_prefix: str, fallback_var: str) -> str | None:
    token = (
        os.getenv(f"{env_prefix}_GITHUB_TOKEN")
        or os.getenv(fallback_var)
        or os.getenv("GH_TOKEN")
        or os.getenv("GITHUB_TOKEN")
    )
    if token:
        return token.strip()
    try:
        res = subprocess.run(["gh", "auth", "token"], capture_output=True, text=True, check=True, timeout=5.0)
        return res.stdout.strip() or None
    except Exception:
        return None


class GitHubRepo:
    """The few GitHub REST calls needed to put files on a branch and open a PR."""

    def __init__(self, repo: str, token: str) -> None:
        self.repo = repo
        self.base = f"https://api.github.com/repos/{repo}"
        self.headers = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"}

    def permissions(self) -> dict[str, Any]:
        resp = httpx.get(self.base, headers=self.headers, timeout=15.0)
        resp.raise_for_status()
        return resp.json().get("permissions", {})

    def create_branch(self, branch: str, base: str = "main") -> None:
        ref = httpx.get(f"{self.base}/git/ref/heads/{base}", headers=self.headers, timeout=20.0)
        ref.raise_for_status()
        resp = httpx.post(
            f"{self.base}/git/refs",
            headers=self.headers,
            json={"ref": f"refs/heads/{branch}", "sha": ref.json()["object"]["sha"]},
            timeout=20.0,
        )
        resp.raise_for_status()

    def put_file(self, path: str, data: bytes, message: str, branch: str) -> str:
        """Commit one file to `branch`; returns the new commit SHA."""
        resp = httpx.put(
            f"{self.base}/contents/{path}",
            headers=self.headers,
            json={"message": message, "content": base64.b64encode(data).decode("ascii"), "branch": branch},
            timeout=60.0,
        )
        resp.raise_for_status()
        return resp.json()["commit"]["sha"]

    def open_pr(self, title: str, head: str, body: str, base: str = "main") -> tuple[int, str]:
        resp = httpx.post(
            f"{self.base}/pulls",
            headers=self.headers,
            json={"title": title, "head": head, "base": base, "body": body},
            timeout=20.0,
        )
        resp.raise_for_status()
        data = resp.json()
        return data["number"], data["html_url"]

    def merge_pr(self, number: int) -> httpx.Response:
        return httpx.put(
            f"{self.base}/pulls/{number}/merge", headers=self.headers, json={"merge_method": "squash"}, timeout=20.0
        )
