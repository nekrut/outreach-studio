from __future__ import annotations

import datetime as dt
import hashlib
import os
import re
import shutil
import tempfile
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

from outreach_studio.config import AccountConfig, StudioConfig
from outreach_studio.generator import (
    ChatReply,
    ImageInfo,
    LLMError,
    SourceDoc,
    VideoInfo,
    chat_turn,
    draft_alt_text,
    generate_posts,
)
from outreach_studio.image_import import (
    Found,
    ImportProblem,
    Origin,
    collect,
    document_images,
    hub_post_images,
    web_images,
)
from outreach_studio.publishers import MediaFile, PublishResult
from outreach_studio.publishers import galaxy_hub as _galaxy_hub
from outreach_studio.publishers.galaxy_hub import (
    apply_hub_video_embed,
    hub_author_problems,
    parse_or_format_hub_markdown,
    publish_to_galaxy_hub,
    split_hub_frontmatter,
    unplaced_hub_images,
)
from outreach_studio.publishers.galaxy_notification import (
    galaxy_notification_length,
    galaxy_notification_problems,
    parse_or_format_galaxy_notification,
    publish_to_galaxy_notification,
)
from outreach_studio.publishers.galaxy_social import (
    SocialPost,
    publish_galaxy_social_batch,
    publish_to_galaxy_social,
)
from outreach_studio.publishers.linkedin import publish_to_linkedin
from outreach_studio.publishers.twitter import publish_to_twitter, x_weighted_length
from outreach_studio.sources import Extracted

CAMPAIGNS_DIR = Path(__file__).resolve().parents[2] / "campaigns"
SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")
ACCOUNT_ID_RE = re.compile(r"^[A-Za-z0-9_-]+$")
MEDIA_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]*$")
MAX_IMAGE_BYTES = 5 * 1024 * 1024
MAX_SUBTITLE_BYTES = 2 * 1024 * 1024
MAX_VIDEO_CLIP_BYTES = 50 * 1024 * 1024
MAX_VIDEO_ASSETS = 6
IMAGE_TYPES = {"image/jpeg": "jpg", "image/png": "png", "image/gif": "gif"}
VIDEO_CLIP_TYPES = {"video/mp4": "mp4", "video/webm": "webm"}
MAX_IMAGES = {"twitter": 4, "linkedin": 20, "galaxy_social": 20, "galaxy_hub": 20}  # per channel
MAX_CAMPAIGN_IMAGES = 20  # in a campaign's Files


def _now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def _atomic_write(path: Path, text: str) -> None:
    # Background jobs save while request threads load: never expose a half-written file
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


class CampaignEvent(BaseModel):
    at: str
    user: str
    action: str  # "created" | "edited" | "revised" | "approved" | "retried" | ...
    detail: str = ""


class MediaItem(BaseModel):
    """An image in the campaign's Files (<slug>/images/). Channels pick from these; alt text is shared."""

    name: str
    content_type: str
    size: int
    sha256: str = ""  # of the file: approval is tied to these exact bytes (a removed name can be reused)
    alt_text: str = ""
    alt_confirmed: bool = False
    uploaded_by: str | None = None


class ChatMessage(BaseModel):
    at: str = Field(default_factory=_now_iso)
    user: str
    role: Literal["user", "assistant", "system"]
    text: str
    changed: list[str] = Field(default_factory=list)


class SourceItem(BaseModel):
    """A file or web page the AI reads before writing (never published). Stored in <slug>/sources/."""

    kind: Literal["file", "url"]
    label: str  # the uploaded file's name, or the URL
    title: str = ""  # a web page's title
    file: str = ""  # the original (uploads and fetched PDFs)
    text_file: str = ""  # the text the AI reads; empty for a scanned PDF
    content_type: str = ""
    size: int = 0
    pages: int = 0
    chars: int = 0
    scanned: bool = False  # a PDF without a text layer: Gemini reads its pages
    added_by: str | None = None
    added_at: str = Field(default_factory=_now_iso)


class VideoAsset(BaseModel):
    """A subtitle track (.srt/.vtt) or short native clip (.mp4/.webm) stored in <slug>/video/."""

    name: str
    kind: Literal["subtitles", "clip"]
    content_type: str
    size: int
    sha256: str = ""
    uploaded_by: str | None = None


class CampaignItem(BaseModel):
    account_id: str
    account_name: str
    platform: str
    max_length: int
    enabled: bool = True
    content: str
    published: bool = False
    publish_url: str | None = None
    publish_error: str | None = None
    images: list[str] = Field(default_factory=list)  # names from Campaign.images, in posting order
    media: list[MediaItem] = Field(default_factory=list)  # per-channel images from before the Files pane (see load)


class Campaign(BaseModel):
    slug: str
    prompt: str
    url: str | None = None
    created_at: str
    status: str = "draft"  # "draft" | "published"
    created_by: str | None = None
    approved_by: str | None = None
    approved_at: str | None = None
    authors: list[str] = Field(default_factory=list)
    video_url: str | None = None
    video_title: str = ""
    video_series_url: str = ""
    video_thumbnail: str | None = None  # image name in Campaign.images
    video_assets: list[VideoAsset] = Field(default_factory=list)
    archived: bool = False
    busy: str | None = None  # label of the running background job
    items: dict[str, CampaignItem] = Field(default_factory=dict)
    history: list[CampaignEvent] = Field(default_factory=list)
    chat: list[ChatMessage] = Field(default_factory=list)
    sources: list[SourceItem] = Field(default_factory=list)
    images: list[MediaItem] = Field(default_factory=list)

    def log(self, user: str, action: str, detail: str = "") -> None:
        self.history.append(CampaignEvent(at=_now_iso(), user=user, action=action, detail=detail))

    def image(self, name: str) -> MediaItem | None:
        return next((m for m in self.images if m.name == name), None)

    def video_asset(self, name: str) -> VideoAsset | None:
        return next((a for a in self.video_assets if a.name == name), None)

    def save(self, campaigns_dir: Path = CAMPAIGNS_DIR, current: bool = False) -> Path:
        """Write <slug>.json. current=True also copies it to current.json, the campaign `outreach approve`
        publishes by default: only `outreach draft` sets it, never the dashboard's saves of other campaigns."""
        campaigns_dir.mkdir(parents=True, exist_ok=True)
        payload = self.model_dump_json(indent=2)
        path = campaigns_dir / f"{self.slug}.json"
        _atomic_write(path, payload)
        if current:
            _atomic_write(campaigns_dir / "current.json", payload)
        _atomic_write(campaigns_dir / "dashboard.md", render_campaign_markdown(self))
        return path

    @classmethod
    def load(cls, path: str | Path | None = None) -> "Campaign":
        target = Path(path) if path else (CAMPAIGNS_DIR / "current.json")
        if not target.exists():
            raise FileNotFoundError(f"No active campaign found at {target}. Run `outreach draft` first.")
        campaign = cls.model_validate_json(target.read_text(encoding="utf-8"))
        _adopt_channel_media(campaign, target.parent)
        return campaign

    @classmethod
    def load_slug(cls, slug: str, campaigns_dir: Path = CAMPAIGNS_DIR) -> "Campaign":
        if not SLUG_RE.match(slug):
            raise FileNotFoundError(f"Invalid campaign slug: {slug!r}")
        return cls.load(campaigns_dir / f"{slug}.json")


