from __future__ import annotations

from pathlib import Path

from pydantic import BaseModel


class PublishResult(BaseModel):
    account_id: str
    account_name: str
    platform: str
    success: bool
    dry_run: bool = False
    post_id: str | None = None
    url: str | None = None
    error: str | None = None
    content: str = ""


class MediaFile(BaseModel):
    """An uploaded image to attach to a post."""

    path: Path
    name: str
    content_type: str
    alt_text: str = ""
