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
    chat_turn,
    draft_alt_text,
    generate_posts,
)
from outreach_studio.publishers import MediaFile, PublishResult
from outreach_studio.publishers.galaxy_hub import (
    hub_author_problems,
    parse_or_format_hub_markdown,
    publish_to_galaxy_hub,
    split_hub_frontmatter,
    unplaced_hub_images,
)
from outreach_studio.publishers.galaxy_social import publish_to_galaxy_social
from outreach_studio.publishers.linkedin import publish_to_linkedin
from outreach_studio.publishers.twitter import publish_to_twitter, x_weighted_length
from outreach_studio.sources import Extracted

CAMPAIGNS_DIR = Path(__file__).resolve().parents[2] / "campaigns"
SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")
ACCOUNT_ID_RE = re.compile(r"^[A-Za-z0-9_-]+$")
MEDIA_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]*$")
MAX_IMAGE_BYTES = 5 * 1024 * 1024
IMAGE_TYPES = {"image/jpeg": "jpg", "image/png": "png", "image/gif": "gif"}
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
    if added:
        campaign.log(created_by or "cli", "uploaded", ", ".join(added))
    campaign.save(campaigns_dir)
    return campaign


def fill_campaign(
    campaign: Campaign, accounts: list[AccountConfig], mock_llm: bool = False, campaigns_dir: Path = CAMPAIGNS_DIR
) -> None:
    generated = generate_posts(
        campaign.prompt,
        accounts,
        url=campaign.url,
        mock_llm=mock_llm,
        authors=campaign.authors or None,
        sources=source_docs(campaign, campaigns_dir),
        images=image_listing(campaign),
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
            sync_hub_images(campaign, item)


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
) -> Campaign:
    """Synchronous draft (CLI): create, generate, save (also as current.json)."""
    campaign = new_campaign(
        prompt, accounts, url=url, created_by=created_by, authors=authors, campaigns_dir=campaigns_dir, sources=sources
    )
    try:
        if custom_items:
            for acc_id, item in campaign.items.items():
                item.content = custom_items.get(acc_id, "")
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
    return parse_or_format_hub_markdown(text, authors=campaign.authors or None)[0].strip()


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
    )


def apply_chat_reply(campaign: Campaign, reply: ChatReply, user: str) -> list[str]:
    changed = []
    for acc_id in dict.fromkeys([*reply.drafts, *reply.images]):
        item = campaign.items.get(acc_id)
        if item is None or item.published:
            continue
        if acc_id in reply.drafts:
            item.content = reply.drafts[acc_id]
        if acc_id in reply.images:
            dropped = [n for n in item.images if n not in reply.images[acc_id]]
            item.images = [n for n in reply.images[acc_id] if campaign.image(n)]
            for name in dropped if item.platform == "galaxy_hub" else []:
                item.content = _drop_hub_image(item.content, name)
        sync_hub_images(campaign, item)
        changed.append(acc_id)
    campaign.chat.append(ChatMessage(user="AI", role="assistant", text=reply.reply, changed=changed))
    campaign.log(user, "revised", ", ".join(changed) or "no changes")
    return changed


# ---------------------------------------------------------------------------
# Approval & publishing
# ---------------------------------------------------------------------------


def item_length(item: CampaignItem) -> int:
    return x_weighted_length(item.content) if item.platform == "twitter" else len(item.content)


def hub_authorship(meta: dict | None) -> list[str]:
    """contributions.authorship from a Hub article's frontmatter."""
    contributions = (meta or {}).get("contributions")
    authorship = contributions.get("authorship") if isinstance(contributions, dict) else None
    if not isinstance(authorship, list):
        return []
    return [str(a) for a in authorship if isinstance(a, (str, int)) and str(a).strip()]


def approval_problems(campaign: Campaign) -> list[str]:
    """Human-readable reasons the campaign can't be approved yet (empty list = ready)."""
    problems: list[str] = []
    if campaign.busy:
        problems.append(f"Wait until the current job finishes: {campaign.busy}")
    pending = [i for i in campaign.items.values() if i.enabled and not i.published]
    if not pending:
        problems.append("Nothing left to publish")
    for item in pending:
        label = item.account_name
        if not item.content.strip():
            problems.append(f"{label}: draft is empty")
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
    for m in campaign.images:
        if m.name not in used:
            continue
        if not m.alt_text.strip():
            problems.append(f"Image {m.name} has no alt text")
        elif not m.alt_confirmed:
            problems.append(f"Alt text of {m.name} not checked yet")
    return problems


def _publish_item(
    acc: AccountConfig,
    content: str,
    dry_run: bool = False,
    media: list[MediaFile] | None = None,
    authors: list[str] | None = None,
) -> PublishResult:
    if acc.platform == "twitter":
        return publish_to_twitter(acc, content, dry_run=dry_run, media=media)
    if acc.platform == "linkedin":
        return publish_to_linkedin(acc, content, dry_run=dry_run, media=media)
    if acc.platform == "galaxy_social":
        return publish_to_galaxy_social(acc, content, dry_run=dry_run, media=media)
    if acc.platform == "galaxy_hub":
        return publish_to_galaxy_hub(acc, content, dry_run=dry_run, media=media, authors=authors)
    return PublishResult(
        account_id=acc.id,
        account_name=acc.name,
        platform=acc.platform,
        success=False,
        error=f"Unsupported platform: {acc.platform}",
        content=content,
    )


def publish_campaign(
    campaign: Campaign,
    cfg: StudioConfig,
    dry_run: bool = False,
    approved_by: str | None = None,
    campaigns_dir: Path = CAMPAIGNS_DIR,
    only: list[str] | None = None,
) -> list[PublishResult]:
    results: list[PublishResult] = []
    for item_id, item in campaign.items.items():
        # Never re-post a channel that already went out (retry after a partial failure)
        if not item.enabled or item.published or (only is not None and item_id not in only):
            continue
        acc = cfg.accounts.get(item_id)
        if not acc:
            res = PublishResult(
                account_id=item_id,
                account_name=item.account_name,
                platform=item.platform,
                success=False,
                error="Channel is not configured in accounts.yaml",
                content=item.content,
            )
        else:
            try:
                res = _publish_item(
                    acc,
                    item.content,
                    dry_run=dry_run,
                    media=media_files(campaign, item_id, campaigns_dir) or None,
                    authors=campaign.authors or None,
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
        if res.success and not dry_run:
            item.published = True
            item.publish_url = res.url
            item.publish_error = None
            if res.error:  # went out with a caveat, e.g. galaxy-social PR opened but not merged
                campaign.log(approved_by or "cli", "warning", f"{item_id}: {res.error}"[:300])
            campaign.save(campaigns_dir)  # at once: if the process dies now, a retry must not post this again
        elif not res.success:
            item.publish_error = res.error
        results.append(res)

    if not dry_run:
        campaign.approved_by = approved_by
        campaign.approved_at = _now_iso()
        summary = ", ".join(f"{r.account_id}={'ok' if r.success else 'failed'}" for r in results)
        campaign.log(approved_by or "cli", "retried" if only is not None else "approved", summary)
        if all(i.published for i in campaign.items.values() if i.enabled):
            campaign.status = "published"
    campaign.save(campaigns_dir)
    return results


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