def list_campaigns(campaigns_dir: Path = CAMPAIGNS_DIR, include_archived: bool = False) -> list[Campaign]:
    campaigns = []
    for path in campaigns_dir.glob("*.json"):
        if path.name == "current.json":
            continue
        try:
            campaign = Campaign.load(path)
        except Exception:
            continue
        if campaign.archived and not include_archived:
            continue
        campaigns.append(campaign)
    return sorted(campaigns, key=lambda c: c.created_at, reverse=True)


def _clean_authors(authors: list[str] | None) -> list[str]:
    cleaned: list[str] = []
    for a in authors or []:
        a = a.strip().lstrip("@").strip()
        if a and a not in cleaned:
            cleaned.append(a)
    return cleaned


def _unique_slug(prompt: str, now: dt.datetime, campaigns_dir: Path) -> str:
    words = re.sub(r"[^a-z0-9]+", "-", prompt.lower()).strip("-")[:36].strip("-") or "news"
    base = f"{now.strftime('%Y-%m-%d')}-{words}"

    def taken(s: str) -> bool:
        return (campaigns_dir / f"{s}.json").exists() or (campaigns_dir / s).exists()

    slug = base
    if taken(slug):
        slug = f"{base}-{now.strftime('%H%M%S')}"
    n = 2
    while taken(slug):
        slug = f"{base}-{now.strftime('%H%M%S')}-{n}"
        n += 1
    return slug


def new_campaign(
    prompt: str,
    accounts: list[AccountConfig],
    url: str | None = None,
    created_by: str | None = None,
    authors: list[str] | None = None,
    campaigns_dir: Path = CAMPAIGNS_DIR,
    sources: list[Extracted] | None = None,
    images: list[tuple[str, bytes]] | None = None,
    busy: str = "Generating drafts…",
    video_url: str | None = None,
    video_title: str = "",
    video_series_url: str = "",
    video_thumbnail: tuple[str, bytes] | None = None,
    video_uploads: list[tuple[str, bytes]] | None = None,
) -> Campaign:
    """Create and save an empty campaign (drafts are filled in later by fill_campaign), with its files: sources and
    (filename, bytes) images, which add_image has to accept. `busy`: the label of the job that fills it."""
    now = dt.datetime.now(dt.timezone.utc)
    campaign = Campaign(
        slug=_unique_slug(prompt, now, campaigns_dir),
        prompt=prompt,
        url=url,
        created_at=now.isoformat(),
        created_by=created_by,
        authors=_clean_authors(authors),
        video_url=(video_url or "").strip() or None,
        video_title=" ".join((video_title or "").split()),
        video_series_url=(video_series_url or "").strip(),
        busy=busy,
        items={
            acc.id: CampaignItem(
                account_id=acc.id,
                account_name=acc.name,
                platform=acc.platform,
                max_length=acc.max_length,
                enabled=acc.enabled,
                content="",
            )
            for acc in accounts
        },
    )
    campaign.log(created_by or "cli", "created", prompt[:200])
    for src in sources or []:
        item = add_source(campaign, src, created_by, campaigns_dir)
        campaign.log(created_by or "cli", "added source", item.label)
    added = [add_image(campaign, filename, data, created_by, campaigns_dir).name for filename, data in images or []]
    if video_thumbnail is not None:
        thumb_media = add_image(campaign, video_thumbnail[0], video_thumbnail[1], created_by, campaigns_dir)
        campaign.video_thumbnail = thumb_media.name
        added.append(thumb_media.name)
        attach_video_thumbnail_to_socials(campaign)
    if added:
        campaign.log(created_by or "cli", "uploaded", ", ".join(added))
    for vname, vdata in video_uploads or []:
        asset = add_video_asset(campaign, vname, vdata, created_by, campaigns_dir)
        campaign.log(created_by or "cli", "added video asset", asset.name)
    campaign.save(campaigns_dir)
    return campaign


def fill_campaign(
    campaign: Campaign, accounts: list[AccountConfig], mock_llm: bool = False, campaigns_dir: Path = CAMPAIGNS_DIR
) -> None:
    vid = video_info(campaign, campaigns_dir)
    extra_kw = {"video": vid} if vid is not None else {}
    generated = generate_posts(
        campaign.prompt,
        accounts,
        url=campaign.url,
        mock_llm=mock_llm,
        authors=campaign.authors or None,
        sources=source_docs(campaign, campaigns_dir),
        images=image_listing(campaign),
        **extra_kw,
    )
    acc_by_id = {a.id: a for a in accounts}
    for g in generated:
        item = campaign.items.get(g.account_id)
        if item is None:
            acc = acc_by_id[g.account_id]
            item = campaign.items[acc.id] = CampaignItem(
                account_id=acc.id,
                account_name=acc.name,
                platform=acc.platform,
                max_length=acc.max_length,
                enabled=acc.enabled,
                content="",
            )
        if not item.published:
            item.content = g.content
            if g.images is not None:
                item.images = g.images
            if campaign.video_thumbnail:
                attach_video_thumbnail_to_socials(campaign)
            sync_hub_images(campaign, item)
            sync_hub_video(campaign, item)


def create_campaign_draft(
    prompt: str,
    accounts: list[AccountConfig],
    url: str | None = None,
    mock_llm: bool = False,
    custom_items: dict[str, str] | None = None,
    created_by: str | None = None,
    authors: list[str] | None = None,
    campaigns_dir: Path = CAMPAIGNS_DIR,
    sources: list[Extracted] | None = None,
    video_url: str | None = None,
    video_title: str = "",
    video_series_url: str = "",
) -> Campaign:
    """Synchronous draft (CLI): create, generate, save (also as current.json)."""
    campaign = new_campaign(
        prompt,
        accounts,
        url=url,
        created_by=created_by,
        authors=authors,
        campaigns_dir=campaigns_dir,
        sources=sources,
        video_url=video_url,
        video_title=video_title,
        video_series_url=video_series_url,
    )
    try:
        if custom_items:
            for acc_id, item in campaign.items.items():
                item.content = custom_items.get(acc_id, "")
                sync_hub_video(campaign, item)
        else:
            fill_campaign(campaign, accounts, mock_llm=mock_llm, campaigns_dir=campaigns_dir)
    except BaseException as exc:  # Ctrl+C too: never leave the campaign marked busy on disk
        campaign.busy = None
        campaign.chat.append(ChatMessage(user="system", role="system", text=f"Error: {str(exc) or type(exc).__name__}"))
        campaign.save(campaigns_dir, current=True)
        raise
    campaign.busy = None
    campaign.save(campaigns_dir, current=True)
    return campaign


def normalize_hub_content(campaign: Campaign, text: str) -> str:
    formatted = parse_or_format_hub_markdown(text, authors=campaign.authors or None)[0].strip()
    if campaign.video_url or any(a.kind == "clip" for a in campaign.video_assets):
        clip = next((a.name for a in campaign.video_assets if a.kind == "clip"), "")
        sub = next((a.name for a in campaign.video_assets if a.kind == "subtitles"), "")
        formatted = apply_hub_video_embed(
            formatted,
            video_url=campaign.video_url,
            title=campaign.video_title,
            thumbnail=campaign.video_thumbnail,
            series_url=campaign.video_series_url,
            clip_name=clip,
            subtitle_name=sub,
        )
    return formatted.strip()


def normalize_notification_content(campaign: Campaign, text: str) -> str:
    fallback = campaign.url or campaign.video_url or "https://galaxyproject.org/agents/"
    return parse_or_format_galaxy_notification(text, default_url=fallback)[0]


# ---------------------------------------------------------------------------
# Images
# ---------------------------------------------------------------------------


def images_dir(slug: str, campaigns_dir: Path = CAMPAIGNS_DIR) -> Path:
    if not SLUG_RE.match(slug):
        raise ValueError(f"Invalid campaign id: {slug!r}")
    return campaigns_dir / slug / "images"


def sources_dir(slug: str, campaigns_dir: Path = CAMPAIGNS_DIR) -> Path:
    if not SLUG_RE.match(slug):
        raise ValueError(f"Invalid campaign id: {slug!r}")
    return campaigns_dir / slug / "sources"


def video_dir(slug: str, campaigns_dir: Path = CAMPAIGNS_DIR) -> Path:
    if not SLUG_RE.match(slug):
        raise ValueError(f"Invalid campaign id: {slug!r}")
    return campaigns_dir / slug / "video"


def sniff_video_clip_type(data: bytes) -> str | None:
    if len(data) >= 12 and data[4:8] == b"ftyp":
        return "video/mp4"
    if data[:4] == b"\x1a\x45\xdf\xa3":
        return "video/webm"
    return None


def parse_subtitle_text(data: bytes) -> str | None:
    """Extract dialogue lines from UTF-8 .srt / .vtt bytes; None if binary/invalid."""
    if not data or b"\x00" in data:
        return None
    try:
        raw = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return None
    lines: list[str] = []
    for line in raw.replace("\r\n", "\n").splitlines():
        s = line.strip()
        if not s or s == "WEBVTT" or s.isdigit() or "-->" in s:
            continue
        lines.append(s)
    return "\n".join(lines)


def video_asset_problem(campaign: Campaign, filename: str, data: bytes) -> str | None:
    label = filename or "upload"
    if not data:
        return f"{label}: file is empty"
    if len(campaign.video_assets) >= MAX_VIDEO_ASSETS:
        return f"{label}: a campaign holds at most {MAX_VIDEO_ASSETS} video/subtitle files"
    lower = label.lower()
    clip_type = sniff_video_clip_type(data)
    if lower.endswith((".srt", ".vtt")) and clip_type is None:
        if len(data) > MAX_SUBTITLE_BYTES:
            return f"{label}: subtitle file is larger than {MAX_SUBTITLE_BYTES // (1024 * 1024)} MB"
        if parse_subtitle_text(data) is None:
            return f"{label}: not a valid UTF-8 .srt or .vtt subtitle file"
    elif clip_type is not None or lower.endswith((".mp4", ".webm")):
        if len(data) > MAX_VIDEO_CLIP_BYTES:
            return f"{label}: video clip is larger than {MAX_VIDEO_CLIP_BYTES // (1024 * 1024)} MB"
        if clip_type is None:
            return f"{label}: not a valid MP4 or WebM video clip"
    else:
        return f"{label}: expected a .srt/.vtt subtitle file or .mp4/.webm video clip"
    sha256 = hashlib.sha256(data).hexdigest()
    same = next((a.name for a in campaign.video_assets if a.sha256 == sha256), None)
    if same:
        return f"{label}: already attached as {same}"
    return None


def add_video_asset(
    campaign: Campaign,
    filename: str,
    data: bytes,
    uploaded_by: str | None,
    campaigns_dir: Path = CAMPAIGNS_DIR,
) -> VideoAsset:
    label = filename or "video"
    problem = video_asset_problem(campaign, label, data)
    if problem:
        raise ValueError(problem)
    lower = label.lower()
    clip_type = sniff_video_clip_type(data)
    if clip_type is not None:
        kind: Literal["subtitles", "clip"] = "clip"
        ext = VIDEO_CLIP_TYPES[clip_type]
        ctype = clip_type
    else:
        kind = "subtitles"
        ext = "vtt" if lower.endswith(".vtt") else "srt"
        ctype = "text/vtt" if ext == "vtt" else "application/x-subrip"
    sha256 = hashlib.sha256(data).hexdigest()
    folder = video_dir(campaign.slug, campaigns_dir)
    stem, taken = _media_stem(label), {a.name for a in campaign.video_assets}
    name, n = f"{stem}.{ext}", 2
    while name in taken or ((folder / name).exists() and _sha256_file(folder / name) != sha256):
        name, n = f"{stem}-{n}.{ext}", n + 1
    folder.mkdir(parents=True, exist_ok=True)
    (folder / name).write_bytes(data)
    asset = VideoAsset(name=name, kind=kind, content_type=ctype, size=len(data), sha256=sha256, uploaded_by=uploaded_by)
    campaign.video_assets.append(asset)
    return asset


def remove_video_asset(campaign: Campaign, name: str, campaigns_dir: Path = CAMPAIGNS_DIR) -> str | None:
    asset = campaign.video_asset(name)
    if asset is None or not MEDIA_NAME_RE.fullmatch(name):
        return "That video asset is gone; reload the page."
    campaign.video_assets = [a for a in campaign.video_assets if a.name != name]
    (video_dir(campaign.slug, campaigns_dir) / name).unlink(missing_ok=True)
    for item in campaign.items.values():
        sync_hub_video(campaign, item)
    return None


def video_info(campaign: Campaign, campaigns_dir: Path = CAMPAIGNS_DIR) -> VideoInfo | None:
    sub_asset = next((a for a in campaign.video_assets if a.kind == "subtitles"), None)
    clip_asset = next((a for a in campaign.video_assets if a.kind == "clip"), None)
    sub_text = ""
    if sub_asset is not None:
        sub_path = video_dir(campaign.slug, campaigns_dir) / sub_asset.name
        if sub_path.is_file():
            sub_text = parse_subtitle_text(sub_path.read_bytes()) or ""
    info = VideoInfo(
        url=campaign.video_url or "",
        title=campaign.video_title or "",
        series_url=campaign.video_series_url or "",
        thumbnail=campaign.video_thumbnail or "",
        subtitles_text=sub_text,
        clip_name=clip_asset.name if clip_asset else "",
        subtitle_name=sub_asset.name if sub_asset else "",
    )
    return info if (info.active() or info.subtitles_text or info.thumbnail) else None


def sync_hub_video(campaign: Campaign, item: CampaignItem) -> None:
    """Keep an unpublished Hub article's embedded video card/iframe synced with campaign video metadata."""
    if item.platform != "galaxy_hub" or item.published or not item.content.strip():
        return
    clip = next((a.name for a in campaign.video_assets if a.kind == "clip"), "")
    sub = next((a.name for a in campaign.video_assets if a.kind == "subtitles"), "")
    item.content = apply_hub_video_embed(
        item.content,
        video_url=campaign.video_url,
        title=campaign.video_title,
        thumbnail=campaign.video_thumbnail,
        series_url=campaign.video_series_url,
        clip_name=clip,
        subtitle_name=sub,
    )


def attach_video_thumbnail_to_socials(campaign: Campaign) -> None:
    """Ensure the campaign's video thumbnail is attached to unpublished LinkedIn & galaxy-social drafts."""
    thumb = campaign.video_thumbnail
    if not thumb or campaign.image(thumb) is None:
        return
    for item in campaign.items.values():
        if not item.enabled or item.published or item.platform not in ("linkedin", "galaxy_social"):
            continue
        limit = MAX_IMAGES.get(item.platform, 20)
        if thumb not in item.images and len(item.images) < limit:
            item.images.append(thumb)


def add_source(campaign: Campaign, src: Extracted, added_by: str | None, campaigns_dir: Path = CAMPAIGNS_DIR) -> SourceItem:
    """Store a read source: the original (when there is one) and the text the AI reads."""
    folder = sources_dir(campaign.slug, campaigns_dir)
    folder.mkdir(parents=True, exist_ok=True)
    if src.kind == "url":
        page = re.sub(r"^https?://(www\.)?", "", src.label).lower()
        stem = re.sub(r"[^a-z0-9]+", "-", page).strip("-")[:60].rstrip("-") or "page"
    else:
        stem = _media_stem(src.label)

    def free(candidate: str) -> str:
        base, dot, ext = candidate.rpartition(".")
        n = 2
        while (folder / candidate).exists():
            candidate, n = f"{base}-{n}{dot}{ext}", n + 1
        return candidate

    item = SourceItem(
        kind=src.kind,
        label=src.label,
        title=src.title,
        content_type=src.content_type,
        size=len(src.data) if src.data is not None else len(src.text.encode()),
        pages=src.pages,
        chars=len(src.text),
        scanned=src.scanned,
        added_by=added_by,
    )
    if src.data is not None:
        item.file = free(f"{stem}.{src.ext}")
        (folder / item.file).write_bytes(src.data)
    if src.text:
        if src.ext in ("txt", "md") and item.file:
            item.text_file = item.file  # the original is the text
        else:
            item.text_file = free(f"{item.file}.txt" if item.file else f"{stem}.txt")
            (folder / item.text_file).write_text(src.text, encoding="utf-8")
    campaign.sources.append(item)
    return item


def source_docs(campaign: Campaign, campaigns_dir: Path = CAMPAIGNS_DIR) -> list[SourceDoc]:
    """The campaign's sources as the AI gets them. A missing file is skipped, not fatal."""
    if not campaign.sources:
        return []
    folder = sources_dir(campaign.slug, campaigns_dir)
    docs = []
    for item in campaign.sources:
        text_path = folder / item.text_file if item.text_file else None
        text = text_path.read_text(encoding="utf-8") if text_path and text_path.is_file() else ""
        pdf = folder / item.file if item.file and item.content_type == "application/pdf" else None
        if pdf is not None and not pdf.is_file():
            pdf = None
        if text or pdf:
            docs.append(SourceDoc(label=item.label, text=text, pdf=pdf, pages=item.pages))
    return docs


def sniff_image_type(data: bytes) -> str | None:
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    return None


def _media_stem(filename: str) -> str:
    base = re.split(r"[\\/]", filename or "")[-1]
    stem = base.rsplit(".", 1)[0] if "." in base else base
    stem = re.sub(r"[^a-z0-9._-]+", "-", stem.lower())
    stem = re.sub(r"[-._]{2,}", "-", stem)
    stem = re.sub(r"^[^a-z0-9]+", "", stem)[:60]
    return stem.rstrip("._-") or "image"


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else ""


def _image_name(campaign: Campaign, filename: str, ext: str, sha256: str, folder: Path) -> str:
    """A name no other image in the campaign has. A file already there with these bytes may be reused (see
    _adopt_channel_media: a campaign moved but not saved yet moves again on the next load)."""
    stem, taken = _media_stem(filename), {m.name for m in campaign.images}
    name, n = f"{stem}.{ext}", 2
    while name in taken or ((folder / name).exists() and _sha256_file(folder / name) != sha256):
        name, n = f"{stem}-{n}.{ext}", n + 1
    return name


def add_image(
    campaign: Campaign,
    filename: str,
    data: bytes,
    uploaded_by: str | None,
    campaigns_dir: Path = CAMPAIGNS_DIR,
) -> MediaItem:
    """Store an uploaded image in the campaign's Files, on no channel yet. Raises ValueError with a user-facing
    message."""
    label = filename or "upload"
    problem = image_problem(campaign, label, data)
    if problem:
        raise ValueError(problem)
    content_type = sniff_image_type(data) or ""
    sha256 = hashlib.sha256(data).hexdigest()
    folder = images_dir(campaign.slug, campaigns_dir)
    name = _image_name(campaign, filename, IMAGE_TYPES[content_type], sha256, folder)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / name).write_bytes(data)
    media = MediaItem(name=name, content_type=content_type, size=len(data), sha256=sha256, uploaded_by=uploaded_by)
    campaign.images.append(media)
    return media


def image_problem(campaign: Campaign, label: str, data: bytes) -> str | None:
    """Why an upload can't join the campaign's images, or None."""
    if len(data) > MAX_IMAGE_BYTES:
        return f"{label}: larger than {MAX_IMAGE_BYTES // (1024 * 1024)} MB"
    if sniff_image_type(data) is None:
        return f"{label}: not a JPEG, PNG or GIF image"
    if len(campaign.images) >= MAX_CAMPAIGN_IMAGES:
        return f"{label}: a campaign holds at most {MAX_CAMPAIGN_IMAGES} images"
    same = next((m.name for m in campaign.images if m.sha256 == hashlib.sha256(data).hexdigest()), None)
    if same:
        return f"{label}: already in Files as {same}"
    return None


def image_upload_problems(uploads: list[tuple[str, bytes]]) -> list[str]:
    """What add_image would refuse among a new campaign's images, checked before anything is stored."""
    probe = Campaign(slug="probe", prompt="", created_at="")
    problems = []
    for filename, data in uploads:
        problem = image_problem(probe, filename or "upload", data)
        if problem:
            problems.append(problem)
        else:
            sha256 = hashlib.sha256(data).hexdigest()
            probe.images.append(MediaItem(name=str(len(probe.images)), content_type="", size=len(data), sha256=sha256))
    return problems


def _x_gif_mix(content_types: list[str]) -> bool:
    """X posts carry up to 4 photos or a single GIF, never both."""
    return len(content_types) > 1 and "image/gif" in content_types


def _hub_image_ref(name: str) -> re.Pattern[str]:
    return re.compile(rf"!\[[^\]]*\]\((\./)?{re.escape(name)}\)")


def _drop_hub_image(content: str, name: str) -> str:
    dropped, n = _hub_image_ref(name).subn("", content)
    return re.sub(r"\n{3,}", "\n\n", dropped).strip() if n else content


def sync_hub_images(campaign: Campaign, item: CampaignItem, place: bool = True) -> None:
    """A Hub article shows its images inline. Images of the campaign that its text references are its images; with
    place=True, its images the text doesn't show yet go at the end, to be moved by hand."""
    if item.platform != "galaxy_hub" or item.published:
        return
    for m in campaign.images:
        if m.name not in item.images and not unplaced_hub_images(item.content, [m.name]):
            item.images.append(m.name)
    if place and item.content.strip():
        for name in unplaced_hub_images(item.content, item.images):
            image = campaign.image(name)
            alt = " ".join(re.sub(r"[\[\]]", " ", image.alt_text if image else "").split())
            item.content = f"{item.content.rstrip()}\n\n![{alt}]({name})"


def set_channel_image(campaign: Campaign, account_id: str, name: str, on: bool) -> str | None:
    """Put an image on a channel or take it off. Returns why not, or None."""
    item, image = campaign.items.get(account_id), campaign.image(name)
    if item is None or not item.enabled or image is None:
        return "That image or channel is gone; reload the page."
    if item.published:
        return f"{item.account_name} is already published."
    if item.platform == "galaxy_notification":
        return "Galaxy broadcast notifications use action_links rather than image attachments."
    if not on:
        if name in item.images:
            item.images.remove(name)
        if item.platform == "galaxy_hub":
            item.content = _drop_hub_image(item.content, name)
        return None
    if name in item.images:
        return None
    limit = MAX_IMAGES.get(item.platform, 20)
    if len(item.images) >= limit:
        return f"{item.account_name} takes at most {limit} images."
    types = [m.content_type for n in item.images if (m := campaign.image(n))]
    if item.platform == "twitter" and _x_gif_mix(types + [image.content_type]):
        return f"X takes one GIF on its own, or up to {limit} JPEG/PNG images."
    item.images.append(name)
    sync_hub_images(campaign, item)
    return None


def remove_image(campaign: Campaign, name: str, campaigns_dir: Path = CAMPAIGNS_DIR) -> str | None:
    """Delete an image from the campaign's Files and every unpublished channel. Returns why not, or None."""
    if campaign.image(name) is None or not MEDIA_NAME_RE.fullmatch(name):
        return "That image is gone; reload the page."
    published = [i.account_name for i in campaign.items.values() if i.published and name in i.images]
    if published:
        return f"{name} is in a published post ({', '.join(published)}), so it stays."
    for item in campaign.items.values():
        if name in item.images:
            item.images.remove(name)
        if item.platform == "galaxy_hub":
            item.content = _drop_hub_image(item.content, name)
    campaign.images = [m for m in campaign.images if m.name != name]
    if campaign.video_thumbnail == name:
        campaign.video_thumbnail = None
        for item in campaign.items.values():
            sync_hub_video(campaign, item)
    (images_dir(campaign.slug, campaigns_dir) / name).unlink(missing_ok=True)
    return None


def remove_source(campaign: Campaign, key: str, campaigns_dir: Path = CAMPAIGNS_DIR) -> SourceItem | None:
    """Delete a source (by source_key) and its files; the AI stops reading it."""
    src = next((s for s in campaign.sources if source_key(s) == key), None)
    if src is None:
        return None
    folder = sources_dir(campaign.slug, campaigns_dir)
    for name in {src.file, src.text_file} - {""}:
        (folder / name).unlink(missing_ok=True)
    campaign.sources.remove(src)
    return src


def source_key(src: SourceItem) -> str:
    """A source's stable ID: its file name, unique in the sources folder."""
    return src.file or src.text_file


def media_files(campaign: Campaign, account_id: str, campaigns_dir: Path = CAMPAIGNS_DIR) -> list[MediaFile]:
    item = campaign.items.get(account_id)
    if item is None or not item.images:
        return []
    folder = images_dir(campaign.slug, campaigns_dir)
    return [
        MediaFile(path=folder / m.name, name=m.name, content_type=m.content_type, alt_text=m.alt_text)
        for name in item.images
        if (m := campaign.image(name))
    ]


def image_listing(campaign: Campaign) -> list[ImageInfo]:
    """The campaign's images as the AI sees them, with the channels (it may edit) each one is on."""
    open_items = [i for i in campaign.items.values() if i.enabled and not i.published]
    return [
        ImageInfo(m.name, m.alt_text, tuple(i.account_id for i in open_items if m.name in i.images))
        for m in campaign.images
    ]


_HUB_REF = re.compile(r"^\d{4}-\d{2}-\d{2}-|(?:^|/)content/news/|galaxyproject\.org/news/", re.IGNORECASE)


def find_campaign_images(
    campaign: Campaign,
    ref: str,
    campaigns_dir: Path = CAMPAIGNS_DIR,
    hub_path: Path | None = None,
    transport: object | None = None,
) -> Origin:
    """What a reference offers the campaign: a merged Galaxy Hub news post, a web page or image address, or a
    document already attached as a source (`source:<key>`). Nothing is stored; raises ImportProblem."""
    ref = (ref or "").strip()
    if not ref:
        raise ImportProblem("Paste a Galaxy Hub news address, a web address, or pick a document.")
    if ref.startswith("source:"):
        key = ref.removeprefix("source:")
        src = next((s for s in campaign.sources if source_key(s) == key), None)
        if src is None or not src.file:
            raise ImportProblem("That document is no longer attached to this campaign.")
        return document_images(sources_dir(campaign.slug, campaigns_dir) / src.file, src.label, ref=f"source:{key}")
    if _HUB_REF.search(ref):
        return hub_post_images(ref, hub_path or _galaxy_hub.DEFAULT_HUB_LOCAL_PATH, transport)  # type: ignore[arg-type]
    if re.match(r"^https?://", ref):
        return web_images(ref, transport)  # type: ignore[arg-type]
    raise ImportProblem(
        f"{ref[:120]}: use a Galaxy Hub news address or post folder (2026-11-10-name), or a web address."
    )


# A Hub news post named in prose: its address, or a bare post folder like 2026-10-14-tabicl
_HUB_NEWS_IN_TEXT = re.compile(
    r"https?://\S*?galaxyproject\.org/news/[^\s)>\"']+|(?<![\w-])\d{4}-\d{2}-\d{2}-[a-z0-9][a-z0-9-]*",
    re.IGNORECASE,
)
MAX_HUB_IMPORT_POSTS = 3


def _hub_ref_key(ref: str) -> str:
    """Normalize a Hub news URL or folder name to its folder slug so duplicates are not imported twice."""
    cleaned = ref.rstrip("/").removesuffix("/index.md").rstrip("/")
    return cleaned.rsplit("/", 1)[-1].lower()


def hub_news_refs(texts: list[str]) -> list[str]:
    """The Galaxy Hub news posts named anywhere in some free text, in the order they appear."""
    found: list[str] = []
    seen: set[str] = set()
    for text in texts:
        for match in _HUB_NEWS_IN_TEXT.findall(text or ""):
            ref = match.rstrip(".,;:!?)")
            key = _hub_ref_key(ref)
            if ref and key not in seen:
                seen.add(key)
                found.append(ref)
    return found[:MAX_HUB_IMPORT_POSTS]


def collect_hub_images_from_text(
    texts: list[str],
    hub_path: Path | None = None,
    transport: object | None = None,
) -> tuple[list[tuple[Origin, list[Found]]], list[str]]:
    """Find and collect every image of the Hub news posts named in `texts`, without touching a campaign (safe to
    run outside a lock even when falling back to galaxyproject.org). Returns ([(origin, found)], problems)."""
    refs = hub_news_refs(texts)
    if not refs:
        return [], ["No Galaxy Hub news post named in the prompt or the link, so no images were imported."]
    batches: list[tuple[Origin, list[Found]]] = []
    problems: list[str] = []
    seen_folders: set[Path] = set()
    for ref in refs:
        try:
            origin = hub_post_images(ref, hub_path or _galaxy_hub.DEFAULT_HUB_LOCAL_PATH, transport)  # type: ignore[arg-type]
        except ImportProblem as exc:
            problems.append(str(exc))
            continue
        if origin.base is not None:
            if origin.base in seen_folders:
                continue
            seen_folders.add(origin.base)
        try:
            found = collect(origin, [c.key for c in origin.candidates], transport)  # type: ignore[arg-type]
        except (ImportProblem, OSError) as exc:
            problems.append(str(exc))
            continue
        batches.append((origin, found))
    return batches, problems


def import_hub_images_from_text(
    campaign: Campaign,
    texts: list[str],
    user: str | None,
    campaigns_dir: Path = CAMPAIGNS_DIR,
    hub_path: Path | None = None,
    transport: object | None = None,
) -> tuple[list[str], list[str]]:
    """Every image of the Hub news posts named in `texts`, into the campaign's Files, on no channel. Only a Hub
    post is ever taken this way: those are the project's own, which is why this needs no republish confirmation.
    Returns (names added, what to tell the team)."""
    batches, problems = collect_hub_images_from_text(texts, hub_path, transport)
    added: list[str] = []
    for origin, found in batches:
        names, refused = store_imported_images(campaign, origin, found, user, campaigns_dir)
        added += names
        problems += refused
    return added, problems


def store_imported_images(
    campaign: Campaign,
    origin: Origin,
    found: list[Found],
    user: str | None,
    campaigns_dir: Path = CAMPAIGNS_DIR,
) -> tuple[list[str], list[str]]:
    """Store already-collected images into the campaign's Files, on no channel yet, keeping any alt text their
    origin wrote. Returns (names added, what was refused)."""
    added: list[str] = []
    problems: list[str] = []
    for item in found:
        try:
            media = add_image(campaign, item.name, item.data, user, campaigns_dir)
        except ValueError as exc:
            problems.append(str(exc))
            continue
        if item.alt:
            media.alt_text = item.alt  # written by a person at the origin, still to be confirmed here
        added.append(media.name)
    if added:
        campaign.log(user, "imported", f"{', '.join(added)} from {origin.label}")
    return added, problems


def import_images(
    campaign: Campaign,
    origin: Origin,
    keys: list[str],
    user: str | None,
    campaigns_dir: Path = CAMPAIGNS_DIR,
    transport: object | None = None,
) -> tuple[list[str], list[str]]:
    """Put the picked images into the campaign's Files, on no channel yet, keeping any alt text their origin
    wrote. Returns (names added, what was refused)."""
    found = collect(origin, keys, transport)  # type: ignore[arg-type]
    return store_imported_images(campaign, origin, found, user, campaigns_dir)


def _adopt_channel_media(campaign: Campaign, campaigns_dir: Path) -> None:
    """Before the Files pane, each channel had its own images (<slug>/media/<channel>/). Move them into the campaign's
    images, one per distinct file, and put each back on its channels. Saving makes it stick."""
    if not SLUG_RE.match(campaign.slug):
        return
    folder = images_dir(campaign.slug, campaigns_dir)
    for acc_id, item in campaign.items.items():
        for old in item.media:
            src = campaigns_dir / campaign.slug / "media" / acc_id / old.name
            sha256 = old.sha256 or _sha256_file(src)
            image = next((m for m in campaign.images if sha256 and m.sha256 == sha256), None)
            if image is None:
                ext = IMAGE_TYPES.get(old.content_type, old.name.rsplit(".", 1)[-1])
                name = _image_name(campaign, old.name, ext, sha256, folder)
                if src.is_file() and not (folder / name).exists():
                    folder.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(src, folder / name)
                image = old.model_copy(update={"name": name, "sha256": sha256})
                campaign.images.append(image)
            elif old.alt_text and not image.alt_text:
                image.alt_text, image.alt_confirmed = old.alt_text, old.alt_confirmed
            if image.name != old.name and not item.published:
                item.content = re.sub(rf"\]\((\./)?{re.escape(old.name)}\)", f"]({image.name})", item.content)
            if image.name not in item.images:
                item.images.append(image.name)
        item.media = []


def draft_alt_texts(
    campaign: Campaign,
    names: list[str],
    campaigns_dir: Path = CAMPAIGNS_DIR,
    mock_llm: bool = False,
) -> list[str]:
    """AI-draft alt text for the named images; humans still have to confirm it. Returns errors."""
    errors: list[str] = []
    for name in names:
        media = campaign.image(name)
        if media is None:
            errors.append(f"{name}: image not found")
            continue
        try:
            data = (images_dir(campaign.slug, campaigns_dir) / name).read_bytes()
            alt = draft_alt_text(data, media.content_type, campaign.prompt, mock_llm=mock_llm)
        except (LLMError, OSError, ValueError) as exc:
            errors.append(f"{name}: {exc}")
            continue
        media.alt_text = alt
        media.alt_confirmed = False
    return errors


# ---------------------------------------------------------------------------
# AI chat
# ---------------------------------------------------------------------------


def run_chat(
    campaign: Campaign,
    cfg: StudioConfig,
    user: str,
    message: str,
    mock_llm: bool = False,
    campaigns_dir: Path = CAMPAIGNS_DIR,
) -> ChatReply:
    """One AI turn over the campaign's shared chat thread. Does not mutate the campaign."""
    accounts = [
        cfg.accounts[acc_id]
        for acc_id, item in campaign.items.items()
        if item.enabled and not item.published and acc_id in cfg.accounts
    ]
    current = {a.id: campaign.items[a.id].content for a in accounts}
    history = list(campaign.chat)
    # The caller usually appends the user's message before the job runs (system notes may follow it,
    # e.g. alt-text errors); don't send it twice
    last = next((n for n in range(len(history) - 1, -1, -1) if history[n].role != "system"), None)
    if last is not None and history[last].role == "user" and history[last].text.strip() == message.strip():
        del history[last]
    transcript = [
        (m.user if m.role == "user" else "assistant", m.text) for m in history if m.role != "system"
    ]
    vid = video_info(campaign, campaigns_dir)
    extra_kw = {"video": vid} if vid is not None else {}
    return chat_turn(
        campaign.prompt,
        campaign.url,
        accounts,
        current,
        transcript,
        message,
        user,
        authors=campaign.authors or None,
        images=image_listing(campaign),
        mock_llm=mock_llm,
        sources=source_docs(campaign, campaigns_dir),
        **extra_kw,
    )


def apply_chat_reply(campaign: Campaign, reply: ChatReply, user: str) -> list[str]:
    changed = []
    for acc_id in dict.fromkeys([*reply.drafts, *reply.images]):
        item = campaign.items.get(acc_id)
        if item is None or item.published:
            continue
        if acc_id in reply.drafts:
            item.content = reply.drafts[acc_id]
        if acc_id in reply.images and item.platform != "galaxy_notification":
            dropped = [n for n in item.images if n not in reply.images[acc_id]]
            item.images = [n for n in reply.images[acc_id] if campaign.image(n)]
            for name in dropped if item.platform == "galaxy_hub" else []:
                item.content = _drop_hub_image(item.content, name)
        sync_hub_images(campaign, item)
        sync_hub_video(campaign, item)
        changed.append(acc_id)
    campaign.chat.append(ChatMessage(user="AI", role="assistant", text=reply.reply, changed=changed))
    campaign.log(user, "revised", ", ".join(changed) or "no changes")
    return changed


# ---------------------------------------------------------------------------
# Approval & publishing
# ---------------------------------------------------------------------------


def item_length(item: CampaignItem) -> int:
    if item.platform == "twitter":
        return x_weighted_length(item.content)
    if item.platform == "galaxy_notification":
        return galaxy_notification_length(item.content)
    return len(item.content)


def hub_authorship(meta: dict | None) -> list[str]:
    """contributions.authorship from a Hub article's frontmatter."""
    contributions = (meta or {}).get("contributions")
    authorship = contributions.get("authorship") if isinstance(contributions, dict) else None
    if not isinstance(authorship, list):
        return []
    return [str(a) for a in authorship if isinstance(a, (str, int)) and str(a).strip()]


def approval_problems(campaign: Campaign, include_broadcast: bool = True) -> list[str]:
    """Human-readable reasons the campaign can't be approved yet (empty list = ready)."""
    problems: list[str] = []
    if campaign.busy:
        problems.append(f"Wait until the current job finishes: {campaign.busy}")
    pending = [
        i
        for i in campaign.items.values()
        if i.enabled and not i.published and (include_broadcast or i.platform != "galaxy_notification")
    ]
    if not pending:
        problems.append("Nothing left to publish")
    if campaign.video_thumbnail and campaign.image(campaign.video_thumbnail) is None:
        problems.append(f"Video thumbnail {campaign.video_thumbnail} is no longer in Files")
    for item in pending:
        label = item.account_name
        if not item.content.strip():
            problems.append(f"{label}: draft is empty")
        elif item.platform == "galaxy_notification":
            for p in galaxy_notification_problems(item.content):
                problems.append(f"{label}: {p}")
        elif item.platform != "galaxy_hub" and item_length(item) > item.max_length:
            problems.append(f"{label}: {item_length(item)} characters, over the {item.max_length} limit")
        limit = MAX_IMAGES.get(item.platform, 20)
        if len(item.images) > limit:
            problems.append(f"{label}: {len(item.images)} images, at most {limit} allowed")
        for name in item.images:
            if campaign.image(name) is None:
                problems.append(f"{label}: image {name} is no longer in Files")
        types = [m.content_type for n in item.images if (m := campaign.image(n))]
        if item.platform == "twitter" and _x_gif_mix(types):
            problems.append(f"{label}: X takes one GIF on its own; remove the GIF or the other images")
        if item.platform == "galaxy_hub" and item.content.strip():
            try:
                meta, _ = split_hub_frontmatter(item.content)
            except ValueError as exc:
                problems.append(f"{label}: {exc}")
            else:
                # The Hub's CI rejects an article whose authors aren't contributor IDs (publishing writes these in)
                for problem in hub_author_problems(campaign.authors or hub_authorship(meta)):
                    problems.append(f"{label}: {problem}")
        if item.platform == "galaxy_hub" and item.images:
            for name in unplaced_hub_images(item.content, item.images):
                problems.append(f"{label}: image {name} is not placed in the article")
    used = {n for item in pending for n in item.images}
    if campaign.video_thumbnail and any(i.platform == "galaxy_hub" for i in pending):
        used.add(campaign.video_thumbnail)
    for m in campaign.images:
        if m.name not in used:
            continue
        if not m.alt_text.strip():
            problems.append(f"Image {m.name} has no alt text")
        elif not m.alt_confirmed:
            problems.append(f"Alt text of {m.name} not checked yet")
    return problems


def _hub_extra_files(campaign: Campaign, content: str, campaigns_dir: Path = CAMPAIGNS_DIR) -> list[tuple[str, Path]]:
    """Any video/subtitle assets referenced as ./<name> inside the Hub article."""
    extra: list[tuple[str, Path]] = []
    if not campaign.video_assets:
        return extra
    vdir = video_dir(campaign.slug, campaigns_dir)
    for asset in campaign.video_assets:
        if asset.name in content and (vdir / asset.name).is_file():
            extra.append((asset.name, vdir / asset.name))
    if campaign.video_thumbnail and f"./{campaign.video_thumbnail}" in content:
        tpath = images_dir(campaign.slug, campaigns_dir) / campaign.video_thumbnail
        if tpath.is_file():
            extra.append((campaign.video_thumbnail, tpath))
    return extra


def _publish_item(
    acc: AccountConfig,
    content: str,
    dry_run: bool = False,
    media: list[MediaFile] | None = None,
    authors: list[str] | None = None,
    extra_files: list[tuple[str, Path]] | None = None,
) -> PublishResult:
    if acc.platform == "twitter":
        return publish_to_twitter(acc, content, dry_run=dry_run, media=media)
    if acc.platform == "linkedin":
        return publish_to_linkedin(acc, content, dry_run=dry_run, media=media)
    if acc.platform == "galaxy_social":
        return publish_to_galaxy_social(acc, content, dry_run=dry_run, media=media)
    if acc.platform == "galaxy_hub":
        if extra_files:
            return publish_to_galaxy_hub(
                acc, content, dry_run=dry_run, media=media, authors=authors, extra_files=extra_files
            )
        return publish_to_galaxy_hub(acc, content, dry_run=dry_run, media=media, authors=authors)
    if acc.platform == "galaxy_notification":
        return publish_to_galaxy_notification(acc, content, dry_run=dry_run)
    return PublishResult(
        account_id=acc.id,
        account_name=acc.name,
        platform=acc.platform,
        success=False,
        error=f"Unsupported platform: {acc.platform}",
        content=content,
    )


Pending = tuple[str, "CampaignItem", AccountConfig]


def _galaxy_social_batches(pending: list[Pending]) -> tuple[list[list[Pending]], list[Pending]]:
    """Split the channels into galaxy-social groups that share one pull request, and the rest.

    Channels group by repo and `auto_merge` (a merging PR and a reviewed one cannot be the same PR).
    `combine_prs: false` in accounts.yaml keeps a channel on its own. A group of one is not a batch:
    it takes the ordinary single-channel path.
    """
    groups: dict[tuple[str, bool], list[Pending]] = {}
    singles: list[Pending] = []
    for entry in pending:
        acc = entry[2]
        if acc.platform == "galaxy_social" and acc.combine_prs:
            groups.setdefault((acc.repo, acc.auto_merge), []).append(entry)
        else:
            singles.append(entry)
    batches = [g for g in groups.values() if len(g) > 1]
    singles.extend(entry for g in groups.values() if len(g) == 1 for entry in g)
    return batches, singles


def publish_campaign(
    campaign: Campaign,
    cfg: StudioConfig,
    dry_run: bool = False,
    approved_by: str | None = None,
    campaigns_dir: Path = CAMPAIGNS_DIR,
    only: list[str] | None = None,
    include_broadcast: bool = False,
) -> list[PublishResult]:
    results: dict[str, PublishResult] = {}
    pending: list[Pending] = []

    def record(item_id: str, item: CampaignItem, res: PublishResult) -> None:
        if res.success and not dry_run:
            item.published = True
            item.publish_url = res.url
            item.publish_error = None
            if res.error:  # went out with a caveat, e.g. galaxy-social PR opened but not merged
                campaign.log(approved_by or "cli", "warning", f"{item_id}: {res.error}"[:300])
        elif not res.success:
            item.publish_error = res.error
        results[item_id] = res

    for item_id, item in campaign.items.items():
        # Never re-post a channel that already went out (retry after a partial failure)
        if not item.enabled or item.published or (only is not None and item_id not in only):
            continue
        # NEVER auto-publish Galaxy broadcast notifications during bulk campaign approve;
        # require explicit card Publish (`only=["galaxy_notification"]`), `include_broadcast=True`, or `dry_run=True`.
        if item.platform == "galaxy_notification" and not dry_run and only is None and not include_broadcast:
            continue
        acc = cfg.accounts.get(item_id)
        if not acc:
            record(item_id, item, PublishResult(
                account_id=item_id,
                account_name=item.account_name,
                platform=item.platform,
                success=False,
                error="Channel is not configured in accounts.yaml",
                content=item.content,
            ))
            continue
        pending.append((item_id, item, acc))

    batches, singles = _galaxy_social_batches(pending)

    for group in batches:
        posts = [
            SocialPost(account=acc, content=item.content, media=media_files(campaign, item_id, campaigns_dir))
            for item_id, item, acc in group
        ]
        try:
            batch_results = publish_galaxy_social_batch(posts, label=campaign.slug, dry_run=dry_run)
        except Exception as exc:  # one broken group must not stop the other channels
            batch_results = [
                PublishResult(
                    account_id=acc.id,
                    account_name=acc.name,
                    platform=acc.platform,
                    success=False,
                    error=f"{type(exc).__name__}: {exc}",
                    content=item.content,
                )
                for _item_id, item, acc in group
            ]
        for (item_id, item, _acc), res in zip(group, batch_results):
            record(item_id, item, res)
        # Once for the whole batch: the PR is open, so if the process dies now a retry must not open a second
        if not dry_run:
            campaign.save(campaigns_dir)

    for item_id, item, acc in singles:
        try:
            extra = (
                _hub_extra_files(campaign, item.content, campaigns_dir)
                if acc.platform == "galaxy_hub"
                else None
            )
            res = _publish_item(
                acc,
                item.content,
                dry_run=dry_run,
                media=media_files(campaign, item_id, campaigns_dir) or None,
                authors=campaign.authors or None,
                extra_files=extra or None,
            )
        except Exception as exc:  # one broken channel must not stop the others
            res = PublishResult(
                account_id=acc.id,
                account_name=acc.name,
                platform=acc.platform,
                success=False,
                error=f"{type(exc).__name__}: {exc}",
                content=item.content,
            )
        record(item_id, item, res)
        if res.success and not dry_run:
            campaign.save(campaigns_dir)  # at once: if the process dies now, a retry must not post this again

    # Back into the campaign's own channel order: the dashboard and the report read one line per channel
    results_list = [results[item_id] for item_id in campaign.items if item_id in results]

    if not dry_run:
        campaign.approved_by = approved_by
        campaign.approved_at = _now_iso()
        summary = ", ".join(f"{r.account_id}={'ok' if r.success else 'failed'}" for r in results_list)
        campaign.log(approved_by or "cli", "retried" if only is not None else "approved", summary)
        if all(i.published for i in campaign.items.values() if i.enabled):
            campaign.status = "published"
    campaign.save(campaigns_dir)
    return results_list


def clear_stale_busy(campaigns_dir: Path = CAMPAIGNS_DIR) -> int:
    """Jobs die with the server: unmark campaigns left busy by a previous run."""
    count = 0
    for campaign in list_campaigns(campaigns_dir, include_archived=True):
        if not campaign.busy:
            continue
        campaign.busy = None
        campaign.chat.append(
            ChatMessage(user="system", role="system", text="Interrupted by a server restart; please retry.")
        )
        campaign.save(campaigns_dir)
        count += 1
    return count


# ---------------------------------------------------------------------------
# Markdown reports
# ---------------------------------------------------------------------------


def render_campaign_markdown(campaign: Campaign) -> str:
    status_badge = "🟢 **PUBLISHED**" if campaign.status == "published" else "🟡 **DRAFT — AWAITING APPROVAL**"
    lines = [
        "# Outreach Studio — News & Social Dashboard",
        "",
        f"- **Campaign Slug:** `{campaign.slug}`",
        f"- **Status:** {status_badge}",
        f"- **Subject / Prompt:** {campaign.prompt}",
    ]
    if campaign.url:
        lines.append(f"- **Target Link:** {campaign.url}")
    if campaign.video_url:
        lines.append(f"- **Video URL:** {campaign.video_url}")
    if campaign.authors:
        lines.append(f"- **Hub Authors:** {', '.join(campaign.authors)}")

    lines.extend(
        [
            "",
            "## Channel Summary",
            "",
            "| Channel ID | Destination | Platform | Length | Status |",
            "| :--- | :--- | :--- | :--- | :--- |",
        ]
    )
    for item in campaign.items.values():
        if not item.enabled:
            continue
        st = (
            f"[Published]({item.publish_url})"
            if item.published and item.publish_url
            else ("Published" if item.published else "Ready to Publish")
        )
        if item.publish_error:
            st = f"❌ Error: {item.publish_error}"
        lines.append(
            f"| `{item.account_id}` | {item.account_name} | `{item.platform}` | `{item_length(item)} / {item.max_length}` chars | {st} |"
        )

    lines.append("\n---\n")
    for item in campaign.items.values():
        if not item.enabled:
            continue
        lines.append(f"## `{item.account_id}` — {item.account_name}")
        lines.append(f"**Platform:** `{item.platform}` | **Characters:** `{item_length(item)} / {item.max_length}`")
        if item.publish_url:
            lines.append(f"**Live URL:** {item.publish_url}")
        if item.publish_error:
            lines.append(f"**Error:** `{item.publish_error}`")
        for name in item.images:
            image = campaign.image(name)
            lines.append(f"- Image `{name}`: {(image.alt_text if image else '') or '(no alt text)'}")
        lang = "markdown" if item.platform == "galaxy_hub" else "text"
        lines.append(f"\n```{lang}\n{item.content}\n```\n")
    return "\n".join(lines)


def format_markdown_report(results: list[PublishResult]) -> str:
    lines = ["## Outreach Studio — Publication Report\n"]
    for res in results:
        status = (
            "🧪 **DRY RUN (Preview Only)**"
            if res.dry_run
            else ("✅ **PUBLISHED**" if res.success else "❌ **FAILED**")
        )
        lines.append(f"### `{res.account_id}` — {res.account_name} ({res.platform}) — {status}")
        if res.url:
            lines.append(f"- **Link:** {res.url}")
        if res.error:
            lines.append(f"- **Error:** `{res.error}`")
        lines.append(f"- **Characters:** {len(res.content)}")
        lines.append("\n```text")
        lines.append(res.content)
        lines.append("```\n")
    return "\n".join(lines)
