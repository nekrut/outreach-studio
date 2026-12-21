from __future__ import annotations

import datetime as dt
import email.parser
import email.policy
import hashlib
import hmac
import html
import http.cookies
import json
import re
import threading
import time
import urllib.parse
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable

from markdown_it import MarkdownIt
from rich.console import Console
from rich.markup import escape

from outreach_studio import auth, notify, style
from outreach_studio.auth import SESSION_TTL_SECONDS, Session, SessionStore
from outreach_studio.campaign import (
    CAMPAIGNS_DIR,
    IMAGE_TYPES,
    MAX_CAMPAIGN_IMAGES,
    MAX_IMAGE_BYTES,
    MAX_SUBTITLE_BYTES,
    MAX_VIDEO_CLIP_BYTES,
    MEDIA_NAME_RE,
    SLUG_RE,
    Campaign,
    CampaignItem,
    ChatMessage,
    MediaItem,
    add_image,
    add_source,
    add_video_asset,
    apply_chat_reply,
    approval_problems,
    attach_video_thumbnail_to_socials,
    clear_stale_busy,
    collect_hub_images_from_text,
    draft_alt_texts,
    fill_campaign,
    find_campaign_images,
    hub_authorship,
    image_upload_problems,
    images_dir,
    item_length,
    list_campaigns,
    new_campaign,
    normalize_hub_content,
    publish_campaign,
    remove_image,
    remove_source,
    remove_video_asset,
    run_chat,
    set_channel_image,
    sniff_image_type,
    sniff_video_clip_type,
    source_key,
    sources_dir,
    store_imported_images,
    sync_hub_images,
    sync_hub_video,
    video_asset_problem,
    video_dir,
)
from outreach_studio.config import AccountConfig, StudioConfig
from outreach_studio.generator import alt_text_uses_claude_fallback, progress_to, reads_scanned_pdfs, text_model_label
from outreach_studio.image_import import Found, ImportProblem, Origin, collect
from outreach_studio.publishers import PublishResult
from outreach_studio.publishers import linkedin as linkedin_pub
from outreach_studio.publishers.galaxy_hub import (
    hub_author_problems,
    hub_authors,
    split_hub_frontmatter,
    youtube_nocookie_embed_url,
    youtube_video_id,
)
from outreach_studio.publishers.galaxy_notification import (
    DEFAULT_EXPIRATION_HOURS,
    DEFAULT_VARIANT,
    MESSAGE_MAX_LENGTH,
    SUBJECT_MAX_LENGTH,
    VARIANTS,
    export_broadcast_curl,
    export_broadcast_json,
    galaxy_admin_settings,
    has_galaxy_admin_credentials,
    parse_or_format_galaxy_notification,
)
from outreach_studio.publishers.twitter import X_URL_RE
from outreach_studio.sources import (
    DOCX_TYPE,
    MAX_SOURCE_BYTES,
    MAX_SOURCE_CHARS,
    MAX_SOURCE_FILES,
    MAX_SOURCE_LINKS,
    Extracted,
    SourceError,
    read_sources,
)

COOKIE_NAME = "outreach_session"
STATE_COOKIE = "outreach_oauth_state"
# Forms carry uploads: every source file, image, and optional short video clip/subtitle a campaign may hold
MAX_BODY_BYTES = (
    MAX_SOURCE_FILES * MAX_SOURCE_BYTES
    + MAX_CAMPAIGN_IMAGES * MAX_IMAGE_BYTES
    + MAX_VIDEO_CLIP_BYTES
    + MAX_SUBTITLE_BYTES
    + 1024 * 1024
)
SOURCE_PREVIEW_CHARS = 20_000
REFRESH_SECONDS = 4
TOKEN_CHECK_INTERVAL = 6 * 3600
TOKEN_WARN_DAYS = 7
SLACK_REMINDER_INTERVAL = 24 * 3600
MAX_ACTIVE_JOBS_PER_USER = 3  # campaigns one user may have busy at once (each job runs LLM calls)
ENV_FILE = Path(__file__).resolve().parents[2] / ".env"

# fn(campaign) runs in a job thread and mutates the campaign; it may return a Slack message
JobFn = Callable[[Campaign], "str | None"]

_md = MarkdownIt("commonmark", {"html": False}).enable("table")
_URL_RE = re.compile(r"https?://[^\s<>\"']+[^\s<>\"'.,;:!?)]")
_CAMPAIGN_PATH_RE = re.compile(r"/c/([a-z0-9][a-z0-9-]*)")
_STATUS_PATH_RE = re.compile(r"/c/([a-z0-9][a-z0-9-]*)/status")
_SOURCE_PATH_RE = re.compile(r"/c/([a-z0-9][a-z0-9-]*)/source/([a-z0-9][a-z0-9._-]*)")
_VIDEO_PATH_RE = re.compile(r"/c/([a-z0-9][a-z0-9-]*)/video/([a-z0-9][a-z0-9._-]*)")
STATIC_DIR = Path(__file__).parent / "static"
_STATIC_FILES = {
    "galaxy-mark.svg": "image/svg+xml",
    "atkinson-hyperlegible-latin-400-normal.woff2": "font/woff2",
    "atkinson-hyperlegible-latin-700-normal.woff2": "font/woff2",
}
_IMAGE_PATH_RE = re.compile(r"/c/([a-z0-9][a-z0-9-]*)/image/([a-z0-9][a-z0-9._-]*)")
# Uploads with these endings are images even when they are not valid ones (the error then says so)
_IMAGE_SUFFIXES = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".heic", ".bmp", ".tif", ".tiff")
_VIDEO_SUFFIXES = (".srt", ".vtt", ".mp4", ".webm")
VIDEO_FILE_ACCEPT = ".srt,.vtt,.mp4,.webm,video/mp4,video/webm,text/vtt"
FILE_ACCEPT = (
    f".pdf,.docx,.txt,.md,.markdown,application/pdf,{DOCX_TYPE},text/plain,text/markdown,"
    f"{','.join(IMAGE_TYPES)},{VIDEO_FILE_ACCEPT}"
)
_VIDEO_LINK_RE = re.compile(r"^(?:https?://\S+|/\S*)$")
_GH_HANDLE_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9]|-(?=[A-Za-z0-9])){0,38}$")
_LOOPBACK = ("127.0.0.1", "localhost", "::1")

console = Console()


@dataclass
class Viewer:
    session: Session
    role: str

    @property
    def user(self) -> str:
        return self.session.user

    @property
    def csrf(self) -> str:
        return self.session.csrf

    @property
    def can_publish(self) -> bool:
        return self.role == "approver"


@dataclass
class Upload:
    filename: str
    data: bytes


@dataclass
class FormData:
    fields: dict[str, list[str]] = field(default_factory=dict)
    files: dict[str, list[Upload]] = field(default_factory=dict)

    def get(self, key: str, default: str = "") -> str:
        values = self.fields.get(key)
        return values[0] if values else default

    def getlist(self, key: str) -> list[str]:
        return self.fields.get(key, [])

    def __contains__(self, key: str) -> bool:
        return key in self.fields


class DashboardApp:
    def __init__(
        self,
        cfg: StudioConfig,
        campaigns_dir: Path = CAMPAIGNS_DIR,
        mock_llm: bool = False,
        public_url: str | None = None,
    ) -> None:
        self.cfg = cfg
        self.campaigns_dir = campaigns_dir
        self.mock_llm = mock_llm
        self.public_url = (public_url or notify.public_url()).rstrip("/")
        self.secure_cookies = self.public_url.startswith("https")
        self.sessions = SessionStore()
        # Serializes load-modify-save of campaign files and job starts (reentrant: handlers start jobs while holding it)
        self.lock = threading.RLock()
        self.token_warnings: dict[str, str] = {}
        self._token_slack_at: dict[str, float] = {}
        self._flashes: dict[str, list[tuple[str, str]]] = {}
        self._stop = threading.Event()
        self.job_started: dict[str, float] = {}  # slug -> when its running job started (elapsed timer)

    def job_elapsed(self, campaign: Campaign) -> float | None:
        """Seconds the running job has taken so far; None if idle or started elsewhere (CLI)."""
        started = self.job_started.get(campaign.slug)
        return time.time() - started if campaign.busy and started else None

    def campaign_url(self, slug: str) -> str:
        return f"{self.public_url}/c/{slug}"

    def save(self, campaign: Campaign) -> None:
        with self.lock:
            campaign.save(self.campaigns_dir)

    def set_busy(self, campaign: Campaign, label: str) -> None:
        """Change the running job's label (multi-step jobs)."""
        with self.lock:
            campaign.busy = label
            campaign.save(self.campaigns_dir)

    # -- flash messages (shown after a redirect, per session and page) ----------

    def flash(self, token: str, page: str, messages: list[tuple[str, str]]) -> None:
        if messages:
            with self.lock:
                self._flashes.setdefault(f"{token} {page}", []).extend(messages)

    def pop_flash(self, token: str, page: str, keep: bool = False) -> list[tuple[str, str]]:
        """Messages for this page; keep=True leaves them for the next render (auto-refreshing busy pages)."""
        with self.lock:
            key = f"{token} {page}"
            return list(self._flashes.get(key, [])) if keep else self._flashes.pop(key, [])

    def drop_flashes(self, token: str) -> None:
        with self.lock:
            for key in [k for k in self._flashes if k.startswith(f"{token} ")]:
                del self._flashes[key]

    # -- background jobs -------------------------------------------------------

    def start_job(self, slug: str, label: str, fn: JobFn) -> bool:
        """Mark the campaign busy with `label` and run fn(campaign) in a daemon thread.

        Returns False if a different job is already running. When fn returns, the campaign is saved with busy
        cleared and fn's return value (if any) goes to Slack; on an exception an "Error: ..." chat message is
        added and Slack is alerted.
        """
        with self.lock:
            campaign = Campaign.load_slug(slug, self.campaigns_dir)
            if campaign.busy and campaign.busy != label:
                return False
            if not campaign.busy:
                self.job_started[slug] = time.time()
            campaign.busy = label
            campaign.save(self.campaigns_dir)
        thread = threading.Thread(target=self._run_job, args=(campaign, label, fn), daemon=True, name=f"job:{slug}")
        thread.start()
        return True

    def _run_job(self, campaign: Campaign, label: str, fn: JobFn) -> None:
        error: Exception | None = None
        message: str | None = None
        warnings: list[str] = []
        try:
            # e.g. which Gemini agent is working; warnings say a result is incomplete (Gemini stopped early)
            with progress_to(lambda stage: self.set_busy(campaign, stage), warn=warnings.append):
                message = fn(campaign)
        except Exception as exc:
            error = exc
            label = campaign.busy or label  # multi-step jobs: the step that failed
            console.print(f"[red]{escape(label)} failed for {campaign.slug}:[/red] {escape(str(exc))}")
        try:
            with self.lock:
                campaign.busy = None
                self.job_started.pop(campaign.slug, None)
                for text in warnings:
                    campaign.chat.append(ChatMessage(user="system", role="system", text=text))
                    campaign.log("system", "warning", text[:300])
                if error is not None:
                    text = f"Error: {str(error) or type(error).__name__}"
                    campaign.chat.append(ChatMessage(user="system", role="system", text=text))
                    campaign.log("system", "failed", f"{label} {text}"[:300])
                campaign.save(self.campaigns_dir)
        except Exception:
            console.print_exception()
        if error is not None:
            link = notify.slack_link(self.campaign_url(campaign.slug), _title(campaign))
            what = label.rstrip("…. ")
            notify.slack_notify(
                f":x: {notify.slack_escape(what)} failed for {link}: "
                f"{notify.slack_escape((str(error) or type(error).__name__)[:500])}"
            )
        elif message:
            notify.slack_notify("\n".join([message, *(f":warning: {w}" for w in warnings)]))

    # -- LinkedIn token expiry ---------------------------------------------------

    def check_linkedin_tokens(self, now: float | None = None) -> None:
        now = time.time() if now is None else now
        for acc in self.cfg.accounts.values():
            if not acc.enabled or acc.platform != "linkedin":
                continue
            info = linkedin_pub.linkedin_token_expiry(acc)
            if info is None:
                continue  # not checkable right now: keep whatever we knew
            warning = None
            renew = f"Renew it: uv run outreach linkedin-oauth --env-prefix {acc.env_prefix}"
            if not info.get("active"):
                warning = f"LinkedIn token for {acc.name} is no longer valid ({info.get('status')}). {renew}"
            elif info.get("expires_at"):
                days = (int(info["expires_at"]) - now) / 86400
                if days <= TOKEN_WARN_DAYS:
                    date = dt.datetime.fromtimestamp(int(info["expires_at"]), dt.timezone.utc).strftime("%Y-%m-%d")
                    warning = (
                        f"LinkedIn token for {acc.name} expires on {date} (in {max(0, int(days))} days). {renew}"
                    )
            if warning is None:
                self.token_warnings.pop(acc.id, None)
                continue
            self.token_warnings[acc.id] = warning
            if now - self._token_slack_at.get(acc.id, 0) >= SLACK_REMINDER_INTERVAL:
                self._token_slack_at[acc.id] = now
                notify.slack_notify(f":warning: {notify.slack_escape(warning)}")

    def start_token_checker(self, interval: float = TOKEN_CHECK_INTERVAL) -> threading.Thread:
        def loop() -> None:
            while True:
                try:
                    self.check_linkedin_tokens()
                except Exception:
                    console.print_exception()
                if self._stop.wait(interval):
                    return

        thread = threading.Thread(target=loop, daemon=True, name="linkedin-token-check")
        thread.start()
        return thread

    def stop(self) -> None:
        self._stop.set()


class DashboardServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address: tuple[str, int], app: DashboardApp) -> None:
        super().__init__(address, DashboardHandler)
        self.app = app


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _content_hash(text: str) -> str:
    return hashlib.sha256(text.replace("\r\n", "\n").strip().encode("utf-8")).hexdigest()[:16]


def campaign_version(campaign: Campaign) -> str:
    """Hash of everything an approver signs off on; approving from a stale page is refused."""
    snapshot = {
        "authors": campaign.authors,
        "video": [
            campaign.video_url or "",
            campaign.video_title,
            campaign.video_series_url,
            campaign.video_thumbnail or "",
            [[a.name, a.sha256, a.size] for a in campaign.video_assets],
        ],
        "images": [[m.name, m.sha256, m.size, m.alt_text, m.alt_confirmed] for m in campaign.images],
        "items": {k: [i.enabled, i.published, i.content.strip(), i.images] for k, i in campaign.items.items()},
    }
    return hashlib.sha256(json.dumps(snapshot, sort_keys=True).encode("utf-8")).hexdigest()[:16]


def campaign_state(campaign: Campaign) -> str:
    if campaign.busy:
        return "working"
    enabled = [i for i in campaign.items.values() if i.enabled]
    if campaign.status == "published" or (enabled and all(i.published for i in enabled)):
        return "published"  # also when the channels left after removing a failed one are all out
    if any(i.enabled and not i.published and i.publish_error for i in campaign.items.values()):
        return "failed"
    if any(i.published for i in campaign.items.values()):
        return "partial"
    return "draft"


def _pending(campaign: Campaign, include_broadcast: bool = True) -> list[CampaignItem]:
    return [
        i
        for i in campaign.items.values()
        if i.enabled and not i.published and (include_broadcast or i.platform != "galaxy_notification")
    ]


def _hub_authorship(campaign: Campaign) -> list[str]:
    """contributions.authorship from the Hub article's frontmatter."""
    for item in campaign.items.values():
        if item.enabled and item.platform == "galaxy_hub":
            if authors := hub_authorship(_split_frontmatter(item.content)[0]):
                return authors
    return []


def _ai_note() -> str:
    """Which AI writes the text and from which writing rules, shown on the dashboard."""
    if (style.style_repo() / "SKILL.md").is_file():
        commit = style.repo_commit()
        skills = f" using Anton's writing skills (<code>git/writing</code>{' @ ' + html.escape(commit) if commit else ''})"
    else:
        skills = " (writing skills repo not found: set OUTREACH_STYLE_PATH)"
    pipeline = ""
    if skills.startswith(" using") and "via agy" in text_model_label():
        pipeline = (
            ". Gemini runs four agents: a writer drafts, a critic reviews, the writer rewrites, "
            "and a style editor applies the writing skills and runs Anton's linter"
        )
    if alt_text_uses_claude_fallback():
        return (
            f"Text is written by <b>{html.escape(text_model_label())}</b>{skills}{pipeline}. "
            "Image alt text is drafted by Claude."
        )
    return f"Text and image alt text are written by <b>{html.escape(text_model_label())}</b>{skills}{pipeline}."


def _heading(campaign: Campaign) -> str:
    """Page heading: the Hub article's title when there is one, else the prompt."""
    for item in campaign.items.values():
        if item.enabled and item.platform == "galaxy_hub":
            title = _split_frontmatter(item.content)[0].get("title")
            if isinstance(title, str) and title.strip():
                return title.strip()
    return _title(campaign)


def _title(campaign: Campaign) -> str:
    text = " ".join(campaign.prompt.split())
    return text if len(text) <= 80 else text[:79].rstrip() + "…"


def parse_authors(raw: str) -> tuple[list[str], list[str]]:
    """Comma/space separated GitHub handles or Hub contributor IDs -> (valid ones in order, invalid entries)."""
    authors: list[str] = []
    bad: list[str] = []
    seen: set[str] = set()
    for part in re.split(r"[,\s]+", raw or ""):
        handle = part.strip().lstrip("@")
        if not handle:
            continue
        # a few Hub IDs are not GitHub handles (Oliver_Rupp)
        if not _GH_HANDLE_RE.match(handle) and handle not in {a[0] for a in hub_authors()}:
            bad.append(part.strip())
        elif handle.lower() not in seen:
            seen.add(handle.lower())
            authors.append(handle)
    return authors, bad


def _normalize_hub(campaign: Campaign, text: str) -> tuple[str, str | None]:
    """(normalized article, None), or (text unchanged, why) when its frontmatter is broken."""
    try:
        return normalize_hub_content(campaign, text), None
    except ValueError as exc:
        return text, str(exc)
    except Exception:
        return text, None


def _notification_dict(content: str) -> dict[str, Any]:
    try:
        _, data = parse_or_format_galaxy_notification(content)
        return data
    except ValueError:
        return {
            "source": "galaxy_outreach",
            "variant": DEFAULT_VARIANT,
            "expiration_hours": DEFAULT_EXPIRATION_HOURS,
            "subject": "",
            "message": content.strip(),
            "action_links": [],
        }


def _notification_from_form(form: FormData, acc_id: str, saved_content: str) -> str | None:
    """Build canonical notification JSON when structured fields or raw content were submitted."""
    if f"content:{acc_id}" in form:
        return form.get(f"content:{acc_id}")
    if f"notif_subject:{acc_id}" not in form and f"notif_message:{acc_id}" not in form:
        return None
    saved = _notification_dict(saved_content)
    subj = form.get(f"notif_subject:{acc_id}", saved["subject"])
    msg = form.get(f"notif_message:{acc_id}", saved["message"])
    variant = form.get(f"notif_variant:{acc_id}", saved["variant"]).strip().lower() or saved["variant"]
    exp_raw = form.get(f"notif_exp:{acc_id}", str(saved["expiration_hours"])).strip()
    try:
        exp_hours = int(exp_raw) if exp_raw else int(saved["expiration_hours"])
    except ValueError:
        exp_hours = -1
    links: list[dict[str, str]] = []
    for idx in (1, 2):
        lk_key, url_key = f"notif_label{idx}:{acc_id}", f"notif_url{idx}:{acc_id}"
        default_link = saved["action_links"][idx - 1] if len(saved["action_links"]) >= idx else {"action_name": "", "link": ""}
        lbl = form.get(lk_key, default_link["action_name"]).strip() if lk_key in form else default_link["action_name"]
        lnk = form.get(url_key, default_link["link"]).strip() if url_key in form else default_link["link"]
        if lbl or lnk:
            links.append({"action_name": lbl, "link": lnk})
    obj = {
        "source": saved.get("source") or "galaxy_outreach",
        "variant": variant,
        "expiration_hours": exp_hours,
        "subject": " ".join(subj.split()),
        "message": msg.replace("\r\n", "\n").strip(),
        "action_links": links,
    }
    return json.dumps(obj, ensure_ascii=False, indent=2)


def unsaved_edits(form: FormData, campaign: Campaign | None = None) -> dict[str, str]:
    """What the user typed on their page: changed fields (name -> submitted text), plus an unsent chat message."""
    edits: dict[str, str] = {}
    if "authors" in form and _content_hash(form.get("authors")) != form.get("authors_orig"):
        edits["authors"] = form.get("authors")
    for vfield in ("video_url", "video_title", "video_series_url", "video_thumbnail"):
        if vfield in form and _content_hash(form.get(vfield)) != form.get(f"{vfield}_orig"):
            edits[vfield] = form.get(vfield)
    seen_notif: set[str] = set()
    for key in form.fields:
        if key.startswith("content:"):
            orig = form.get(f"orig:{key[len('content:'):]}")
            if _content_hash(form.get(key)) != orig:
                edits[key] = form.get(key)
        elif key.startswith("notif_subject:"):
            acc_id = key[len("notif_subject:") :]
            if acc_id in seen_notif:
                continue
            seen_notif.add(acc_id)
            saved_item = campaign.items.get(acc_id) if campaign else None
            built = _notification_from_form(form, acc_id, saved_item.content if saved_item else "")
            if built is not None and _content_hash(built) != form.get(f"orig:{acc_id}"):
                edits[f"content:{acc_id}"] = built
        elif key.startswith("alt:"):
            orig = form.get(f"altorig:{key[len('alt:'):]}")
            if _content_hash(form.get(key)) != orig:
                edits[key] = form.get(key)
    for key in ("chat_message", "source_urls"):
        if form.get(key).strip():
            edits[key] = form.get(key)
    return edits


def edit_conflicts(campaign: Campaign, form: FormData, edits: dict[str, str]) -> list[str]:
    """Edited fields whose saved value also changed after the page was rendered (someone else, or the AI)."""
    conflicts = []
    video_saved = {
        "video_url": campaign.video_url or "",
        "video_title": campaign.video_title,
        "video_series_url": campaign.video_series_url,
        "video_thumbnail": campaign.video_thumbnail or "",
    }
    for key, new in edits.items():
        if key == "authors":
            label, orig, saved = "Galaxy Hub authors", form.get("authors_orig"), ", ".join(campaign.authors)
        elif key in video_saved:
            label, orig, saved = key.replace("_", " "), form.get(f"{key}_orig"), video_saved[key]
        elif key.startswith("content:"):
            item = campaign.items.get(key[len("content:") :])
            if item is None or item.published or not item.enabled:
                continue
            label, orig, saved = item.account_name, form.get(f"orig:{item.account_id}"), item.content
        elif key.startswith("alt:"):
            name = key[len("alt:") :]
            media = campaign.image(name)
            if media is None:
                continue
            label, orig, saved = f"alt text of {name}", form.get(f"altorig:{name}"), media.alt_text
        else:
            continue
        if _content_hash(saved) not in (orig, _content_hash(new)):
            conflicts.append(label)
    return conflicts


def apply_form_edits(campaign: Campaign, form: FormData, user: str) -> tuple[bool, list[tuple[str, str]]]:
    """Apply hand edits (authors, video metadata, drafts, alt text) the user actually made on their page.

    Each field carries a hash of what the page was rendered with; fields the user left untouched are skipped
    so concurrent edits by others (or the AI) aren't clobbered (fields both sides changed are refused earlier, see
    edit_conflicts). Returns (changed, flash messages).
    """
    notes: list[tuple[str, str]] = []
    changed = False

    authors_changed = False
    if "authors" in form and _content_hash(form.get("authors")) != form.get("authors_orig"):
        authors, bad = parse_authors(form.get("authors"))
        for b in bad:
            notes.append(("error", f"Ignored “{b}”: not a GitHub handle"))
        if authors != campaign.authors:
            campaign.authors = authors
            campaign.log(user, "authors", ", ".join(authors) or "(none)")
            changed = authors_changed = True

    video_changed = False
    if "video_url" in form and _content_hash(form.get("video_url")) != form.get("video_url_orig"):
        raw_vurl = form.get("video_url").strip()
        if raw_vurl and not _VIDEO_LINK_RE.match(raw_vurl):
            notes.append(("error", "Video URL must start with https://, http://, or /"))
        elif (raw_vurl or None) != campaign.video_url:
            campaign.video_url = raw_vurl or None
            video_changed = True
    if "video_title" in form and _content_hash(form.get("video_title")) != form.get("video_title_orig"):
        vtitle = " ".join(form.get("video_title").split())
        if vtitle != campaign.video_title:
            campaign.video_title = vtitle
            video_changed = True
    if "video_series_url" in form and _content_hash(form.get("video_series_url")) != form.get("video_series_url_orig"):
        vseries = form.get("video_series_url").strip()
        if vseries and not _VIDEO_LINK_RE.match(vseries):
            notes.append(("error", "Video series URL must start with https://, http://, or /"))
        elif vseries != campaign.video_series_url:
            campaign.video_series_url = vseries
            video_changed = True
    if "video_thumbnail" in form and _content_hash(form.get("video_thumbnail")) != form.get("video_thumbnail_orig"):
        vthumb = form.get("video_thumbnail").strip() or None
        if vthumb and campaign.image(vthumb) is None:
            notes.append(("error", f"Thumbnail image {vthumb} is not in Files"))
        elif vthumb != campaign.video_thumbnail:
            campaign.video_thumbnail = vthumb
            video_changed = True
    if video_changed:
        attach_video_thumbnail_to_socials(campaign)
        campaign.log(user, "video", campaign.video_url or campaign.video_thumbnail or "(cleared)")
        changed = True

    edited = []
    for acc_id, item in campaign.items.items():
        if item.published or not item.enabled:
            continue
        if item.platform == "galaxy_notification":
            submitted = _notification_from_form(form, acc_id, item.content)
            if submitted is None:
                continue
            new = submitted.replace("\r\n", "\n").strip()
            if _content_hash(new) == form.get(f"orig:{acc_id}"):
                continue
            if new:
                try:
                    new, _ = parse_or_format_galaxy_notification(new)
                except ValueError as exc:
                    notes.append(("error", f"{item.account_name}: {exc}"))
        else:
            key = f"content:{acc_id}"
            if key not in form:
                continue
            new = form.get(key).replace("\r\n", "\n").strip()
            if _content_hash(new) == form.get(f"orig:{acc_id}"):
                continue  # untouched on this page
            if item.platform == "galaxy_hub" and new:
                new, problem = _normalize_hub(campaign, new)
                if problem:  # saved as typed, so nothing is lost; approval waits until it is fixed
                    notes.append(("error", f"{item.account_name}: {problem}"))
        if new != item.content.strip():
            item.content = new
            edited.append(acc_id)
            sync_hub_images(campaign, item, place=False)  # an image line typed into the article puts it there
            sync_hub_video(campaign, item)
    if authors_changed or video_changed:
        for acc_id, item in campaign.items.items():
            if item.platform == "galaxy_hub" and not item.published and acc_id not in edited and item.content.strip():
                if authors_changed:
                    item.content = _normalize_hub(campaign, item.content)[0]
                if video_changed:
                    sync_hub_video(campaign, item)
    if edited:
        campaign.log(user, "edited", ", ".join(edited))
        changed = True

    alts = []
    for m in campaign.images:
        key = m.name
        if f"alt:{key}" not in form:
            continue
        raw_alt = form.get(f"alt:{key}")
        new_alt = " ".join(raw_alt.split())
        checked = f"altok:{key}" in form
        orig = form.get(f"altorig:{key}")
        if _content_hash(raw_alt) != orig:  # the user rewrote the alt text
            if new_alt != m.alt_text or checked != m.alt_confirmed:
                m.alt_text = new_alt
                m.alt_confirmed = checked and bool(new_alt)
                alts.append(m.name)
        elif checked != (form.get(f"altokorig:{key}") == "1"):  # only the checkbox was toggled
            if _content_hash(m.alt_text) != orig:
                notes.append(("error", f"Alt text of {m.name} changed meanwhile; check it again"))
            elif m.alt_confirmed != checked:
                m.alt_confirmed = checked
                alts.append(m.name)
    if alts:
        campaign.log(user, "alt text", ", ".join(alts))
        changed = True
    return changed, notes


def is_image_upload(up: Upload) -> bool:
    return bool(sniff_image_type(up.data)) or up.filename.lower().endswith(_IMAGE_SUFFIXES)


def is_video_upload(up: Upload) -> bool:
    return bool(sniff_video_clip_type(up.data)) or up.filename.lower().endswith(_VIDEO_SUFFIXES)


def split_uploads(form: FormData) -> tuple[list[Upload], list[tuple[str, bytes]], list[str], list[tuple[str, bytes]]]:
    """The unified Files field and the web-pages box: (images, source docs as (name, bytes), links, video/srt assets)."""
    uploads = [u for u in form.files.get("file:files", []) if u.filename or u.data]
    images = [u for u in uploads if is_image_upload(u)]
    videos = [(u.filename, u.data) for u in uploads if not is_image_upload(u) and is_video_upload(u)]
    files = [(u.filename, u.data) for u in uploads if not is_image_upload(u) and not is_video_upload(u)]
    links = [line.strip() for line in form.get("source_urls").splitlines() if line.strip()]
    return images, files, links, videos


def source_room(campaign: Campaign, files: int, links: int, chars: int = 0) -> str | None:
    """Why the campaign can't take this many more sources, or None."""
    have_files = sum(s.kind == "file" for s in campaign.sources)
    have_links = sum(s.kind == "url" for s in campaign.sources)
    if have_files + files > MAX_SOURCE_FILES:
        return f"A campaign reads at most {MAX_SOURCE_FILES} documents; remove one in Files first."
    if have_links + links > MAX_SOURCE_LINKS:
        return f"A campaign reads at most {MAX_SOURCE_LINKS} web pages; remove one in Files first."
    total = sum(s.chars for s in campaign.sources) + chars
    if chars and total > MAX_SOURCE_CHARS:
        return (
            f"All sources together would be {total:,} characters, more than the {MAX_SOURCE_CHARS:,} the AI reads; "
            "remove one in Files first."
        )
    return None


def item_problems(campaign: Campaign, account_id: str) -> list[str]:
    """approval_problems restricted to one channel (for retries)."""
    copy = campaign.model_copy(deep=True)
    for acc_id, item in copy.items.items():
        if acc_id != account_id:
            item.enabled = False
    return approval_problems(copy)


def _split_frontmatter(content: str) -> tuple[dict[str, Any], str]:
    try:
        meta, body = split_hub_frontmatter(content)
    except ValueError:  # shown raw; approval_problems explains
        return {}, content
    return (meta, body) if meta is not None else ({}, content)


def _linkify(text: str) -> str:
    out, pos = [], 0
    for m in _URL_RE.finditer(text):
        url = html.escape(m.group(0))
        out.append(html.escape(text[pos : m.start()]))
        out.append(f'<a href="{url}" target="_blank" rel="noopener noreferrer">{url}</a>')
        pos = m.end()
    out.append(html.escape(text[pos:]))
    return "".join(out)


def _image_url(slug: str, name: str) -> str:
    return f"/c/{slug}/image/{urllib.parse.quote(name)}"


def _fmt_time(iso: str | None) -> str:
    return (iso or "")[:16].replace("T", " ")


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------

_CSS = """
/* Galaxy Hub look (galaxy-hub/astro/DESIGN.md, @galaxyproject/brand-tokens): navy mastheads frame light content,
   white cards, Atkinson Hyperlegible, gold kept for high-impact moments (primary CTA, accent bars, focus). */
@font-face { font-family:"Atkinson Hyperlegible"; font-weight:400; font-display:swap;
             src:url(/static/atkinson-hyperlegible-latin-400-normal.woff2) format("woff2"); }
@font-face { font-family:"Atkinson Hyperlegible"; font-weight:700; font-display:swap;
             src:url(/static/atkinson-hyperlegible-latin-700-normal.woff2) format("woff2"); }
:root { --dark:#2c3143; --primary:#25537b; --gold:#ffd700; --gold-dark:#d19e00; --grey:#58585a; --medium:#3c435c;
        --bg:#edf4fa; --panel:#fff; --line:#d7e3ee; --text:#2c3143; --muted:#6c6c6e;
        --accent:#25537b; --ok:#1e7b46; --warn:#8a5a00; --bad:#b42318; --ai:#25537b;
        --mono:ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; }
* { box-sizing:border-box; }
body { margin:0; background:var(--bg); color:var(--grey);
       font:16px/1.55 "Atkinson Hyperlegible", system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; }
h1, h2, h3, h4 { color:var(--dark); line-height:1.25; }
a { color:var(--primary); text-decoration-color:color-mix(in srgb, var(--primary) 40%, transparent); transition:color .15s; }
a:hover { color:var(--gold-dark); text-decoration-color:var(--gold-dark); }
code { font-family:var(--mono); font-size:.875em; background:#f3f4f6; color:var(--dark); padding:2px 6px; border-radius:4px; }
:focus-visible { outline:3px solid var(--gold); outline-offset:2px; }

/* masthead */
.masthead { background:var(--dark); border-bottom:4px solid var(--gold); color:#fff; }
.masthead-inner { max-width:1400px; margin:0 auto; padding:10px 16px; display:flex; justify-content:space-between;
                  align-items:center; gap:12px; flex-wrap:wrap; }
.brand { display:inline-flex; align-items:center; gap:12px; color:#fff; text-decoration:none; font-weight:700;
         font-size:21px; letter-spacing:-.01em; }
.brand img { width:36px; height:36px; display:block; }
.brand:hover { color:var(--gold); }
.masthead .muted { color:#cfd5e2; } .masthead b { color:#fff; }
.masthead button { background:transparent; color:#fff; border:1px solid rgba(255,255,255,.35); }
.masthead button:hover { background:rgba(255,255,255,.1); }
.wrap { max-width:1400px; margin:0 auto; padding:24px 16px 120px; }

/* page header: navy-to-blue gradient, 24px grid texture, gold bottom border and accent bar */
.page-header { position:relative; overflow:hidden; color:#fff; border-radius:8px; padding:28px 32px; margin-bottom:20px;
               background:linear-gradient(135deg, var(--dark) 0%, var(--primary) 100%); border-bottom:4px solid var(--gold); }
.page-header::before { content:""; position:absolute; inset:0; pointer-events:none;
  background-image:linear-gradient(rgba(255,255,255,.03) 1px, transparent 1px),
                   linear-gradient(90deg, rgba(255,255,255,.03) 1px, transparent 1px);
  background-size:24px 24px; }
.page-header > * { position:relative; }
.page-header h1 { display:flex; align-items:center; gap:12px; margin:0; color:#fff; font-size:32px; letter-spacing:-.015em; }
.page-header h1::before { content:""; flex:none; width:4px; height:1.15em; background:var(--gold); }
.page-header p { margin:10px 0 0; color:rgba(255,255,255,.82); font-size:17px; max-width:980px; overflow-wrap:anywhere; }
.page-header .muted { color:rgba(255,255,255,.72); font-size:14px; } .page-header b { color:#fff; }
.page-header a { color:#fff; text-decoration-color:rgba(255,255,255,.4); } .page-header a:hover { color:var(--gold); }
.page-header .chip { background:rgba(255,255,255,.12); color:#fff; }
.page-header .meta-top { display:flex; gap:8px; align-items:center; flex-wrap:wrap; margin-bottom:12px; }
@media (max-width:640px) { .page-header { padding:20px; } .page-header h1 { font-size:24px; } }

/* surfaces */
.muted { color:var(--muted); font-size:14px; }
.panel, .card { background:var(--panel); border:1px solid rgba(37,83,123,.12); border-radius:8px; padding:20px;
                margin-bottom:18px; box-shadow:0 1px 2px rgba(44,49,67,.06); }
.panel h2 { margin:0 0 12px; font-size:22px; }
.panel > b:first-child, .panel > label > b:first-child { color:var(--dark); font-size:17px; }
.banner { border-radius:0 8px 8px 0; padding:12px 16px; margin-bottom:18px; background:#fdecea;
          border-left:4px solid var(--bad); color:#5c1a14; }
.note { border-radius:0 8px 8px 0; padding:12px 16px; margin-bottom:18px; background:#fff;
        border-left:4px solid var(--primary); color:var(--dark); box-shadow:0 1px 2px rgba(44,49,67,.06); }
.warnbox { border-radius:0 8px 8px 0; padding:12px 16px; margin-bottom:18px; background:#fff8d6;
           border-left:4px solid var(--gold-dark); color:#4d3b00; }
.chip { font-family:var(--mono); font-size:12px; color:var(--primary); background:var(--bg); padding:2px 8px; border-radius:4px; }
.badge { display:inline-block; font-size:12px; font-weight:700; letter-spacing:.03em; padding:3px 10px; border-radius:6px;
         border:1px solid transparent; }
.b-draft { background:#fff3b0; color:#4d3b00; border-color:#f0d24a; }
.b-published { background:#e2f3e8; color:#14532d; border-color:#9fd3b3; }
.b-partial { background:#e3eef8; color:var(--primary); border-color:#b7cfe6; }
.b-working { background:var(--primary); color:#fff; }
.b-failed { background:#fdecea; color:#8a1c12; border-color:#f3b5ad; }
.b-archived { background:#eceef2; color:var(--grey); border-color:#d5d9e0; }

/* channel cards */
.card-head { display:flex; justify-content:space-between; align-items:flex-start; gap:12px; margin-bottom:10px; }
.card-head h3 { margin:6px 0 0; font-size:20px; }
.count { font-family:var(--mono); font-size:12px; color:var(--muted); margin-top:6px; text-align:right; }
.count.over { color:var(--bad); font-weight:700; }
.cols { display:grid; grid-template-columns:1fr; gap:16px; }
@media (min-width:1000px) { .cols { grid-template-columns:1fr 1fr; } }
.preview { background:#fff; color:var(--grey); border:1px solid var(--line); border-radius:8px; padding:18px 22px;
           overflow-wrap:anywhere; max-height:720px; overflow:auto; }
.preview img { max-width:100%; height:auto; border-radius:8px; }
.social { white-space:pre-wrap; font-size:15px; color:var(--dark); }
.thumbs { display:flex; flex-wrap:wrap; gap:6px; margin-top:12px; }
.thumbs img { width:120px; height:90px; object-fit:cover; border-radius:6px; border:1px solid var(--line); }
/* Hub article preview: the Hub's prose styles */
.hub h1 { font-size:28px; margin:0 0 6px; letter-spacing:-.01em; }
.hub .tease { color:var(--grey); font-size:17px; margin:0 0 10px; }
.hub .tags span { display:inline-block; font-size:13px; font-weight:700; color:var(--dark); border:1px solid rgba(37,83,123,.3);
                  border-radius:6px; padding:1px 9px; margin:0 6px 12px 0; }
.hub h2 { font-size:22px; border-bottom:2px solid rgba(255,215,0,.35); padding-bottom:.4rem; margin-top:1.6em; }
.hub h3 { font-size:18px; }
.hub blockquote { margin:1em 0; border-left:4px solid var(--gold); background:rgba(255,215,0,.05); padding:1rem;
                  border-radius:0 8px 8px 0; }
.hub pre { background:#1f2937; color:#f3f4f6; padding:12px; border-radius:8px; overflow:auto; }
.hub pre code { background:none; color:inherit; padding:0; }
.hub table { border-collapse:collapse; width:100%; font-size:14px; }
.hub th { background:var(--primary); color:#fff; font-weight:700; text-align:left; }
.hub td, .hub th { border:1px solid var(--line); padding:6px 10px; vertical-align:top; }
.hub tr:nth-child(even) td { background:rgba(37,83,123,.03); }

/* forms */
textarea, input[type=text], input[type=url], select {
  width:100%; background:#fff; color:var(--dark); border:1px solid #b9cde0; border-radius:6px; padding:10px 12px;
  font:15px/1.5 "Atkinson Hyperlegible", system-ui, sans-serif; transition:border-color .15s, box-shadow .15s; }
.cols textarea, .img textarea { font:14px/1.5 var(--mono); }
textarea:focus, input[type=text]:focus, input[type=url]:focus, select:focus {
  outline:none; border-color:var(--primary); box-shadow:0 0 0 3px rgba(255,215,0,.55); }
textarea[readonly], input[readonly], select:disabled { background:#f4f7fa; color:var(--grey); }
input[type=file] { color:var(--muted); font-size:14px; }
input[type=checkbox] { accent-color:var(--primary); width:16px; height:16px; }
.row { display:flex; gap:8px; margin-top:8px; align-items:flex-start; } .row > textarea, .row > input { flex:1; }
button, .button { cursor:pointer; font:700 15px/1.2 "Atkinson Hyperlegible", system-ui, sans-serif; padding:10px 18px;
  border-radius:8px; border:1px solid rgba(37,83,123,.35); background:#fff; color:var(--primary); white-space:nowrap;
  text-decoration:none; display:inline-block; transition:background-color .15s, color .15s, border-color .15s; }
button:hover, .button:hover { background:var(--bg); color:var(--primary); }
button:disabled, button:disabled:hover { opacity:.45; cursor:not-allowed; background:#fff; }
button.small { font-size:13px; padding:5px 10px; }
.btn-go { background:var(--gold); color:var(--dark); border-color:var(--gold); }
.btn-go:hover { background:var(--gold-dark); border-color:var(--gold-dark); color:var(--dark); }
.btn-go:disabled, .btn-go:disabled:hover { background:var(--gold); }
.btn-ai { background:var(--primary); color:#fff; border-color:var(--primary); }
.btn-ai:hover { background:var(--dark); border-color:var(--dark); color:#fff; }
.btn-ai:disabled, .btn-ai:disabled:hover { background:var(--primary); }
.btn-bad { background:var(--bad); color:#fff; border-color:var(--bad); } .btn-bad:hover { background:#8a1c12; color:#fff; }
.actions { position:sticky; bottom:16px; z-index:5; display:flex; gap:12px; flex-wrap:wrap; align-items:center;
           margin-top:20px; background:#fff; padding:14px 16px; border-radius:8px; border:1px solid rgba(37,83,123,.15);
           border-left:4px solid var(--gold); box-shadow:0 6px 24px rgba(44,49,67,.18); }
.style-notes { margin:6px 0 10px; font-size:14px; } .style-notes summary { color:var(--warn); cursor:pointer; font-weight:700; }
.style-notes .checklist { margin-top:6px; }
.checklist { margin:0; padding-left:18px; color:var(--warn); font-size:14px; flex-basis:100%; }
.hidden-default { position:absolute; left:-9999px; }

/* campaign list */
table.list { width:100%; border-collapse:collapse; }
.list th { text-align:left; padding:8px 10px; font-size:13px; color:var(--muted); border-bottom:2px solid var(--line); }
.list td { text-align:left; padding:10px; border-bottom:1px solid var(--line); }
.list tr:nth-child(odd) td { background:rgba(37,83,123,.03); }
.list tr:hover td { background:rgba(255,215,0,.08); }
.list td a { font-weight:700; }
.channel-grid { overflow-x:auto; margin-top:10px; }
.channel-grid table { border-collapse:collapse; }
.channel-grid th { padding:6px 14px; font-size:13px; font-weight:600; color:var(--muted); text-align:center; white-space:nowrap; }
.channel-grid th[scope=row] { padding-left:0; text-align:left; color:var(--dark); font-size:15px; border-top:1px solid var(--line); }
.channel-grid td { padding:0; text-align:center; border-top:1px solid var(--line); }
.channel-grid tr:hover td, .channel-grid tr:hover th[scope=row] { background:rgba(255,215,0,.08); }
.channel-grid label { display:block; padding:8px 14px; cursor:pointer; }
.channel-grid input { width:18px; height:18px; margin:0; cursor:pointer; }
@media (max-width: 560px) {  /* phones: one block per organization, each box labeled with its network */
  .channel-grid table, .channel-grid tbody, .channel-grid tr { display:block; }
  .channel-grid thead { display:none; }
  .channel-grid tr { padding:8px 0; border-top:1px solid var(--line); }
  .channel-grid th[scope=row] { display:block; padding:0 0 4px; border:0; white-space:normal; }
  .channel-grid td { display:inline-block; border:0; }
  .channel-grid td:empty { display:none; }
  .channel-grid label { display:inline-flex; gap:6px; align-items:center; padding:4px 16px 4px 0; font-size:14px; }
  .channel-grid label::after { content:attr(data-net); }
}
.field { margin:12px 0; }
.field-hint { display:block; margin:2px 0 6px; }
.sources-in input[type=file], .files-in input[type=file] { display:block; margin:2px 0 4px; }
.sources-in textarea, .files-in textarea { margin-top:8px; }
.files-in { margin-top:10px; }
.files-sub { margin-top:16px; padding-top:12px; border-top:1px solid var(--line); }
.uses { display:flex; flex-wrap:wrap; gap:6px; margin:8px 0; }
button.use, span.use { font:700 13px/1.25 "Atkinson Hyperlegible", system-ui, sans-serif; padding:4px 10px;
  border-radius:999px; border:1px solid #b9cde0; background:#fff; color:var(--primary); white-space:normal; text-align:left; }
button.use.on, span.use.on { background:var(--primary); color:#fff; border-color:var(--primary); }
button.use.on:hover { background:var(--dark); border-color:var(--dark); color:#fff; }
span.use.on { opacity:.75; }
.card-images { margin-top:8px; }
.sources ul { list-style:none; margin:8px 0 0; padding:0; }
.sources li { padding:8px 0; border-top:1px solid var(--line); overflow-wrap:anywhere; }
.sources li > a { font-weight:700; }
.sources summary { cursor:pointer; color:var(--primary); font-size:14px; margin-top:4px; }
.sources pre { max-height:340px; overflow:auto; white-space:pre-wrap; margin:6px 0 0; padding:10px 12px;
               background:#f7f9fb; border:1px solid var(--line); border-radius:6px; font:13px/1.5 var(--mono); color:var(--dark); }

/* Hub authors picker: chips plus a searchable dropdown */
.author-picker { position:relative; }
.ap-box { display:flex; align-items:center; gap:8px; min-height:44px; padding:5px 6px 5px 8px; background:#fff;
          border:1px solid #b9cde0; border-radius:6px; cursor:pointer; }
.ap-box:hover { border-color:var(--primary); }
.ap-box.ro { cursor:default; background:#f4f7fa; border-color:#b9cde0; }
.ap-chips { display:flex; flex-wrap:wrap; gap:6px; flex:1; min-width:0; }
.ap-chip { display:inline-flex; align-items:center; gap:6px; max-width:100%; padding:3px 4px 3px 10px; border-radius:999px;
           background:var(--bg); border:1px solid var(--line); color:var(--dark); font-size:14px; line-height:1.3; }
.ap-box.ro .ap-chip { padding-right:10px; }
.ap-chip small { color:var(--muted); font-family:var(--mono); font-size:12px; }
.ap-chip.unknown { background:#fff4e0; border-color:var(--gold-dark); }
.ap-x { border:0; background:none; padding:0 6px; font-size:17px; line-height:1; color:var(--muted); border-radius:999px; }
.ap-x:hover { background:rgba(37,83,123,.12); color:var(--bad); }
.ap-toggle { flex:none; }
.ap-menu { position:absolute; z-index:30; left:0; right:0; top:calc(100% + 4px); background:#fff; border:1px solid var(--line);
           border-radius:8px; box-shadow:0 10px 28px rgba(44,49,67,.2); padding:8px; outline:none; }
.ap-menu input[type=search] { width:100%; padding:9px 12px; border:1px solid #b9cde0; border-radius:6px;
                              font:15px/1.4 "Atkinson Hyperlegible", system-ui, sans-serif; color:var(--dark); }
.ap-menu input[type=search]:focus { outline:none; border-color:var(--primary); box-shadow:0 0 0 3px rgba(255,215,0,.55); }
.ap-list { max-height:min(340px, 55vh); overflow-y:auto; margin-top:6px; overscroll-behavior:contain; }
.ap-group { position:sticky; top:0; background:#fff; padding:8px 8px 4px; font-size:12px; font-weight:700;
            letter-spacing:.05em; text-transform:uppercase; color:var(--muted); }
.ap-opt { display:flex; align-items:center; gap:10px; padding:7px 8px; border-radius:4px; cursor:pointer; color:var(--dark); }
.ap-opt:hover, .ap-opt:focus-within { background:rgba(255,215,0,.14); }
.ap-opt[hidden], .ap-group[hidden], .ap-none[hidden] { display:none; }
.ap-name { min-width:0; overflow-wrap:anywhere; }
.ap-id { margin-left:auto; padding-left:12px; color:var(--muted); font:13px var(--mono); white-space:nowrap; }
.ap-none { padding:8px; }
.ap-chip > span { min-width:0; overflow-wrap:anywhere; }
@media (max-width: 560px) {  /* phones: the ID goes under the name */
  .ap-opt { flex-wrap:wrap; row-gap:0; }
  .ap-id { flex-basis:100%; margin-left:26px; padding-left:0; white-space:normal; overflow-wrap:anywhere; }
  .ap-chip small { display:none; }
}
.history li { margin-bottom:4px; }

/* images */
.grid { display:grid; grid-template-columns:repeat(auto-fill, minmax(220px, 1fr)); gap:12px; margin-top:8px; }
.img { background:#fff; border:1px solid var(--line); border-radius:8px; padding:10px; }
.img img { width:100%; height:140px; object-fit:contain; background:var(--bg); border-radius:6px; }
.img textarea { font-size:13px; margin-top:6px; }
.img label { display:flex; gap:6px; align-items:center; font-size:14px; margin:6px 0; color:var(--dark); }

/* chat */
.chat-log { max-height:460px; overflow:auto; margin:12px 0; display:flex; flex-direction:column; gap:8px; }
.msg { border-radius:8px; padding:10px 14px; background:var(--bg); border:1px solid var(--line); color:var(--dark); }
.msg .text { white-space:pre-wrap; overflow-wrap:anywhere; }
.msg-assistant { background:#fff; border-left:4px solid var(--primary); }
.msg-system { background:#fff; border-style:dashed; color:var(--muted); }
.msg-error { border-color:var(--bad); border-left:4px solid var(--bad); color:var(--bad); }
.thinking { border-left-color:var(--gold); }
.spin { display:inline-block; width:14px; height:14px; border:2px solid #cde0f0; border-top-color:var(--primary);
        border-radius:50%; animation:spin .8s linear infinite; vertical-align:-2px; }
.page-header .spin, .masthead .spin { border-color:rgba(255,255,255,.3); border-top-color:var(--gold); }
@keyframes spin { to { transform:rotate(360deg); } }
@media (prefers-reduced-motion: reduce) { .spin { animation-duration:3s; } }
.elapsed { color:var(--muted); font-family:var(--mono); font-size:13px; margin-left:6px; }
.job-bar { flex-basis:100%; font-size:15px; color:var(--dark); }
button.sending { opacity:.75; cursor:progress; }
#overlay { position:fixed; inset:0; background:rgba(44,49,67,.88); color:#fff; display:flex; align-items:center;
           justify-content:center; font-size:20px; z-index:10; } #overlay[hidden] { display:none; }
/* video card & Galaxy broadcast notification banner */
.video-preview-card { border:1px solid var(--line); border-left:4px solid var(--gold); border-radius:8px; padding:12px 14px;
                      margin:12px 0; background:var(--bg); }
.video-preview-card img { max-height:200px; width:auto; display:block; margin-bottom:8px; border-radius:6px; }
.bcast-banner { border-radius:8px; padding:14px 18px; border:1px solid #b7cfe6; border-left:5px solid var(--primary);
                background:#f2f8fd; color:var(--dark); margin-bottom:14px; }
.bcast-banner.v-warning { background:#fff8d6; border-color:#f0d24a; border-left-color:var(--gold-dark); color:#4d3b00; }
.bcast-banner.v-urgent { background:#fdecea; border-color:#f3b5ad; border-left-color:var(--bad); color:#5c1a14; }
.bcast-meta { display:flex; justify-content:space-between; gap:8px; font-size:12px; margin-bottom:6px; flex-wrap:wrap; }
.bcast-subj { font-weight:700; font-size:17px; margin-bottom:4px; }
.bcast-msg p { margin:4px 0; font-size:15px; }
.bcast-links { display:flex; gap:8px; flex-wrap:wrap; margin-top:10px; }
.bcast-btn { display:inline-block; padding:5px 12px; border-radius:6px; background:var(--primary); color:#fff !important;
             text-decoration:none; font-size:13px; font-weight:700; }
.bcast-export pre { background:#1f2937; color:#f3f4f6; padding:10px 12px; border-radius:6px; overflow:auto;
                    font:12px/1.45 var(--mono); max-height:220px; margin:6px 0; }
.notif-grid { display:grid; grid-template-columns:1fr 1fr; gap:10px; margin:8px 0; }
@media (max-width:640px) { .notif-grid { grid-template-columns:1fr; } }
"""

_JS = r"""
const overlay = document.getElementById('overlay');
document.querySelectorAll('[data-confirm]').forEach(b => b.addEventListener('click', e => {
  if (!confirm(b.dataset.confirm)) e.preventDefault();
}));
let sending = false;
function thinkingBubble(label) {
  const d = document.createElement('div');
  d.className = 'msg msg-assistant thinking';
  d.innerHTML = '<div class="muted"><b>AI</b></div><div class="text"><span class="spin"></span> <b></b></div>';
  d.querySelector('.text b').textContent = label;
  return d;
}
document.querySelectorAll('form[method=POST]').forEach(f => f.addEventListener('submit', e => {
  if (sending) { e.preventDefault(); return; }  // no double submits while the request is on its way
  sending = true;
  const b = e.submitter;
  if (b && b.tagName === 'BUTTON' && !b.classList.contains('hidden-default')) {
    b.classList.add('sending');
    b.textContent = b.dataset.sending || 'Working…';
  }
  const input = document.getElementById('chat-input');
  if (b && b.value === 'chat' && input && input.value.trim()) {
    let log = document.getElementById('chat-log');
    if (!log) {
      log = document.createElement('div');
      log.className = 'chat-log'; log.id = 'chat-log';
      input.closest('.row').before(log);
    }
    const mine = document.createElement('div');
    mine.className = 'msg msg-user';
    mine.innerHTML = '<div class="muted"><b>You</b></div><div class="text"></div>';
    mine.querySelector('.text').textContent = input.value.trim();
    log.append(mine, thinkingBubble('Sending to the AI…'));
    log.scrollTop = log.scrollHeight;
  }
  if ([...f.querySelectorAll('input[type=file]')].some(i => i.files.length)) {
    overlay.querySelector('span').textContent = 'Uploading…';
    overlay.hidden = false;
  }
}));
window.addEventListener('pageshow', e => { if (e.persisted) location.reload(); });  // back button: no stale "Sending…"
const job = document.getElementById('job');
if (job) {
  const started = Date.now();
  const fmt = s => Math.floor(s / 60) + ':' + String(Math.floor(s % 60)).padStart(2, '0');
  setInterval(() => document.querySelectorAll('.elapsed').forEach(t => {
    t.textContent = fmt(+t.dataset.elapsed + (Date.now() - started) / 1000);
  }), 1000);
  const poll = async () => {
    try {
      const r = await fetch(job.dataset.status, {cache: 'no-store', credentials: 'same-origin'});
      if (r.redirected) { location.reload(); return; }  // signed out
      if (r.ok && (await r.json()).busy !== job.dataset.busy) { location.reload(); return; }
    } catch (err) { /* server restarting or offline: keep trying */ }
    setTimeout(poll, 2500);
  };
  setTimeout(poll, 2500);
}
const XRE = new RegExp(__X_URL_RE__, 'gi');
function xw(s) {
  let n = 0;
  for (const ch of s) {
    const c = ch.codePointAt(0);
    n += (c <= 4351 || (c >= 8192 && c <= 8205) || (c >= 8208 && c <= 8223) || (c >= 8242 && c <= 8247)) ? 1 : 2;
  }
  return n;
}
function xlen(t) {
  t = t.normalize('NFC');
  let total = 0, pos = 0;
  for (const m of t.matchAll(XRE)) { total += xw(t.slice(pos, m.index)) + 23; pos = m.index + m[0].length; }
  return total + xw(t.slice(pos));
}
document.querySelectorAll('textarea[data-counter]').forEach(t => t.addEventListener('input', () => {
  const c = document.getElementById(t.dataset.counter), max = +t.dataset.max, kind = t.dataset.kind;
  const v = t.value.trim(), n = kind === 'x' ? xlen(v) : [...v].length;
  c.textContent = kind === 'hub' ? n + ' chars' : n + ' / ' + max + ' chars';
  c.classList.toggle('over', kind !== 'hub' && n > max);
}));
document.querySelectorAll('input[data-counter]').forEach(inp => inp.addEventListener('input', () => {
  const c = document.getElementById(inp.dataset.counter), max = +inp.dataset.max;
  const n = [...inp.value.trim()].length;
  c.textContent = n + ' / ' + max + ' chars';
  c.classList.toggle('over', n > max);
}));
document.querySelectorAll('[data-copy]').forEach(btn => btn.addEventListener('click', async () => {
  const src = document.getElementById(btn.dataset.copy);
  if (!src || !navigator.clipboard) return;
  const prev = btn.textContent;
  try {
    await navigator.clipboard.writeText(src.textContent);
    btn.textContent = 'Copied!';
    setTimeout(() => { btn.textContent = prev; }, 1600);
  } catch (err) { btn.textContent = 'Copy failed'; }
}));
const chatInput = document.getElementById('chat-input');
if (chatInput) chatInput.addEventListener('keydown', e => {
  if (e.key === 'Enter' && (e.ctrlKey || e.metaKey)) { e.preventDefault(); document.getElementById('chat-send').click(); }
});
const chatLog = document.getElementById('chat-log');
if (chatLog) chatLog.scrollTop = chatLog.scrollHeight;
// Hub authors: chips for the chosen IDs plus a dropdown of everyone in the Hub's lists; type to filter.
// The comma-separated input stays the form field, so the server sees the same value with or without this script.
const fold = s => s.normalize('NFD').replace(/[̀-ͯ]/g, '').toLowerCase();
const el = (tag, cls, text) => {
  const e = document.createElement(tag);
  if (cls) e.className = cls;
  if (text !== undefined) e.textContent = text;
  return e;
};
document.querySelectorAll('.author-picker').forEach(picker => {
  const input = picker.querySelector('input[name=authors]');
  const known = JSON.parse(picker.querySelector('script').textContent);  // [id, name, is organisation]
  const names = new Map(known.map(([id, name]) => [id, name]));
  const ro = input.readOnly;
  let picked = input.value.split(/[,\s]+/).map(s => s.replace(/^@/, '')).filter(Boolean);
  input.type = 'hidden';
  const box = el('div', 'ap-box' + (ro ? ' ro' : ''));
  const chips = el('span', 'ap-chips');
  const toggle = el('button', 'ap-toggle small', 'Add ▾');
  toggle.type = 'button';
  toggle.setAttribute('aria-haspopup', 'listbox');
  toggle.setAttribute('aria-expanded', 'false');
  toggle.setAttribute('aria-label', 'Add Galaxy Hub authors');
  box.append(chips);
  if (!ro) box.append(toggle);
  const menu = el('div', 'ap-menu');
  menu.hidden = true;
  menu.tabIndex = -1;
  const search = el('input');
  search.type = 'search';
  search.placeholder = `Search ${known.length} people and organisations by name or ID`;
  search.setAttribute('aria-label', 'Search Galaxy Hub authors');
  const list = el('div', 'ap-list');
  list.setAttribute('role', 'group');
  const none = el('div', 'ap-none muted');
  menu.append(search, list, none);
  picker.append(box, menu);
  let rows = null;

  const save = () => {
    input.value = picked.join(', ');
    chips.replaceChildren(...picked.map(id => {
      const chip = el('span', 'ap-chip' + (names.has(id) ? '' : ' unknown'));
      chip.title = names.has(id) ? id : `${id} is not in the Hub's contributor lists`;
      chip.append(el('span', '', names.get(id) || id));
      if (names.has(id) && names.get(id) !== id) chip.append(el('small', '', id));
      if (!ro) {
        const x = el('button', 'ap-x', '×');
        x.type = 'button';
        x.setAttribute('aria-label', `Remove ${names.get(id) || id}`);
        x.addEventListener('click', e => { e.stopPropagation(); set(id, false); });
        chip.append(x);
      }
      return chip;
    }));
    if (!picked.length) chips.append(el('span', 'muted', ro ? 'None' : 'No authors yet'));
    if (rows) rows.forEach(r => { r.check.checked = picked.includes(r.id); });
  };
  const set = (id, on) => {
    picked = picked.filter(p => p !== id);
    if (on) picked.push(id);
    save();
  };
  const build = () => {
    rows = [];
    let group = null;
    for (const [id, name, org] of known) {
      if (group !== org) {
        group = org;
        list.append(el('div', 'ap-group', org ? 'Organisations' : 'People'));
      }
      const row = el('label', 'ap-opt');
      const check = el('input');
      check.type = 'checkbox';
      check.addEventListener('change', () => set(id, check.checked));
      row.append(check, el('span', 'ap-name', name), el('span', 'ap-id', id));
      list.append(row);
      rows.push({id, row, check, key: fold(name + ' ' + id)});
    }
    save();
  };
  const filter = () => {
    const terms = fold(search.value).split(/\s+/).filter(Boolean);
    let shown = 0;
    rows.forEach(r => { r.row.hidden = !terms.every(t => r.key.includes(t)); shown += !r.row.hidden; });
    list.querySelectorAll('.ap-group').forEach(g => {
      let n = g.nextElementSibling, any = false;
      while (n && !n.classList.contains('ap-group')) { any = any || !n.hidden; n = n.nextElementSibling; }
      g.hidden = !any;
    });
    const raw = search.value.trim().replace(/^@/, '');
    none.hidden = shown > 0;
    none.textContent = raw && /^[^\s,]+$/.test(raw)
      ? `No match. Press Enter to add “${raw}” anyway; approval stays blocked until the Hub lists it.`
      : 'No match.';
  };
  const open = () => {
    if (ro || !menu.hidden) return;
    if (!rows) build();
    menu.hidden = false;
    toggle.setAttribute('aria-expanded', 'true');
    search.value = '';
    filter();
    list.scrollTop = 0;
    search.focus();
  };
  const close = refocus => {
    if (menu.hidden) return;
    menu.hidden = true;
    toggle.setAttribute('aria-expanded', 'false');
    if (refocus) toggle.focus();
  };
  const visible = () => rows.filter(r => !r.row.hidden);
  box.addEventListener('click', e => { if (e.target.closest('.ap-x')) return; menu.hidden ? open() : close(true); });
  search.addEventListener('input', filter);
  search.addEventListener('keydown', e => {
    if (e.key === 'Enter') {  // never submit the form from here
      e.preventDefault();
      const first = visible()[0], raw = search.value.trim().replace(/^@/, '');
      if (first) set(first.id, !first.check.checked);
      else if (raw && /^[^\s,]+$/.test(raw)) set(raw, true);
      search.value = '';
      filter();
    } else if (e.key === 'ArrowDown') {
      e.preventDefault();
      const first = visible()[0];
      if (first) first.check.focus();
    }
  });
  list.addEventListener('keydown', e => {
    if (e.key !== 'ArrowDown' && e.key !== 'ArrowUp') return;
    e.preventDefault();
    const boxes = visible().map(r => r.check), i = boxes.indexOf(document.activeElement);
    if (e.key === 'ArrowUp' && i <= 0) search.focus();
    else if (boxes[i + (e.key === 'ArrowDown' ? 1 : -1)]) boxes[i + (e.key === 'ArrowDown' ? 1 : -1)].focus();
  });
  menu.addEventListener('keydown', e => { if (e.key === 'Escape') { e.preventDefault(); close(true); } });
  document.addEventListener('pointerdown', e => { if (!picker.contains(e.target)) close(false); });
  document.addEventListener('focusin', e => { if (!picker.contains(e.target)) close(false); });
  save();
});
"""


_JS = _JS.replace("__X_URL_RE__", json.dumps(X_URL_RE.pattern))  # the counter must agree with the server


def _messages_html(messages: list[tuple[str, str]] | None) -> str:
    out = []
    for level, text in messages or []:
        cls = {"error": "banner", "warn": "warnbox"}.get(level, "note")
        out.append(f'<div class="{cls}">{html.escape(text)}</div>')
    return "".join(out)


def _page(
    app: DashboardApp | None,
    title: str,
    body: str,
    viewer: Viewer | None = None,
    refresh: bool = False,
) -> str:
    user_box = ""
    warnings = ""
    if viewer:
        user_box = (
            f'<form method="POST" action="/logout" class="muted">Signed in as <b>{html.escape(viewer.user)}</b> '
            f"({html.escape(viewer.role)}) "
            f'<input type="hidden" name="csrf" value="{html.escape(viewer.csrf)}">'
            f'<button type="submit" class="small">Log out</button></form>'
        )
        if app:
            warnings = "".join(f'<div class="warnbox">{html.escape(w)}</div>' for w in list(app.token_warnings.values()))
    meta_refresh = f'<noscript><meta http-equiv="refresh" content="{REFRESH_SECONDS}"></noscript>' if refresh else ""
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
{meta_refresh}<title>{html.escape(title)}</title>
<link rel="icon" href="/static/galaxy-mark.svg" type="image/svg+xml"><style>{_CSS}</style></head>
<body>
<header class="masthead"><div class="masthead-inner">
  <a class="brand" href="/"><img src="/static/galaxy-mark.svg" alt="Galaxy"><span>Outreach Studio</span></a>
  {user_box}
</div></header>
<main class="wrap">
{warnings}
{body}
</main>
<div id="overlay" hidden><span>Working…</span></div>
<script>{_JS}</script>
</body></html>"""


def render_login(app: DashboardApp | None = None, error: str | None = None) -> str:
    err = f'<div class="banner">{html.escape(error)}</div>' if error else ""
    body = f"""<div style="max-width:620px;margin:40px auto 0;">{err}
<header class="page-header"><h1>Outreach Studio</h1>
  <p>Draft, review and publish Galaxy news and social posts.</p></header>
<div class="panel">
  <p style="margin-top:0;"><a class="button btn-go" href="/auth/github">Sign in with GitHub</a></p>
  <p class="muted" style="margin-bottom:0;">Only GitHub accounts on the Outreach Studio allowlist can sign in.</p>
</div></div>"""
    return _page(app, "Sign in — Outreach Studio", body)


def render_denied(app: DashboardApp | None, handle: str) -> str:
    h = html.escape(handle)
    body = f"""<div class="banner">GitHub user <b>{h}</b> is not allowed to use Outreach Studio yet.</div>
<div class="panel">Ask an approver to run: <code>uv run outreach user-add {h}</code>
<p><a href="/login">← Back to sign in</a></p></div>"""
    return _page(app, "Not allowed — Outreach Studio", body)


def render_message(app: DashboardApp | None, viewer: Viewer | None, message: str) -> str:
    body = f'<div class="banner">{html.escape(message)}</div><p><a href="/">← Back</a></p>'
    return _page(app, "Outreach Studio", body, viewer)


def _human_size(n: int) -> str:
    return f"{n / (1024 * 1024):.1f} MB" if n >= 1024 * 1024 else f"{max(1, round(n / 1024))} KB"


def _source_href(slug: str, name: str) -> str:
    return f"/c/{slug}/source/{urllib.parse.quote(name)}"


def _video_href(slug: str, name: str) -> str:
    return f"/c/{slug}/video/{urllib.parse.quote(name)}"


def _video_panel(app: DashboardApp, campaign: Campaign, locked: bool, kept: dict[str, str]) -> str:
    """Video / cartoon episode card settings & assets (.srt/.vtt subtitles, .mp4/.webm clips, thumbnail)."""
    open_ = bool(_pending(campaign))
    has_video = bool(
        campaign.video_url
        or campaign.video_title
        or campaign.video_series_url
        or campaign.video_thumbnail
        or campaign.video_assets
    )
    if not open_ and not has_video:
        return ""
    dis, ro = (" disabled", " readonly") if locked or not open_ else ("", "")
    vurl = kept.get("video_url", campaign.video_url or "")
    vtitle = kept.get("video_title", campaign.video_title)
    vseries = kept.get("video_series_url", campaign.video_series_url)
    vthumb = kept.get("video_thumbnail", campaign.video_thumbnail or "")

    thumb_opts = ['<option value="">(None)</option>']
    for m in campaign.images:
        sel = " selected" if m.name == vthumb else ""
        thumb_opts.append(f'<option value="{html.escape(m.name)}"{sel}>{html.escape(m.name)}</option>')

    vid = youtube_video_id(vurl)
    embed_note = (
        f'<div class="muted" style="margin-top:4px;">Galaxy Hub YouTube nocookie embed: '
        f"<code>{html.escape(youtube_nocookie_embed_url(vid))}</code></div>"
        if vid
        else ""
    )

    asset_rows = []
    for a in campaign.video_assets:
        href = _video_href(campaign.slug, a.name)
        rm = (
            f' <button type="submit" name="action" value="rmvid:{html.escape(a.name)}" class="small btn-bad"{dis}'
            f' data-confirm="Remove video asset {html.escape(a.name)}?">Remove</button>'
            if open_
            else ""
        )
        asset_rows.append(
            f'<li><a href="{href}" download>{html.escape(a.name)}</a> '
            f'<span class="muted">{a.kind} · {_human_size(a.size)}</span>{rm}</li>'
        )
    assets_html = f'<div class="files-sub sources"><b>Video &amp; subtitle assets</b><ul>{"".join(asset_rows)}</ul></div>' if asset_rows else ""

    save_btn = (
        f'<div class="row"><button type="submit" name="action" value="save" class="small"{dis}>Save video settings</button> '
        '<span class="muted">Upload thumbnails (PNG/JPEG/GIF), subtitles (.srt/.vtt) or short .mp4 clips in <a href="#files">Files</a> below.</span></div>'
        if open_
        else ""
    )

    return f"""<div class="panel" id="video"><b>Video / Cartoon Card</b>
    <span class="muted">Optional YouTube / video URL, thumbnail, subtitles (.srt) or short .mp4 clip. Renders a responsive
    <code>youtube-nocookie.com</code> embed on Galaxy Hub and links the video across social drafts.</span>
    <div class="notif-grid" style="margin-top:10px;">
      <div><label class="muted field-hint">Video / YouTube URL</label>
        <input type="text" name="video_url" value="{html.escape(vurl)}" placeholder="https://youtu.be/... or /this-galactic-life/"{ro}>
        <input type="hidden" name="video_url_orig" value="{_content_hash(campaign.video_url or '')}">{embed_note}</div>
      <div><label class="muted field-hint">Episode / video title (caption)</label>
        <input type="text" name="video_title" value="{html.escape(vtitle)}" placeholder="e.g. This Galactic Life Ep. 1: Sam &amp; Bam"{ro}>
        <input type="hidden" name="video_title_orig" value="{_content_hash(campaign.video_title)}"></div>
      <div><label class="muted field-hint">Series link (e.g. <code>/this-galactic-life/</code>)</label>
        <input type="text" name="video_series_url" value="{html.escape(vseries)}" placeholder="/this-galactic-life/"{ro}>
        <input type="hidden" name="video_series_url_orig" value="{_content_hash(campaign.video_series_url)}"></div>
      <div><label class="muted field-hint">Thumbnail image (from Files)</label>
        <select name="video_thumbnail"{dis}>{"".join(thumb_opts)}</select>
        <input type="hidden" name="video_thumbnail_orig" value="{_content_hash(campaign.video_thumbnail or '')}"></div>
    </div>
    {save_btn}{assets_html}</div>"""


def _source_rows(app: DashboardApp, campaign: Campaign, removable: bool, dis: str) -> str:
    """Each document or web page the AI reads: its download, facts, and a preview of its text."""
    folder = sources_dir(campaign.slug, app.campaigns_dir)
    kinds = {"application/pdf": "PDF", DOCX_TYPE: "Word", "text/plain": "text", "text/html": "web page"}
    rows = []
    for src in campaign.sources:
        if src.kind == "url":
            link = (
                f'<a href="{html.escape(src.label)}" target="_blank" rel="noopener noreferrer">'
                f"{html.escape(src.title or src.label)}</a>"
            )
        else:
            link = f'<a href="{_source_href(campaign.slug, src.file)}" download>{html.escape(src.label)}</a>'
        facts = [kinds.get(src.content_type, "file")]
        if src.pages:
            facts.append(f"{src.pages} pages")
        if src.file:
            facts.append(_human_size(src.size))
        if src.kind == "url" and src.file:
            facts.append(f'<a href="{_source_href(campaign.slug, src.file)}" download>saved copy</a>')
        if src.text_file:
            facts.append(f'<a href="{_source_href(campaign.slug, src.text_file)}" target="_blank">{src.chars:,} characters</a>')
        if src.scanned:
            preview = '<div class="muted">Scanned PDF with no text layer: Gemini reads its pages directly.</div>'
        else:
            path = folder / src.text_file if src.text_file else None
            text = path.read_text(encoding="utf-8")[: SOURCE_PREVIEW_CHARS + 1] if path and path.is_file() else ""
            more = (
                f'\n\n… the rest is in the <a href="{_source_href(campaign.slug, src.text_file)}" target="_blank">full text</a>'
                if len(text) > SOURCE_PREVIEW_CHARS
                else ""
            )
            preview = (
                f"<details><summary>Text the AI reads</summary><pre>{html.escape(text[:SOURCE_PREVIEW_CHARS])}{more}</pre>"
                "</details>"
                if text
                else '<div class="muted">The text file is missing.</div>'
            )
        remove = (
            f' <button type="submit" name="action" value="rmsrc:{html.escape(source_key(src))}" class="small btn-bad"{dis}'
            f' data-confirm="Remove {html.escape(src.label)}? The AI stops reading it.">Remove</button>'
            if removable
            else ""
        )
        # Only a PDF or Word file carries its images; a page's are fetched from the page itself
        grab = (
            f' <button type="submit" name="action" value="find-images:source:{html.escape(source_key(src))}"'
            f' class="small"{dis} formnovalidate>Import images</button>'
            if removable and src.file and src.content_type in ("application/pdf", DOCX_TYPE)
            else ""
        )
        rows.append(f'<li>{link} <span class="muted">{" · ".join(facts)}</span>{remove}{grab}{preview}</li>')
    return "".join(rows)


def _channel_label(app: DashboardApp, item: CampaignItem) -> str:
    acc = app.cfg.accounts.get(item.account_id)
    return f"{acc.network} · {acc.group}" if acc and acc.group else item.account_name


def _image_cell(app: DashboardApp, campaign: Campaign, m: MediaItem, dis: str, ro: str, kept: dict[str, str]) -> str:
    """One image in Files: preview, alt text, and a button per channel that puts it on or takes it off."""
    key, src = html.escape(m.name), html.escape(_image_url(campaign.slug, m.name))
    chips = []
    for item in campaign.items.values():
        if not item.enabled:
            continue
        on, label, title = m.name in item.images, html.escape(_channel_label(app, item)), html.escape(item.account_name)
        if item.published:
            if on:
                chips.append(f'<span class="use on" title="{title}: published">✓ {label}</span>')
            continue
        chips.append(
            f'<button type="submit" name="action" value="{"unuse" if on else "use"}:{html.escape(item.account_id)}:{key}"'
            f' class="use{" on" if on else ""}" aria-pressed="{"true" if on else "false"}"'
            f' title="{title}: click to {"take it off" if on else "put it on"}"{dis}>{"✓ " if on else ""}{label}</button>'
        )
    if any(m.name in i.images for i in campaign.items.values() if i.published):
        remove = '<span class="muted">In a published post, so it stays.</span>'
    else:
        remove = (
            f'<button type="submit" name="action" value="rmimg:{key}" class="small btn-bad"{dis}'
            f' data-confirm="Remove {key} from the campaign and every channel?">Remove</button>'
        )
    alt = kept.get(f"alt:{m.name}", m.alt_text)
    return f"""<div class="img"><a href="{src}" target="_blank" rel="noopener"><img src="{src}" alt="{html.escape(m.alt_text)}" loading="lazy"></a>
      <div class="muted">{key} · {_human_size(m.size)}</div>
      <textarea name="alt:{key}" rows="3"{ro} placeholder="Alt text: describe the image for screen readers">{html.escape(alt)}</textarea>
      <input type="hidden" name="altorig:{key}" value="{_content_hash(m.alt_text)}">
      <input type="hidden" name="altokorig:{key}" value="{'1' if m.alt_confirmed else '0'}">
      <label><input type="checkbox" name="altok:{key}"{' checked' if m.alt_confirmed else ''}{dis}> Alt text checked</label>
      <div class="uses">{"".join(chips)}</div>
      {remove}</div>"""


def _import_picker(origin: Origin, dis: str) -> str:
    """The images an origin offers, each with a tick box. A Hub post is Galaxy's own, so its images start ticked;
    anything from outside starts unticked and needs the republish box before Import does anything."""
    cells = []
    for c in origin.candidates:
        over = 0 < MAX_IMAGE_BYTES < c.size
        key = html.escape(c.key)
        # No thumbnail: the page's img-src is 'self', and these are not on this server yet. A link instead,
        # so nothing is fetched until someone asks for it.
        shot = (
            f'<a href="{html.escape(c.preview)}" target="_blank" rel="noopener noreferrer">Open it in a new tab</a>'
            if c.preview
            else '<span class="muted">Inside the document: no preview until it is imported.</span>'
        )
        facts = " · ".join(f for f in (c.detail, "too large to post" if over else "") if f)
        cells.append(
            f'<div class="img"><div class="muted">{html.escape(c.name)}'
            f'{" · " + html.escape(facts) if facts else ""}</div>'
            f"<div>{shot}</div>"
            + (f'<div class="muted">Alt text: {html.escape(c.alt)}</div>' if c.alt else "")
            + f'<label><input type="checkbox" name="pick" value="{key}"'
            + ("" if origin.external or over else " checked")
            + f'{" disabled" if over else dis}> Import this one</label></div>'
        )
    warn = ""
    if origin.external:
        warn = (
            '<div class="banner">These images come from outside the Galaxy Project. Importing them publishes them '
            "in a Galaxy Hub pull request and on the social accounts, so check first that whoever made them allows "
            "that, and credit them in the post.</div>"
            '<label><input type="checkbox" name="import_ok" value="1"' + dis + "> "
            "These images may be republished by the Galaxy Project.</label>"
        )
    return f"""<div class="files-sub" id="import"><b>Images from {html.escape(origin.label)}</b>
    <span class="muted">Nothing is in the campaign yet. Tick the ones to bring in; alt text comes with them where
    their origin wrote some, and the AI drafts the rest.</span>
    {warn}<div class="grid">{"".join(cells)}</div>
    <input type="hidden" name="import_ref" value="{html.escape(origin.ref)}">
    <div class="row"><button type="submit" name="action" value="import-images" class="small btn-go"{dis}>Import
      picked images</button>
      <button type="submit" name="action" value="save" class="small"{dis} formnovalidate>Cancel</button></div></div>"""


def _files_panel(
    app: DashboardApp, campaign: Campaign, locked: bool, kept: dict[str, str], importing: Origin | None = None
) -> str:
    """Everything the team adds to a campaign: images for the posts, and documents and web pages the AI reads."""
    open_ = bool(_pending(campaign))
    dis, ro = (" disabled", " readonly") if locked else ("", "")
    upload = ""
    if open_:
        upload = f"""<div class="files-in">
    <input type="file" name="file:files" multiple aria-label="Add files" accept="{FILE_ACCEPT}"{dis}>
    <textarea name="source_urls" rows="2"{ro} aria-label="Web pages for the AI to read"
      placeholder="Web pages for the AI to read, one link per line">{html.escape(kept.get("source_urls", ""))}</textarea>
    <div class="row"><button type="submit" name="action" value="save" class="small"{dis}>Add</button>
      <span class="muted">Images: PNG, JPEG or GIF, up to {MAX_IMAGE_BYTES // (1024 * 1024)} MB each and
      {MAX_CAMPAIGN_IMAGES} in all. Documents: PDF, Word (.docx), text or Markdown, up to
      {MAX_SOURCE_BYTES // (1024 * 1024)} MB each; {MAX_SOURCE_FILES} documents and {MAX_SOURCE_LINKS} web pages in
      all.</span></div>
    <div class="row"><input type="text" name="import_find" value="{html.escape(kept.get("import_find", ""))}"
      placeholder="Or bring in images already published: a Galaxy Hub news address or post folder, a web page, or one image"
      aria-label="Import images from"{ro}>
      <button type="submit" name="action" value="find-images" class="small"{dis} formnovalidate>Find images</button>
      </div>
    <div class="row"><span class="muted">A merged Hub news post is read from the local checkout and keeps the alt
      text the post gave it. Anything else is shown first and imported only after you confirm it may be
      republished.</span></div></div>"""
    if not upload and not campaign.images and not campaign.sources:
        return ""
    picker = _import_picker(importing, dis) if importing else ""
    images = ""
    if campaign.images:
        cells = "".join(_image_cell(app, campaign, m, dis, ro, kept) for m in campaign.images)
        images = f"""<div class="files-sub"><b>Images</b> <span class="muted">{len(campaign.images)} /
      {MAX_CAMPAIGN_IMAGES}. Click a channel under an image to put it on that channel or take it off, or ask the AI in
      the chat. Alt text is shared by every channel.</span><div class="grid">{cells}</div></div>"""
    docs = ""
    if campaign.sources:
        docs = f"""<div class="files-sub sources"><b>Documents and web pages</b> <span class="muted">The AI reads these
      for every draft and chat turn. They are never published.</span>
      <ul>{_source_rows(app, campaign, open_, dis)}</ul></div>"""
    return f"""<div class="panel" id="files"><b>Files</b> <span class="muted">Images for the posts, plus documents and web
    pages the AI reads for the details. Say in the chat which image goes where, or click its channels.</span>
    {upload}{picker}{images}{docs}</div>"""


def _author_picker(authors: str, readonly: bool = False) -> str:
    """The Hub authors field: comma-separated contributor IDs, which the page script turns into chips plus a searchable
    dropdown of everyone in the local Hub checkout's CONTRIBUTORS.yaml and ORGANISATIONS.yaml. Stays a plain text field
    without a checkout or without JavaScript."""
    field = (
        f'<input type="text" name="authors" value="{html.escape(authors)}" aria-label="Galaxy Hub authors"'
        f'{" readonly" if readonly else ""}>'
    )
    known = hub_authors()
    if not known:
        return field
    data = json.dumps([[i, n, int(org)] for i, n, org in known], separators=(",", ":")).replace("<", "\\u003c")
    return f'<div class="author-picker">{field}<script type="application/json">{data}</script></div>'


def _channel_grid(cfg: StudioConfig, picked: set[str] | None) -> str:
    """New-campaign channel checkboxes as a grid: who posts (rows) by where (columns)."""
    accounts = [a for a in cfg.accounts.values() if a.enabled]
    groups = list(dict.fromkeys(a.group or a.name for a in accounts))
    networks = list(dict.fromkeys(a.network for a in accounts))
    cells = {(a.group or a.name, a.network): a for a in accounts}
    rows = []
    for group in groups:
        tds = []
        for network in networks:
            a = cells.get((group, network))
            if a is None:
                tds.append("<td></td>")
                continue
            checked = " checked" if (a.preselect if picked is None else a.id in picked) else ""
            tds.append(
                f'<td><label title="{html.escape(a.name)}" data-net="{html.escape(network)}">'
                f'<input type="checkbox" name="accounts" '
                f'value="{html.escape(a.id)}" aria-label="{html.escape(a.name)}"{checked}></label></td>'
            )
        rows.append(f'<tr><th scope="row">{html.escape(group)}</th>{"".join(tds)}</tr>')
    head = "".join(f'<th scope="col">{html.escape(n)}</th>' for n in networks)
    note = (
        '<p class="muted">Bluesky, Mastodon, Matrix and the organization LinkedIn pages post through one shared pull request '
        "to usegalaxy-eu/galaxy-social, a post file each. Hover a box for the exact account.</p>"
        if any(a.platform == "galaxy_social" for a in accounts)
        else ""
    )
    return (
        f'<div class="channel-grid"><table><thead><tr><th></th>{head}</tr></thead>'
        f'<tbody>{"".join(rows)}</tbody></table></div>{note}'
    )


def render_index(
    app: DashboardApp,
    viewer: Viewer,
    error: str | None = None,
    form: FormData | None = None,
    archived: bool = False,
    messages: list[tuple[str, str]] | None = None,
) -> str:
    err = f'<div class="banner">{html.escape(error)}</div>' if error else ""
    channels = _channel_grid(app.cfg, set(form.getlist("accounts")) if form else None)
    prompt = form.get("prompt") if form else ""
    url = form.get("url") if form else ""
    video_url = form.get("video_url") if form else ""
    video_title = form.get("video_title") if form else ""
    video_series_url = form.get("video_series_url") if form else ""
    source_urls = form.get("source_urls") if form else ""
    import_hub = bool(form.get("import_hub_images")) if form else False
    hub_id = {a[0].lower(): a[0] for a in hub_authors()}.get(viewer.user.lower(), viewer.user)
    authors = form.get("authors") if form else hub_id  # GitHub logins ignore case, Hub IDs do not

    campaigns = list_campaigns(app.campaigns_dir, include_archived=archived)
    if archived:
        campaigns = [c for c in campaigns if c.archived]
    rows = []
    for c in campaigns:
        state = campaign_state(c)
        rows.append(
            f'<tr><td class="muted">{html.escape(_fmt_time(c.created_at))}</td>'
            f'<td><a href="/c/{html.escape(c.slug)}">{html.escape(_title(c))}</a></td>'
            f'<td class="muted">{html.escape(c.created_by or "cli")}</td>'
            f'<td><span class="badge b-{state}">{state.upper()}</span></td></tr>'
        )
    table = (
        '<table class="list"><tr><th>Created (UTC)</th><th>Prompt</th><th>By</th><th>Status</th></tr>'
        + "".join(rows)
        + "</table>"
        if rows
        else f'<p class="muted">{"No archived campaigns." if archived else "No campaigns yet."}</p>'
    )
    toggle = (
        '<a href="/">Show active campaigns</a>' if archived else '<a href="/?archived=1">Show archived</a>'
    )
    new_form = (
        ""
        if archived
        else f"""<div class="panel">
  <h2>New campaign</h2>
  <form method="POST" action="/new" enctype="multipart/form-data">
    <input type="hidden" name="csrf" value="{html.escape(viewer.csrf)}">
    <textarea name="prompt" rows="5" required placeholder="What should we announce? Paste the key facts, links, people to credit…">{html.escape(prompt)}</textarea>
    <p><input type="url" name="url" placeholder="Link to put in the posts (optional)" value="{html.escape(url)}"></p>
    <label class="field"><input type="checkbox" name="import_hub_images" value="1"{" checked" if import_hub else ""}>
      Import images from any Galaxy Hub news post named above <span class="muted">— read from the local Hub
      checkout, with the alt text the post wrote. They land in Files, on no channel, before the drafts are
      written, so the prompt can say where they go.</span></label>
    <div class="field sources-in"><span class="muted field-hint">Files (optional): images for the posts, and documents
      and web pages the AI reads for the details, e.g. a conference program. Your prompt says what to write about and
      which image goes where; images it doesn't mention wait in Files. Documents are never published.</span>
      <input type="file" name="file:files" multiple aria-label="Files" accept="{FILE_ACCEPT}">
      <span class="muted">Images: PNG, JPEG or GIF, up to {MAX_IMAGE_BYTES // (1024 * 1024)} MB each. Documents: PDF,
        Word (.docx), text or Markdown; up to {MAX_SOURCE_FILES} files, {MAX_SOURCE_BYTES // (1024 * 1024)} MB each.</span>
      <textarea name="source_urls" rows="2" aria-label="Web pages for the AI to read"
        placeholder="Web pages to read, one link per line (up to {MAX_SOURCE_LINKS})">{html.escape(source_urls)}</textarea></div>
    <details class="field"{' open' if (video_url or video_title or video_series_url) else ''}>
      <summary class="muted" style="cursor:pointer;"><b>Video / Cartoon episode (optional)</b> — YouTube nocookie embed, series link, .srt subtitles, or .mp4 clip</summary>
      <div class="notif-grid" style="margin-top:8px;">
        <input type="text" name="video_url" placeholder="YouTube or video URL (e.g. https://youtu.be/...)" value="{html.escape(video_url)}">
        <input type="text" name="video_title" placeholder="Video / episode caption (optional)" value="{html.escape(video_title)}">
        <input type="text" name="video_series_url" placeholder="Series page (optional, e.g. /this-galactic-life/)" value="{html.escape(video_series_url)}">
      </div>
      <div class="muted" style="margin-top:4px;">Drop thumbnail images, <code>.srt</code>/<code>.vtt</code> subtitles, or short <code>.mp4</code> clips into the Files selector above.</div>
    </details>
    <div class="field"><span class="muted field-hint">Galaxy Hub authors: people and organisations from the Hub's
      CONTRIBUTORS.yaml and ORGANISATIONS.yaml (contributor IDs, usually GitHub handles)</span>
      {_author_picker(authors)}</div>
    {channels}
    <p><button type="submit" class="btn-ai" data-sending="Starting…">Generate drafts</button>
       <span class="muted">The AI writes the news page and every post in the background (a few minutes).</span></p>
  </form>
</div>"""
    )
    body = f"""<header class="page-header"><h1>Outreach Studio</h1>
  <p>Draft Galaxy Hub news and social posts with AI, edit them together, and publish everywhere on approval.</p>
  <p class="muted">{_ai_note()}</p></header>
{_messages_html(messages)}{err}
{new_form}
<div class="panel"><h2>{"Archived campaigns" if archived else "Campaigns"}</h2>
{table}<p class="muted">{toggle}</p></div>"""
    return _page(app, "Outreach Studio", body, viewer)


_HUB_VIDEO_PREVIEW_RE = re.compile(r"<!-- outreach-video-start -->(.*?)<!-- outreach-video-end -->", flags=re.S)


def _render_hub_video_card(campaign: Campaign | None, slug: str, content: str) -> str:
    """Safe preview card for an embedded video inside the Hub preview (keeps CSP default-src 'none' strict)."""
    vurl = campaign.video_url if campaign else None
    vtitle = (campaign.video_title if campaign else "") or "Campaign video"
    vseries = campaign.video_series_url if campaign else ""
    vthumb = campaign.video_thumbnail if campaign else None
    m_iframe = re.search(r"https://www\.youtube-nocookie\.com/embed/([A-Za-z0-9_-]{6,20})", content)
    vid = m_iframe.group(1) if m_iframe else youtube_video_id(vurl)
    if not vid and not vurl and not (campaign and campaign.video_assets):
        return ""
    thumb_html = (
        f'<img src="{html.escape(_image_url(slug, vthumb))}" alt="{html.escape(vtitle)}">'
        if vthumb and MEDIA_NAME_RE.fullmatch(vthumb)
        else ""
    )
    if vid:
        embed = youtube_nocookie_embed_url(vid)
        watch = vurl or f"https://youtu.be/{vid}"
        line = (
            f'<b>▶ {html.escape(vtitle)}</b><div class="muted">YouTube nocookie embed: '
            f'<code>{html.escape(embed)}</code> · <a href="{html.escape(watch)}" target="_blank" rel="noopener noreferrer">Open video ↗</a></div>'
        )
    elif vurl:
        line = f'<b>▶ <a href="{html.escape(vurl)}" target="_blank" rel="noopener noreferrer">{html.escape(vtitle)} ↗</a></b>'
    else:
        clips = ", ".join(a.name for a in (campaign.video_assets if campaign else []) if a.kind == "clip")
        line = f"<b>▶ Native video clip:</b> <code>{html.escape(clips)}</code>"
    series_html = (
        f'<div class="muted" style="margin-top:4px;">Series link: <a href="{html.escape(vseries)}" target="_blank" rel="noopener noreferrer">{html.escape(vseries)}</a></div>'
        if vseries
        else ""
    )
    return f'<div class="video-preview-card">{thumb_html}{line}{series_html}</div>'


def _render_hub_preview(content: str, slug: str, campaign: Campaign | None = None) -> str:
    meta, body = _split_frontmatter(content)
    token_marker = "OUTREACHVIDEOCARDPLACEHOLDER99281"
    has_marker = bool(_HUB_VIDEO_PREVIEW_RE.search(body))
    clean_body = _HUB_VIDEO_PREVIEW_RE.sub(f"\n\n{token_marker}\n\n", body) if has_marker else body
    env: dict[str, Any] = {}
    tokens = _md.parse(clean_body, env)
    for tok in tokens:
        for child in tok.children or []:
            if child.type != "image":
                continue
            src = str(child.attrGet("src") or "")
            name = src[2:] if src.startswith("./") else src
            if MEDIA_NAME_RE.fullmatch(name):
                child.attrSet("src", _image_url(slug, name))
    rendered = _md.renderer.render(tokens, _md.options, env)
    if has_marker:
        card_html = _render_hub_video_card(campaign, slug, content)
        rendered = rendered.replace(f"<p>{token_marker}</p>", card_html).replace(token_marker, card_html)
    raw_tags = meta.get("tags") or []
    tags = "".join(f"<span>{html.escape(str(t))}</span>" for t in (raw_tags if isinstance(raw_tags, list) else [raw_tags]))
    return (
        f'<article class="hub"><h1>{html.escape(str(meta.get("title", "")))}</h1>'
        f'<p class="tease">{html.escape(str(meta.get("tease", "")))}</p>'
        f'<div class="tags">{tags}</div>{rendered}</article>'
    )


def _render_preview(campaign: Campaign, item: CampaignItem) -> str:
    if item.platform == "galaxy_hub":
        return _render_hub_preview(item.content, campaign.slug, campaign=campaign)
    thumbs = "".join(
        f'<img src="{html.escape(_image_url(campaign.slug, m.name))}" alt="{html.escape(m.alt_text)}">'
        for name in item.images
        for m in ([campaign.image(name)] if campaign.image(name) else [])
    )
    return f'<div class="social">{_linkify(item.content)}</div>' + (f'<div class="thumbs">{thumbs}</div>' if thumbs else "")


def _card_images(campaign: Campaign, item: CampaignItem) -> str:
    """Which images a channel shows; they are added and removed in Files."""
    if not campaign.images:
        return ""
    names = ", ".join(item.images)
    if not item.images:
        text = "No images."
    elif item.platform == "galaxy_hub":
        text = f"Images: {html.escape(names)}. Each shows where its <code>![alt](file)</code> line is; move the line to move it."
    else:
        text = f"Images: {html.escape(names)}."
    change = "" if item.published else ' <a href="#files">Add or remove images in Files</a>.'
    return f'<div class="muted card-images">{text}{change}</div>'


def _style_notes(content: str, limit: int = 12) -> str:
    """The author's style linter on the saved draft. Advisory: shown on the card, never blocks approval."""
    problems = style.lint(content)
    if not problems:
        return ""
    rows = "".join(f"<li>{html.escape(p)}</li>" for p in problems[:limit])
    if len(problems) > limit:
        rows += f"<li>…and {len(problems) - limit} more</li>"
    return (
        f'<details class="style-notes"><summary>Style check: {len(problems)} '
        f'issue{"s" if len(problems) != 1 else ""} against your writing rules</summary>'
        f'<ul class="checklist">{rows}</ul></details>'
    )


def _render_notification_card(
    app: DashboardApp,
    campaign: Campaign,
    item: CampaignItem,
    viewer: Viewer,
    busy: bool,
    kept: dict[str, str],
) -> str:
    aid = html.escape(item.account_id)
    acc = app.cfg.accounts.get(item.account_id)
    saved_data = _notification_dict(item.content)
    shown_raw = kept.get(f"content:{item.account_id}", item.content)
    shown = _notification_dict(shown_raw)
    unsaved = (
        '<div class="warnbox">Not saved: your edits from the last submit (the preview shows the saved version).</div>'
        if f"content:{item.account_id}" in kept
        else ""
    )

    subj_len = len(saved_data["subject"])
    msg_len = len(saved_data["message"])
    over = subj_len > SUBJECT_MAX_LENGTH or msg_len > MESSAGE_MAX_LENGTH

    if item.published:
        badge = '<span class="badge b-published">PUBLISHED</span>'
    elif item.publish_error:
        badge = '<span class="badge b-failed">FAILED</span>'
    else:
        badge = '<span class="badge b-draft">DRAFT</span>'

    link_html = (
        f'<p style="margin:4px 0;"><a href="{html.escape(item.publish_url)}" target="_blank" rel="noopener noreferrer">'
        f"Open Galaxy notifications admin ↗</a></p>"
        if item.publish_url
        else ""
    )
    failure = (
        f'<p style="margin:4px 0;color:var(--bad);">⚠ {html.escape(item.publish_error)}</p>'
        if item.publish_error and not item.published
        else ""
    )
    style_notes = "" if item.published else _style_notes(item.content)

    # Banner preview from saved draft
    msg_rendered = _md.render(saved_data["message"]) if saved_data["message"] else '<p class="muted">(empty message)</p>'
    btns = "".join(
        f'<a class="bcast-btn" href="{html.escape(a["link"])}" target="_blank" rel="noopener noreferrer">'
        f'{html.escape(a["action_name"] or a["link"])}</a>'
        for a in saved_data["action_links"]
        if a.get("action_name") or a.get("link")
    )
    variant_cls = f"v-{saved_data['variant']}" if saved_data["variant"] in VARIANTS else "v-info"
    try:
        json_payload = export_broadcast_json(item.content)
        curl_payload = export_broadcast_curl(item.content, galaxy_url=galaxy_admin_settings(acc)[0])
    except ValueError:
        json_payload = item.content
        curl_payload = "# Fix JSON / notification fields first"

    preview_col = f"""<div class="preview">
      <div class="bcast-banner {variant_cls}">
        <div class="bcast-meta">
          <span><b>{html.escape(saved_data['variant'].upper())}</b> · <code>{html.escape(saved_data['source'])}</code></span>
          <span>Expires +{int(saved_data['expiration_hours'])}h</span>
        </div>
        <div class="bcast-subj">{html.escape(saved_data['subject'] or '(no subject)')}</div>
        <div class="bcast-msg">{msg_rendered}</div>
        {f'<div class="bcast-links">{btns}</div>' if btns else ''}
      </div>
      <div class="bcast-export">
        <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;">
          <b><code>/api/notifications/broadcast</code> JSON</b>
          <button type="button" class="small" data-copy="payload-{aid}">Copy JSON payload</button>
          <button type="button" class="small" data-copy="curl-{aid}">Copy curl</button>
        </div>
        <pre id="payload-{aid}">{html.escape(json_payload)}</pre>
        <details><summary class="muted" style="cursor:pointer;">Show curl command</summary>
          <pre id="curl-{aid}">{html.escape(curl_payload)}</pre></details>
      </div>
    </div>"""

    ro = " readonly" if busy or item.published else ""
    dis = " disabled" if busy or item.published else ""
    v_opts = "".join(
        f'<option value="{v}"{" selected" if shown["variant"] == v else ""}>{v}</option>'
        for v in VARIANTS
    )
    l1 = shown["action_links"][0] if len(shown["action_links"]) >= 1 else {"action_name": "", "link": ""}
    l2 = shown["action_links"][1] if len(shown["action_links"]) >= 2 else {"action_name": "", "link": ""}

    # Gated publish button on the card
    target_url, _ = galaxy_admin_settings(acc)
    has_creds = has_galaxy_admin_credentials(acc)
    probs = [] if item.published else item_problems(campaign, item.account_id)
    if item.published:
        pub_box = '<div class="muted" style="margin-top:10px;">Broadcast published.</div>'
    elif not viewer.can_publish:
        pub_box = (
            '<div style="margin-top:10px;"><button type="button" class="small btn-go" disabled>Publish broadcast</button> '
            '<span class="muted">Only approvers can publish Galaxy broadcasts (or copy the JSON payload).</span></div>'
        )
    elif not has_creds:
        pub_box = (
            '<div style="margin-top:10px;"><button type="button" class="small btn-go" disabled>Publish broadcast</button> '
            f'<span class="muted">Set <code>GALAXY_ADMIN_API_KEY</code> in <code>.env</code> to POST directly to '
            f'<code>{html.escape(target_url)}</code>, or copy the JSON / curl payload.</span></div>'
        )
    elif probs:
        pub_box = (
            '<div style="margin-top:10px;"><button type="button" class="small btn-go" disabled>Publish broadcast</button> '
            f'<span class="muted">Fix validation issues before broadcasting ({html.escape("; ".join(probs))}).</span></div>'
        )
    else:
        pub_box = (
            f'<div style="margin-top:10px;"><button type="submit" name="action" value="broadcast:{aid}" class="small btn-go"'
            f'{" disabled" if busy else ""} '
            f'data-confirm="Broadcast this notification to ALL users on {html.escape(target_url)} now?">'
            f"Publish broadcast to {html.escape(target_url)}</button> "
            '<span class="muted">Never auto-published by bulk Approve; sends immediately on click.</span></div>'
        )

    shown_subj_len = len(shown["subject"])
    return f"""<section class="card" id="{aid}">
  <div class="card-head">
    <div><span class="chip">{aid}</span> <span class="muted">{html.escape(item.platform)}</span><h3>{html.escape(item.account_name)}</h3></div>
    <div>{badge}<div class="count{' over' if over else ''}" id="cnt-{aid}">{msg_len} / {MESSAGE_MAX_LENGTH} chars</div></div>
  </div>
  {link_html}{failure}{style_notes}
  <div class="cols">
    {preview_col}
    <div>{unsaved}
      <div><label class="muted field-hint">Subject (max {SUBJECT_MAX_LENGTH} chars)</label>
        <input type="text" name="notif_subject:{aid}" value="{html.escape(shown['subject'])}"
          data-max="{SUBJECT_MAX_LENGTH}" data-counter="cnt-subj-{aid}"{ro}>
        <div class="count{' over' if shown_subj_len > SUBJECT_MAX_LENGTH else ''}" id="cnt-subj-{aid}">{shown_subj_len} / {SUBJECT_MAX_LENGTH} chars</div>
      </div>
      <div style="margin-top:6px;"><label class="muted field-hint">Message (Markdown, max {MESSAGE_MAX_LENGTH} chars)</label>
        <textarea name="notif_message:{aid}" rows="4" data-max="{MESSAGE_MAX_LENGTH}" data-kind="plain" data-counter="cnt-{aid}"{ro}>
{html.escape(shown['message'])}</textarea>
      </div>
      <div class="notif-grid">
        <div><label class="muted field-hint">Variant</label>
          <select name="notif_variant:{aid}"{dis}>{v_opts}</select></div>
        <div><label class="muted field-hint">Expiration (hours, default 48)</label>
          <input type="text" inputmode="numeric" name="notif_exp:{aid}" value="{html.escape(str(shown['expiration_hours']))}"{ro}></div>
      </div>
      <div style="margin-top:6px;"><label class="muted field-hint">Action link 1 (button label + URL)</label>
        <div class="notif-grid">
          <input type="text" name="notif_label1:{aid}" placeholder="Button label (e.g. Explore Galaxy Agents)" value="{html.escape(l1['action_name'])}"{ro}>
          <input type="text" name="notif_url1:{aid}" placeholder="https://galaxyproject.org/agents/" value="{html.escape(l1['link'])}"{ro}>
        </div>
      </div>
      <div style="margin-top:6px;"><label class="muted field-hint">Action link 2 (optional)</label>
        <div class="notif-grid">
          <input type="text" name="notif_label2:{aid}" placeholder="Second button label (optional)" value="{html.escape(l2['action_name'])}"{ro}>
          <input type="text" name="notif_url2:{aid}" placeholder="https://..." value="{html.escape(l2['link'])}"{ro}>
        </div>
      </div>
      <input type="hidden" name="orig:{aid}" value="{_content_hash(item.content)}">
      {pub_box}
    </div>
  </div>
</section>"""


def _render_card(
    app: DashboardApp, campaign: Campaign, item: CampaignItem, viewer: Viewer, busy: bool, kept: dict[str, str]
) -> str:
    if item.platform == "galaxy_notification":
        return _render_notification_card(app, campaign, item, viewer, busy, kept)
    aid = html.escape(item.account_id)
    text = kept.get(f"content:{item.account_id}", item.content)
    unsaved = (
        '<div class="warnbox">Not saved: your text from the last submit (the preview shows the saved version).</div>'
        if f"content:{item.account_id}" in kept
        else ""
    )
    n = item_length(item)
    is_hub = item.platform == "galaxy_hub"
    kind = "hub" if is_hub else ("x" if item.platform == "twitter" else "plain")
    over = not is_hub and n > item.max_length
    count = f"{n} chars" if is_hub else f"{n} / {item.max_length} chars"
    if item.published:
        badge = '<span class="badge b-published">PUBLISHED</span>'
    elif item.publish_error:
        badge = '<span class="badge b-failed">FAILED</span>'
    else:
        badge = '<span class="badge b-draft">DRAFT</span>'
    link = (
        f'<p style="margin:4px 0;"><a href="{html.escape(item.publish_url)}" target="_blank" rel="noopener noreferrer">'
        f"View live post / PR ↗</a></p>"
        if item.publish_url
        else ""
    )
    failure = ""
    if item.publish_error and not item.published:
        if viewer.can_publish:
            retry = (
                f'<button type="submit" name="action" value="retry:{aid}" class="small btn-go"{" disabled" if busy else ""}'
                f' data-confirm="Retry publishing {html.escape(item.account_name)} now?">Retry</button>'
            )
        else:
            retry = '<span class="muted">An approver can retry this channel.</span>'
        failure = f'<p style="margin:4px 0;color:var(--bad);">⚠ {html.escape(item.publish_error)} {retry}</p>'
    rows = 30 if is_hub else 12
    ro = " readonly" if busy or item.published else ""
    style_notes = "" if item.published else _style_notes(item.content)
    return f"""<section class="card" id="{aid}">
  <div class="card-head">
    <div><span class="chip">{aid}</span> <span class="muted">{html.escape(item.platform)}</span><h3>{html.escape(item.account_name)}</h3></div>
    <div>{badge}<div class="count{' over' if over else ''}" id="cnt-{aid}">{count}</div></div>
  </div>
  {link}{failure}{style_notes}
  <div class="cols">
    <div class="preview">{_render_preview(campaign, item)}</div>
    <div>{unsaved}{"" if unsaved else _empty_draft_note(app, campaign, item)}
      <textarea name="content:{aid}" rows="{rows}" data-max="{item.max_length}" data-kind="{kind}" data-counter="cnt-{aid}"{ro}>
{html.escape(text)}</textarea>
      <input type="hidden" name="orig:{aid}" value="{_content_hash(item.content)}">
      {_card_images(campaign, item)}
    </div>
  </div>
</section>"""


def _empty_draft_note(app: DashboardApp, campaign: Campaign, item: CampaignItem) -> str:
    """What an empty channel card says instead of looking like a finished draft with no text: the AI is still
    writing it, or drafting failed and why. Never inside the textarea: the text box keeps exactly the saved draft,
    so none of this can be saved or published as a post (an empty draft is refused at approval)."""
    if item.published or item.content.strip():
        return ""
    if campaign.busy:
        return (
            f'<div class="note draft-status" role="status">{_job_status(campaign.busy, app.job_elapsed(campaign))} '
            "The AI is writing this draft; the text appears here when it is done.</div>"
        )
    last = campaign.chat[-1] if campaign.chat else None
    why = (
        f" The last job failed: {html.escape(last.text.removeprefix('Error:').strip())}"
        if last is not None and last.role == "system" and last.text.startswith("Error:")
        else ""
    )
    return (
        f'<div class="warnbox draft-status" role="status"><b>No draft text.</b>{why} Ask the AI in the chat to '
        "write it, or type it here.</div>"
    )


def _job_status(label: str, elapsed: float | None) -> str:
    """Spinner, job label and a running timer (ticked by the page script)."""
    timer = f' <span class="elapsed" data-elapsed="{round(elapsed)}">{_fmt_elapsed(elapsed)}</span>' if elapsed is not None else ""
    return f'<span class="spin" aria-hidden="true"></span> <b>{html.escape(label)}</b>{timer}'


def _fmt_elapsed(seconds: float) -> str:
    s = max(0, int(seconds))
    return f"{s // 60}:{s % 60:02d}"


def _render_chat(campaign: Campaign, busy: bool, draft: str = "", elapsed: float | None = None) -> str:
    names = {k: i.account_name for k, i in campaign.items.items()}
    msgs = []
    for m in campaign.chat:
        cls = f"msg msg-{m.role}"
        if m.role == "system" and m.text.startswith("Error"):
            cls += " msg-error"
        changed = (
            f'<div class="muted">Updated: {html.escape(", ".join(names.get(c, c) for c in m.changed))}</div>'
            if m.changed
            else ""
        )
        msgs.append(
            f'<div class="{cls}"><div class="muted"><b>{html.escape(m.user)}</b> {html.escape(_fmt_time(m.at))}</div>'
            f'<div class="text">{html.escape(m.text)}</div>{changed}</div>'
        )
    if busy and campaign.busy:
        msgs.append(
            f'<div class="msg msg-assistant thinking" role="status"><div class="muted"><b>AI</b></div>'
            f'<div class="text">{_job_status(campaign.busy, elapsed)}</div></div>'
        )
    log = f'<div class="chat-log" id="chat-log">{"".join(msgs)}</div>' if msgs else ""
    if not _pending(campaign):
        box = '<p class="muted">Everything is published; nothing left for the AI to edit.</p>'
    else:
        box = f"""<div class="row">
      <textarea id="chat-input" name="chat_message" rows="3"{' readonly' if busy else ''}
        placeholder="Ask the AI to change any draft, e.g. “make the X post punchier and credit @bgruening” (Ctrl+Enter sends)">{html.escape(draft)}</textarea>
      <button type="submit" id="chat-send" name="action" value="chat" class="btn-ai" data-sending="Sending…"{' disabled' if busy else ''}>Send</button>
    </div>"""
    return f"""<div class="panel" id="chat"><b>AI chat</b>
  <span class="muted">One thread shared by everyone on this campaign. The AI sees all drafts, remembers the conversation
  and may update any draft.</span>
  <div class="muted" style="margin-top:4px;">{_ai_note()}</div>
  {log}{box}
</div>"""


def render_campaign(
    app: DashboardApp,
    campaign: Campaign,
    viewer: Viewer,
    messages: list[tuple[str, str]] | None = None,
    kept: dict[str, str] | None = None,
    importing: Origin | None = None,
) -> str:
    """`kept`: the user's refused edits (field name -> text), put back into the form instead of the saved text.
    `importing`: images an origin offers, for the picker in Files; none are in the campaign yet."""
    slug = html.escape(campaign.slug)
    state = campaign_state(campaign)
    kept = kept or {}
    busy = bool(campaign.busy)
    # With kept edits the form stays usable and the page must not auto-refresh them away
    locked = busy and not kept
    dis = " disabled" if locked else ""
    pending = _pending(campaign)

    elapsed = app.job_elapsed(campaign)
    top = _messages_html(messages)
    if locked:
        top += (
            f'<div class="note" role="status">{_job_status(campaign.busy or "", elapsed)} '
            f"Editing is paused until it finishes. This page updates by itself.</div>"
            f'<div id="job" hidden data-busy="{html.escape(campaign.busy or "")}" data-status="/c/{slug}/status"></div>'
        )
    elif busy:
        top += (
            f'<div class="note" role="status">{_job_status(campaign.busy or "", elapsed)} '
            f"Your edits below are not saved yet: save again once it finishes.</div>"
        )
    if campaign.archived:
        top += '<div class="warnbox">This campaign is archived (hidden from the campaign list).</div>'

    url_line = (
        f'<br><b>Link:</b> <a href="{html.escape(campaign.url)}" target="_blank" rel="noopener noreferrer">'
        f"{html.escape(campaign.url)}</a>"
        if campaign.url
        else ""
    )
    approved = (
        f" · approved by <b>{html.escape(campaign.approved_by)}</b> {html.escape(_fmt_time(campaign.approved_at))}"
        if campaign.approved_by
        else ""
    )

    authors_panel = ""
    has_hub = any(i.enabled and i.platform == "galaxy_hub" for i in campaign.items.values())
    if has_hub:
        # Campaigns made before the authors field (or by the CLI without --authors): show the article's own list
        authors = campaign.authors or _hub_authorship(campaign)
        authors_text = ", ".join(authors)
        warn = "".join(f'<div style="color:var(--warn);font-size:14px;">⚠ {html.escape(w)}</div>' for w in hub_author_problems(authors))
        hub_published = all(i.published for i in campaign.items.values() if i.platform == "galaxy_hub" and i.enabled)
        picker = _author_picker(kept.get("authors", authors_text), readonly=locked or hub_published)
        authors_panel = f"""<div class="panel"><b>Galaxy Hub authors</b>
    <span class="muted field-hint">People and organisations from the Hub's CONTRIBUTORS.yaml and ORGANISATIONS.yaml (contributor
    IDs, usually GitHub handles); written into the article's contributions.authorship</span>
    {picker}<input type="hidden" name="authors_orig" value="{_content_hash(authors_text)}">{warn}</div>"""

    cards = "".join(_render_card(app, campaign, i, viewer, locked, kept) for i in campaign.items.values() if i.enabled)

    buttons = []
    if pending and not busy and not any(i.content.strip() for i in pending):
        buttons.append(
            '<button type="submit" name="action" value="regenerate" class="btn-ai">Generate drafts again</button>'
        )
    if pending:
        buttons.append(f'<button type="submit" name="action" value="save"{dis}>Save edits</button>')
        non_bcast_pending = _pending(campaign, include_broadcast=False)
        problems = approval_problems(campaign, include_broadcast=not bool(non_bcast_pending))
        checklist = (
            '<ul class="checklist">' + "".join(f"<li>{html.escape(p)}</li>" for p in problems) + "</ul>"
            if problems
            else ""
        )
        if not viewer.can_publish:
            buttons.append('<span class="muted">Only approvers can publish.</span>')
        elif not non_bcast_pending:
            buttons.append(
                '<span class="muted">Use the gated Publish broadcast button on the Galaxy Broadcast card above (or copy JSON/curl).</span>'
            )
        elif problems:
            buttons.append('<button type="button" class="btn-go" disabled>Approve &amp; publish</button>')
        else:
            buttons.append(
                '<button type="submit" name="action" value="approve" class="btn-go" '
                'data-confirm="Publish every unpublished channel now? This posts publicly.">Approve &amp; publish</button>'
                '<span class="muted">Saves your edits first, then publishes. Published channels (and Galaxy broadcasts) are skipped.</span>'
            )
        buttons.append(checklist)
    archive = "unarchive" if campaign.archived else "archive"
    buttons.append(f'<button type="submit" name="action" value="{archive}"{dis}>{archive.capitalize()}</button>')

    history = "".join(
        f'<li><span class="muted">{html.escape(_fmt_time(e.at))}</span> <b>{html.escape(e.user)}</b> '
        f'{html.escape(e.action)} <span class="muted">{html.escape(e.detail[:300])}</span></li>'
        for e in reversed(campaign.history)
    )
    video_line = (
        f'<br><b>Video:</b> <a href="{html.escape(campaign.video_url)}" target="_blank" rel="noopener noreferrer">'
        f"{html.escape(campaign.video_url)}</a>"
        if campaign.video_url
        else ""
    )
    body = f"""<header class="page-header">
  <div class="meta-top"><span class="badge b-{state}">{state.upper()}</span> <span class="chip">{slug}</span>
  <span class="muted">created by <b>{html.escape(campaign.created_by or 'cli')}</b> {html.escape(_fmt_time(campaign.created_at))}{approved}</span></div>
  <h1>{html.escape(_heading(campaign))}</h1>
  <p><b>Prompt:</b> {html.escape(campaign.prompt)}{url_line}{video_line}</p>
</header>
{top}
<form method="POST" action="/c/{slug}" enctype="multipart/form-data" class="busy">
  <button type="submit" name="action" value="save" class="hidden-default" tabindex="-1" aria-hidden="true"{dis}></button>
  <input type="hidden" name="csrf" value="{html.escape(viewer.csrf)}">
  <input type="hidden" name="version" value="{campaign_version(campaign)}">
  {authors_panel}
  {_video_panel(app, campaign, locked, kept)}
  {_files_panel(app, campaign, locked, kept, importing)}
  {_render_chat(campaign, locked, kept.get("chat_message", ""), elapsed)}
  {cards}
  <div class="actions">{f'<div class="job-bar">{_job_status(campaign.busy or "", elapsed)}</div>' if busy else ""}{"".join(buttons)}</div>
</form>
<div class="panel"><b>History</b><ul class="history">{history}</ul></div>"""
    return _page(app, f"{_heading(campaign)[:60]} — Outreach Studio", body, viewer, refresh=locked)


# ---------------------------------------------------------------------------
# Jobs
# ---------------------------------------------------------------------------


def _chain(app: DashboardApp, steps: list[tuple[str, JobFn]]) -> JobFn:
    def run(campaign: Campaign) -> str | None:
        messages = []
        for n, (label, step) in enumerate(steps):
            if n:
                app.set_busy(campaign, label)
            msg = step(campaign)
            if msg:
                messages.append(msg)
        return "\n\n".join(messages) or None

    return run


def _fill_step(app: DashboardApp, accounts: list[AccountConfig], user: str) -> JobFn:
    def step(campaign: Campaign) -> str | None:
        fill_campaign(campaign, accounts, mock_llm=app.mock_llm, campaigns_dir=app.campaigns_dir)
        campaign.log("AI", "drafted", ", ".join(a.id for a in accounts))
        link = notify.slack_link(app.campaign_url(campaign.slug), _title(campaign))
        return f":memo: Drafts ready for review: {link} (started by {notify.slack_escape(user)})"

    return step


def _chat_step(app: DashboardApp, user: str, message: str) -> JobFn:
    def step(campaign: Campaign) -> None:
        reply = run_chat(campaign, app.cfg, user, message, mock_llm=app.mock_llm, campaigns_dir=app.campaigns_dir)
        apply_chat_reply(campaign, reply, user)

    return step


def _alt_step(app: DashboardApp, names: list[str]) -> JobFn:
    def step(campaign: Campaign) -> None:
        errors = draft_alt_texts(campaign, names, app.campaigns_dir, mock_llm=app.mock_llm)
        if errors:
            campaign.chat.append(
                ChatMessage(user="system", role="system", text="Could not draft alt text: " + "; ".join(errors))
            )

    return step


def _publish_summary(app: DashboardApp, campaign: Campaign, results: list[PublishResult], user: str, retry: bool) -> str:
    link = notify.slack_link(app.campaign_url(campaign.slug), _title(campaign))
    failed = [r for r in results if not r.success]
    icon = ":warning:" if failed else ":white_check_mark:"
    lines = [f"{icon} {notify.slack_escape(user)} {'retried' if retry else 'approved'} {link}"]
    for r in results:
        name = notify.slack_escape(r.account_name)
        if r.success:
            done = "PR opened" if r.platform in ("galaxy_hub", "galaxy_social") else "published"
            lines.append(
                f"• {name}: {done}"
                + (f" ({notify.slack_link(r.url, 'view')})" if r.url else "")
                + (f" ⚠ {notify.slack_escape(r.error[:300])}" if r.error else "")
            )
        else:
            lines.append(f"• {name}: FAILED: {notify.slack_escape((r.error or 'unknown error')[:300])}")
    if not results:
        lines.append("Nothing was left to publish.")
    if failed:
        lines.append("Approvers can retry failed channels on the campaign page.")
    return "\n".join(lines)


def _publish_step(app: DashboardApp, user: str, only: list[str] | None = None) -> JobFn:
    def step(campaign: Campaign) -> str:
        results = publish_campaign(
            campaign, app.cfg, approved_by=user, campaigns_dir=app.campaigns_dir, only=only
        )
        for r in results:
            status = "[green]ok[/green]" if r.success else f"[red]failed[/red] {escape(r.error or '')}"
            console.print(f"{escape(campaign.slug)} {r.account_id}: {status}")
        return _publish_summary(app, campaign, results, user, retry=only is not None)

    return step


# ---------------------------------------------------------------------------
# HTTP handler
# ---------------------------------------------------------------------------


def parse_form(body: bytes, content_type: str) -> FormData:
    form = FormData()
    if content_type.lower().startswith("multipart/form-data"):
        header = f"Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n".encode("latin-1", "replace")
        msg = email.parser.BytesParser(policy=email.policy.HTTP).parsebytes(header + body)
        if not msg.is_multipart():
            return form
        for part in msg.iter_parts():
            name = part.get_param("name", header="content-disposition")
            if not name:
                continue
            name = str(name)
            data = part.get_payload(decode=True) or b""
            if name.startswith("file:"):
                filename = part.get_filename() or ""
                try:
                    filename = filename.encode("utf-8", "surrogateescape").decode("utf-8", "replace")
                except UnicodeError:
                    filename = "upload"
                form.files.setdefault(name, []).append(Upload(filename=filename, data=data))
            else:
                text = data.decode("utf-8", errors="replace").replace("\r\n", "\n")
                form.fields.setdefault(name, []).append(text)
        return form
    raw = body.decode("utf-8", errors="replace")
    for key, values in urllib.parse.parse_qs(raw, keep_blank_values=True).items():
        form.fields[key] = [v.replace("\r\n", "\n") for v in values]
    return form


class DashboardHandler(BaseHTTPRequestHandler):
    server: DashboardServer
    server_version = "OutreachStudio"
    sys_version = ""

    @property
    def app(self) -> DashboardApp:
        return self.server.app

    def log_message(self, format: str, *args: object) -> None:
        return

    # -- plumbing ----------------------------------------------------------

    def _cookies(self) -> dict[str, str]:
        try:
            cookie = http.cookies.SimpleCookie(self.headers.get("Cookie", ""))
        except http.cookies.CookieError:
            return {}
        return {k: m.value for k, m in cookie.items()}

    def _viewer(self) -> Viewer | None:
        session = self.app.sessions.get(self._cookies().get(COOKIE_NAME))
        if not session:
            return None
        try:
            role = auth.get_role(session.user)  # re-read every request: removals/role changes apply at once
        except Exception as exc:
            console.print(f"[red]Cannot read users file:[/red] {escape(str(exc))}")
            return None
        if role is None:
            self.app.sessions.delete(session.token)
            return None
        return Viewer(session=session, role=role)

    def _cookie(self, name: str, value: str, max_age: int, path: str = "/") -> str:
        parts = [f"{name}={value}", f"Path={path}", "HttpOnly", "SameSite=Lax", f"Max-Age={max_age}"]
        if self.app.secure_cookies:
            parts.append("Secure")
        return "; ".join(parts)

    def _security_headers(self) -> None:
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'none'; img-src 'self' data:; style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
            "connect-src 'self'; font-src 'self'; "
            "form-action 'self'; frame-ancestors 'none'; base-uri 'none'",
        )

    def _send_html(self, body: str, status: int = 200, cookies: list[str] | None = None) -> None:
        data = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        for c in cookies or []:
            self.send_header("Set-Cookie", c)
        self._security_headers()
        self.end_headers()
        if not getattr(self, "_head_only", False):
            self.wfile.write(data)

    def _send_json(self, payload: dict[str, Any], status: int = 200) -> None:
        data = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self._security_headers()  # includes Cache-Control: no-store
        self.end_headers()
        if not getattr(self, "_head_only", False):
            self.wfile.write(data)

    def _redirect(self, location: str, cookies: list[str] | None = None) -> None:
        self.send_response(303)
        self.send_header("Location", location)
        for c in cookies or []:
            self.send_header("Set-Cookie", c)
        self.send_header("Content-Length", "0")
        self._security_headers()
        self.end_headers()

    def _read_form(self) -> FormData | None:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return None
        if length < 0 or length > MAX_BODY_BYTES:
            return None
        body = self.rfile.read(length) if length else b""
        return parse_form(body, self.headers.get("Content-Type", ""))

    def _send_campaign(
        self,
        campaign: Campaign,
        viewer: Viewer,
        messages: list[tuple[str, str]],
        status: int = 200,
        kept: dict[str, str] | None = None,
        importing: Origin | None = None,
    ) -> None:
        messages = self.app.pop_flash(viewer.session.token, campaign.slug, keep=bool(campaign.busy)) + messages
        self._send_html(render_campaign(self.app, campaign, viewer, messages, kept, importing), status)

    # -- routes ------------------------------------------------------------

    def do_HEAD(self) -> None:
        self._head_only = True
        try:
            self.do_GET()
        finally:
            self._head_only = False

    def do_GET(self) -> None:
        try:
            self._get()
        except Exception:
            console.print_exception()
            self._send_html(render_message(self.app, None, "Unexpected error; see the server log."), 500)

    def do_POST(self) -> None:
        try:
            self._post()
        except Exception as exc:  # keep the server up and show what went wrong
            console.print_exception()
            self._send_html(render_message(self.app, None, f"Unexpected error: {exc}"), 500)

    def _get(self) -> None:
        split = urllib.parse.urlsplit(self.path)
        path, query = split.path, urllib.parse.parse_qs(split.query)
        if path.startswith("/static/"):
            return self._send_static(path.removeprefix("/static/"))
        if path == "/login":
            if self._viewer():
                return self._redirect("/")
            return self._send_html(render_login(self.app))
        if path == "/auth/github":
            return self._auth_start()
        if path == "/auth/callback":
            return self._auth_callback(query)

        viewer = self._viewer()
        if not viewer:
            return self._redirect("/login")
        if path == "/":
            archived = (query.get("archived") or [""])[0] == "1"
            messages = self.app.pop_flash(viewer.session.token, "/")
            return self._send_html(render_index(self.app, viewer, archived=archived, messages=messages))
        m = _IMAGE_PATH_RE.fullmatch(path)
        if m:
            return self._send_image(*m.groups())
        m = _SOURCE_PATH_RE.fullmatch(path)
        if m:
            return self._send_source(*m.groups())
        m = _VIDEO_PATH_RE.fullmatch(path)
        if m:
            return self._send_video_asset(*m.groups())
        m = _STATUS_PATH_RE.fullmatch(path)
        if m:  # polled by a busy campaign page: it reloads once the job's label changes
            try:
                campaign = Campaign.load_slug(m.group(1), self.app.campaigns_dir)
            except FileNotFoundError:
                return self._send_json({"error": "not found"}, 404)
            elapsed = self.app.job_elapsed(campaign)
            return self._send_json({"busy": campaign.busy, "elapsed": None if elapsed is None else round(elapsed)})
        m = _CAMPAIGN_PATH_RE.fullmatch(path)
        if m:
            try:
                campaign = Campaign.load_slug(m.group(1), self.app.campaigns_dir)
            except FileNotFoundError:
                return self._send_html(render_message(self.app, viewer, "Campaign not found."), 404)
            return self._send_campaign(campaign, viewer, [])
        self._send_html(render_message(self.app, viewer, "Not found."), 404)

    def _send_static(self, name: str) -> None:
        if name not in _STATIC_FILES:
            return self._send_html(render_message(self.app, None, "Not found."), 404)
        data = (STATIC_DIR / name).read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", _STATIC_FILES[name])
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "public, max-age=86400")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; sandbox")
        self.end_headers()
        if not getattr(self, "_head_only", False):
            self.wfile.write(data)

    def _send_image(self, slug: str, name: str) -> None:
        if not SLUG_RE.match(slug) or not MEDIA_NAME_RE.fullmatch(name):
            return self._send_html(render_message(self.app, None, "Not found."), 404)
        folder = images_dir(slug, self.app.campaigns_dir).resolve()
        target = (folder / name).resolve()
        if target.parent != folder or not target.is_file():
            return self._send_html(render_message(self.app, None, "Not found."), 404)
        st = target.stat()
        etag = f'"{st.st_mtime_ns:x}-{st.st_size:x}"'
        if self.headers.get("If-None-Match") == etag:
            self.send_response(304)
            self.send_header("ETag", etag)
            self.send_header("Cache-Control", "private, no-cache")
            self.end_headers()
            return
        data = target.read_bytes()
        ctype = sniff_image_type(data)
        if not ctype:
            return self._send_html(render_message(self.app, None, "Not found."), 404)
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("ETag", etag)
        self.send_header("Cache-Control", "private, no-cache")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'none'; sandbox")
        self.end_headers()
        if not getattr(self, "_head_only", False):
            self.wfile.write(data)

    def _send_source(self, slug: str, name: str) -> None:
        """A campaign's source file or its text. Files come from outside, so nothing renders as a page here: text
        is plain text, everything else downloads."""
        try:
            campaign = Campaign.load_slug(slug, self.app.campaigns_dir)
        except FileNotFoundError:
            return self._send_html(render_message(self.app, None, "Not found."), 404)
        src = next((s for s in campaign.sources if name in (s.file, s.text_file)), None)
        target = sources_dir(slug, self.app.campaigns_dir) / name
        if src is None or not target.is_file():
            return self._send_html(render_message(self.app, None, "Not found."), 404)
        data = target.read_bytes()
        if name == src.text_file:
            ctype, disposition = "text/plain; charset=utf-8", "inline"
        else:
            ctype, disposition = src.content_type or "application/octet-stream", "attachment"
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Content-Disposition", f'{disposition}; filename="{name}"')
        self.send_header("Cache-Control", "private, no-cache")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'none'; sandbox")
        self.end_headers()
        if not getattr(self, "_head_only", False):
            self.wfile.write(data)

    def _send_video_asset(self, slug: str, name: str) -> None:
        if not SLUG_RE.match(slug) or not MEDIA_NAME_RE.fullmatch(name):
            return self._send_html(render_message(self.app, None, "Not found."), 404)
        try:
            campaign = Campaign.load_slug(slug, self.app.campaigns_dir)
        except FileNotFoundError:
            return self._send_html(render_message(self.app, None, "Not found."), 404)
        asset = campaign.video_asset(name)
        folder = video_dir(slug, self.app.campaigns_dir).resolve()
        target = (folder / name).resolve()
        if asset is None or target.parent != folder or not target.is_file():
            return self._send_html(render_message(self.app, None, "Not found."), 404)
        data = target.read_bytes()
        ctype = "text/plain; charset=utf-8" if asset.kind == "subtitles" else asset.content_type
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Content-Disposition", f'attachment; filename="{name}"')
        self.send_header("Cache-Control", "private, no-cache")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'none'; sandbox")
        self.end_headers()
        if not getattr(self, "_head_only", False):
            self.wfile.write(data)

    def _auth_start(self) -> None:
        client_id, client_secret, _ = auth.oauth_settings()
        if not client_id or not client_secret:
            return self._send_html(
                render_login(self.app, "GitHub sign-in is not configured on the server (GITHUB_OAUTH_CLIENT_ID/SECRET)."),
                503,
            )
        state = self.app.sessions.create_oauth_state()
        target = auth.github_authorize_url(client_id, auth.redirect_uri(self.app.public_url), state)
        self._redirect(target, cookies=[self._cookie(STATE_COOKIE, state, 600, path="/auth")])

    def _auth_callback(self, query: dict[str, list[str]]) -> None:
        clear_state = self._cookie(STATE_COOKIE, "", 0, path="/auth")
        if query.get("error"):
            return self._send_html(render_login(self.app, "GitHub sign-in was cancelled."), 400, [clear_state])
        state = (query.get("state") or [""])[0]
        code = (query.get("code") or [""])[0]
        cookie_state = self._cookies().get(STATE_COOKIE, "")
        valid = bool(state) and hmac.compare_digest(state.encode(), cookie_state.encode())
        # consume even on mismatch so a leaked state can't be replayed
        if not self.app.sessions.consume_oauth_state(state) or not valid or not code:
            return self._send_html(render_login(self.app, "Sign-in expired or was invalid. Please try again."), 400, [clear_state])
        client_id, client_secret, _ = auth.oauth_settings()
        try:
            token = auth.github_exchange_code(client_id, client_secret, code, auth.redirect_uri(self.app.public_url))
            login, user_id = auth.github_user(token)
        except ValueError as exc:
            console.print(f"[red]GitHub sign-in failed:[/red] {escape(str(exc))}")
            return self._send_html(render_login(self.app, "GitHub sign-in failed. Please try again."), 502, [clear_state])
        role = auth.role_for_github_user(login, user_id)
        if role is None:
            console.print(f"[yellow]denied sign-in: {escape(login)} (GitHub id {user_id})[/yellow]")
            return self._send_html(render_denied(self.app, login), 403, [clear_state])
        session = self.app.sessions.create(login)
        console.print(f"[dim]login: {escape(login)} ({role})[/dim]")
        self._redirect("/", cookies=[clear_state, self._cookie(COOKIE_NAME, session.token, SESSION_TTL_SECONDS)])

    def _post(self) -> None:
        path = urllib.parse.urlsplit(self.path).path
        viewer = self._viewer()
        if not viewer:
            return self._redirect("/login")
        form = self._read_form()
        if form is None:
            message = f"Request too large (max {MAX_BODY_BYTES // (1024 * 1024)} MB)."
            return self._send_html(render_message(self.app, viewer, message), 413)
        if not hmac.compare_digest(form.get("csrf").encode(), viewer.csrf.encode()):
            return self._send_html(render_message(self.app, viewer, "Form expired. Reload the page and try again."), 403)

        if path == "/logout":
            self.app.sessions.delete(viewer.session.token)
            self.app.drop_flashes(viewer.session.token)
            return self._redirect("/login", cookies=[self._cookie(COOKIE_NAME, "", 0)])
        if path == "/new":
            return self._post_new(viewer, form)
        m = _CAMPAIGN_PATH_RE.fullmatch(path)
        if m:
            return self._post_campaign(viewer, m.group(1), form)
        self._send_html(render_message(self.app, viewer, "Not found."), 404)

    def _post_new(self, viewer: Viewer, form: FormData) -> None:
        app = self.app
        prompt = form.get("prompt").strip()
        url = form.get("url").strip()
        video_url = form.get("video_url").strip()
        video_title = form.get("video_title").strip()
        video_series_url = form.get("video_series_url").strip()
        selected = form.getlist("accounts")
        authors, bad = parse_authors(form.get("authors"))
        error = None
        if not prompt:
            error = "Enter a prompt."
        elif not selected:
            error = "Pick at least one channel."
        elif url and not re.match(r"^https?://\S+$", url):
            error = "The link must start with http:// or https://"
        elif video_url and not _VIDEO_LINK_RE.match(video_url):
            error = "The video URL must start with https://, http://, or /"
        elif video_series_url and not _VIDEO_LINK_RE.match(video_series_url):
            error = "The video series URL must start with https://, http://, or /"
        elif bad:
            error = f"Not GitHub handles: {', '.join(bad)}"
        accounts: list[AccountConfig] = []
        if not error:
            try:
                accounts = [a for a in app.cfg.select_accounts(selected) if a.enabled]
            except ValueError as exc:
                error = str(exc)
            if not error and not accounts:
                error = "Pick at least one enabled channel."
        if error:
            return self._send_html(render_index(app, viewer, error, form), 400)
        running = [c for c in list_campaigns(app.campaigns_dir, True) if c.busy and c.created_by == viewer.user]
        if len(running) >= MAX_ACTIVE_JOBS_PER_USER:
            error = f"You already have {len(running)} campaigns with a running job; start more once one finishes."
            return self._send_html(render_index(app, viewer, error, form), 429)
        uploads, files, links, v_uploads = split_uploads(form)
        images = [(u.filename, u.data) for u in uploads]
        problems = image_upload_problems(images)
        probe = Campaign(slug="probe", prompt="", created_at="")
        for vname, vdata in v_uploads:
            vprob = video_asset_problem(probe, vname, vdata)
            if vprob:
                problems.append(vprob)
        if problems:
            error = "; ".join(problems) + ". Attach the files again."
            return self._send_html(render_index(app, viewer, error, form), 400)
        try:  # outside the lock: fetching pages can take a while
            sources = read_sources(files, links, scanned_ok=app.mock_llm or reads_scanned_pdfs())
        except SourceError as exc:
            error = str(exc).rstrip(".") + "." + (" Attach the files again." if files or images or v_uploads else "")
            return self._send_html(render_index(app, viewer, error, form), 400)

        # If a video campaign starts with an uploaded image, use the first uploaded image as default video thumbnail
        has_video = bool(video_url or video_title or video_series_url or v_uploads)
        thumb_tuple = images[0] if (has_video and len(images) == 1) else None
        rem_images = images[1:] if thumb_tuple else images

        # Fetch any named Hub post's images before taking the lock (fallback may read galaxyproject.org)
        hub_batches, hub_problems = (
            collect_hub_images_from_text([prompt, url]) if form.get("import_hub_images") else ([], [])
        )

        # The AI picks images by what they show, so their alt text comes first
        first = "Drafting alt text…" if images else "Generating drafts…"
        with app.lock:
            campaign = new_campaign(
                prompt,
                accounts,
                url=url or None,
                created_by=viewer.user,
                authors=authors,
                campaigns_dir=app.campaigns_dir,
                sources=sources,
                images=rem_images,
                busy=first,
                video_url=video_url or None,
                video_title=video_title,
                video_series_url=video_series_url,
                video_thumbnail=thumb_tuple,
                video_uploads=v_uploads,
            )
            if form.get("import_hub_images"):
                # Before the drafts are written, so the AI is told what the images show and can place them
                imported: list[str] = []
                problems = list(hub_problems)
                for origin, found in hub_batches:
                    names, refused = store_imported_images(campaign, origin, found, viewer.user, app.campaigns_dir)
                    imported += names
                    problems += refused
                if imported:
                    campaign.chat.append(ChatMessage(
                        user="system",
                        role="system",
                        text=f"Imported {len(imported)} image(s) from Galaxy Hub: {', '.join(imported)}. "
                        "They are in Files on no channel; say in the chat where each one goes.",
                    ))
                for problem in problems:
                    campaign.chat.append(ChatMessage(user="system", role="system", text=problem))
                campaign.save(app.campaigns_dir)
            # An imported image keeps the alt text its post wrote; only the rest need the AI
            alt_needed = [m.name for m in campaign.images if not m.alt_text]
            first = "Drafting alt text…" if alt_needed else "Generating drafts…"
            if campaign.busy != first:
                campaign.busy = first
                campaign.save(app.campaigns_dir)
            steps = [("Drafting alt text…", _alt_step(app, alt_needed))] if alt_needed else []
            steps.append(("Generating drafts…", _fill_step(app, accounts, viewer.user)))
            app.start_job(campaign.slug, first, _chain(app, steps))
        console.print(f"[cyan]{escape(viewer.user)}[/cyan] new campaign {campaign.slug}: {escape(prompt[:80])!r}")
        self._redirect(f"/c/{campaign.slug}")

    def _find_images(self, slug: str, ref: str) -> tuple[Origin | None, str | None]:
        """What a reference offers a campaign, resolved outside the lock (it fetches pages and reads documents).
        Returns (origin, why not)."""
        try:
            campaign = Campaign.load_slug(slug, self.app.campaigns_dir)
            if campaign.busy:  # refused below; don't fetch pages or extract documents for a busy campaign
                return None, None
            return find_campaign_images(campaign, ref, self.app.campaigns_dir), None
        except FileNotFoundError:
            return None, "Campaign not found."
        except (ImportProblem, OSError) as exc:
            return None, str(exc)

    def _read_campaign_sources(
        self, slug: str, files: list[tuple[str, bytes]], links: list[str]
    ) -> tuple[list[Extracted], str | None]:
        """Read documents and pages added to a campaign, outside the lock (fetching pages takes a while).
        Returns (sources, why not)."""
        try:
            campaign = Campaign.load_slug(slug, self.app.campaigns_dir)
        except FileNotFoundError:
            return [], None
        if campaign.busy:  # refused below; don't make the user wait for it
            return [], None
        room = source_room(campaign, len(files), len(links))
        if room:
            return [], room
        try:
            return read_sources(files, links, scanned_ok=self.app.mock_llm or reads_scanned_pdfs()), None
        except SourceError as exc:
            return [], str(exc)

    def _post_campaign(self, viewer: Viewer, slug: str, form: FormData) -> None:
        app = self.app
        action = form.get("action") or "save"
        user = viewer.user
        notes: list[tuple[str, str]] = []
        steps: list[tuple[str, JobFn]] = []
        blocked: list[str] = []
        location = f"/c/{slug}"
        uploads, files, links, v_uploads = split_uploads(form)
        sources, source_error = self._read_campaign_sources(slug, files, links) if files or links else ([], None)
        # Finding images fetches a page or reads a document: do it before the lock, like the sources above
        want_images = action.startswith("find-images") or action == "import-images"
        # "find-images:<ref>" is a button on one document; plain "find-images" takes what was typed; the picker
        # that comes back carries the reference it was built from, so the pick is matched against the same images
        import_ref = action.partition(":")[2] or (
            form.get("import_ref") if action == "import-images" else form.get("import_find")
        )
        origin, origin_error = self._find_images(slug, import_ref) if want_images else (None, None)
        picked = form.getlist("pick") if action == "import-images" else []
        collected: list[Found] = []
        collect_error: str | None = None
        # Fetch picked images or extract document figures before taking the lock
        if action == "import-images" and origin is not None and picked and (not origin.external or form.get("import_ok")):
            try:
                collected = collect(origin, picked)
            except (ImportProblem, OSError) as exc:
                collect_error = str(exc)
        show_picker: Origin | None = None

        with app.lock:
            try:
                campaign = Campaign.load_slug(slug, app.campaigns_dir)
            except FileNotFoundError:
                return self._send_html(render_message(app, viewer, "Campaign not found."), 404)
            edits = unsaved_edits(form, campaign)
            if campaign.busy:
                kept_note = " Your edits are kept below; save again then." if edits else ""
                return self._send_campaign(
                    campaign,
                    viewer,
                    [("error", f"Nothing was changed: wait until “{campaign.busy}” finishes.{kept_note}")],
                    409,
                    kept=edits,
                )

            retry_id = action.split(":", 1)[1] if action.startswith("retry:") else None
            broadcast_id = action.split(":", 1)[1] if action.startswith("broadcast:") else None
            publishing = action == "approve" or retry_id is not None or broadcast_id is not None
            if publishing and not viewer.can_publish:
                return self._send_campaign(campaign, viewer, [("error", "Only approvers can publish.")], 403)
            if publishing and form.get("version") != campaign_version(campaign):
                return self._send_campaign(
                    campaign, viewer,
                    [("error", "Someone changed this campaign after you opened it, so nothing was published. "
                      "This is the latest version (your unsaved edits were not applied). Review it, then try again.")],
                    409,
                )
            if retry_id is not None:
                item = campaign.items.get(retry_id)
                if item is None or not item.enabled or item.published:
                    return self._send_campaign(campaign, viewer, [("error", "Nothing to retry for that channel.")], 400)
            if broadcast_id is not None:
                bitem = campaign.items.get(broadcast_id)
                bacc = app.cfg.accounts.get(broadcast_id)
                if bitem is None or not bitem.enabled or bitem.published or bitem.platform != "galaxy_notification":
                    return self._send_campaign(
                        campaign, viewer, [("error", "Nothing to broadcast for that channel.")], 400
                    )
                if not has_galaxy_admin_credentials(bacc):
                    return self._send_campaign(
                        campaign,
                        viewer,
                        [("error", "Set GALAXY_ADMIN_API_KEY in .env to publish broadcasts directly (or copy the JSON/curl payload).")],
                        400,
                    )
            conflicts = edit_conflicts(campaign, form, edits)
            if conflicts:
                return self._send_campaign(
                    campaign,
                    viewer,
                    [("error", f"Nothing was saved: {', '.join(conflicts)} changed after you opened this page "
                      "(someone else or the AI). Your text is kept below and the preview shows the saved version; "
                      "save again to replace it.")],
                    409,
                    kept=edits,
                )

            dirty, edit_notes = apply_form_edits(campaign, form, user)
            notes += edit_notes
            added: list[str] = []
            imported_alt: list[str] = []
            for up in uploads:
                try:
                    added.append(add_image(campaign, up.filename, up.data, user, app.campaigns_dir).name)
                except ValueError as exc:
                    notes.append(("error", str(exc)))
            if added:
                if (campaign.video_url or v_uploads) and not campaign.video_thumbnail:
                    campaign.video_thumbnail = added[0]
                    attach_video_thumbnail_to_socials(campaign)
                    for item in campaign.items.values():
                        sync_hub_video(campaign, item)
                campaign.log(user, "uploaded", ", ".join(added))
            added_vassets: list[str] = []
            for vname, vdata in v_uploads:
                try:
                    va = add_video_asset(campaign, vname, vdata, user, app.campaigns_dir)
                    added_vassets.append(va.name)
                except ValueError as exc:
                    notes.append(("error", str(exc)))
            if added_vassets:
                for item in campaign.items.values():
                    sync_hub_video(campaign, item)
                campaign.log(user, "added video asset", ", ".join(added_vassets))
            room = source_room(campaign, len(files), len(links), sum(len(s.text) for s in sources))
            if source_error or (sources and room):
                again = " Attach the files again." if files else ""
                notes.append(("error", (source_error or room or "").rstrip(".") + "." + again))
            else:
                for src in sources:
                    campaign.log(user, "added source", add_source(campaign, src, user, app.campaigns_dir).label)
            dirty = dirty or bool(added) or bool(added_vassets) or bool(sources and not (source_error or room))

            if action.startswith("find-images"):
                if origin_error:
                    notes.append(("error", origin_error))
                else:
                    show_picker = origin
                location += "#files"
            elif action == "import-images":
                if origin_error:
                    notes.append(("error", origin_error))
                elif not picked:
                    notes.append(("error", "Tick at least one image to import."))
                    show_picker = origin
                elif origin is not None and origin.external and not form.get("import_ok"):
                    notes.append((
                        "error",
                        "Nothing was imported: say these images may be republished by the Galaxy Project first.",
                    ))
                    show_picker = origin
                elif origin is not None:
                    if collect_error:
                        names, refused = [], [collect_error]
                    else:
                        names, refused = store_imported_images(campaign, origin, collected, user, app.campaigns_dir)
                    notes += [("error", r) for r in refused]
                    if names:
                        dirty = True
                        imported_alt += [n for n in names if not ((m := campaign.image(n)) and m.alt_text)]
                        kept_alt = len(names) - len(imported_alt)
                        notes.append((
                            "info",
                            f"Imported {len(names)} image{'' if len(names) == 1 else 's'} from {origin.label}"
                            + (f" ({kept_alt} with alt text from there)" if kept_alt else "")
                            + ". They are on no channel yet: click a channel under one, or ask the AI in the chat.",
                        ))
                location += "#files"
            elif action == "chat":
                message = form.get("chat_message").strip()
                if not message:
                    notes.append(("error", "Type a message for the AI first."))
                elif not _pending(campaign):
                    notes.append(("error", "Everything is published; nothing left for the AI to edit."))
                else:
                    campaign.chat.append(ChatMessage(user=user, role="user", text=message))
                    dirty = True
                    steps.append(("AI is working…", _chat_step(app, user, message)))
                location += "#chat"
            elif action.startswith(("use:", "unuse:")):
                verb, acc_id, name = (action.split(":", 2) + ["", ""])[:3]
                problem = set_channel_image(campaign, acc_id, name, verb == "use")
                if problem:
                    notes.append(("error", problem))
                else:
                    campaign.log(user, "image on" if verb == "use" else "image off", f"{name}: {acc_id}")
                    dirty = True
                location += "#files"
            elif action.startswith("rmimg:"):
                name = action.split(":", 1)[1]
                problem = remove_image(campaign, name, app.campaigns_dir)
                if problem:
                    notes.append(("error", problem))
                else:
                    campaign.log(user, "removed image", name)
                    dirty = True
                location += "#files"
            elif action.startswith("rmvid:"):
                name = action.split(":", 1)[1]
                problem = remove_video_asset(campaign, name, app.campaigns_dir)
                if problem:
                    notes.append(("error", problem))
                else:
                    campaign.log(user, "removed video asset", name)
                    dirty = True
                location += "#video"
            elif action.startswith("rmsrc:"):
                src = remove_source(campaign, action.split(":", 1)[1], app.campaigns_dir)
                if src is None:
                    notes.append(("error", "That document is gone; reload the page."))
                else:
                    campaign.log(user, "removed source", src.label)
                    dirty = True
                location += "#files"
            elif action == "regenerate":
                pending = _pending(campaign)
                accounts = [app.cfg.accounts[i.account_id] for i in pending if i.account_id in app.cfg.accounts]
                if any(i.content.strip() for i in pending):
                    notes.append(("error", "Drafts already exist; ask the AI in the chat to change them."))
                elif not accounts:
                    notes.append(("error", "None of these channels is configured in accounts.yaml."))
                else:
                    steps.append(("Generating drafts…", _fill_step(app, accounts, user)))
            elif action in ("archive", "unarchive"):
                campaign.archived = action == "archive"
                campaign.log(user, action + "d")
                dirty = True
                if campaign.archived:
                    location = "/"
                    notes.append(("info", f"Archived “{_title(campaign)}”. Find it under “Show archived”."))
            elif action == "approve":
                non_bcast = _pending(campaign, include_broadcast=False)
                blocked = approval_problems(campaign, include_broadcast=not bool(non_bcast))
                if not non_bcast and not blocked:
                    blocked = ["Broadcast notifications must be published via the Publish broadcast button on the card"]
                if not blocked:
                    console.print(f"[green]{escape(user)}[/green] approved {slug}")
                    steps.append(("Publishing…", _publish_step(app, user)))
            elif broadcast_id is not None:
                blocked = item_problems(campaign, broadcast_id)
                if not blocked:
                    console.print(f"[green]{escape(user)}[/green] broadcasting {slug} {broadcast_id}")
                    steps.append(("Publishing…", _publish_step(app, user, only=[broadcast_id])))
                location += f"#{broadcast_id}"
            elif retry_id is not None:
                blocked = item_problems(campaign, retry_id)
                if not blocked:
                    console.print(f"[green]{escape(user)}[/green] retrying {slug} {retry_id}")
                    steps.append(("Publishing…", _publish_step(app, user, only=[retry_id])))
            elif action != "save":
                notes.append(("error", "Unknown action."))

            if dirty:
                campaign.save(app.campaigns_dir)
            # Before a chat turn: the AI picks images by what they show. An import that brought its own alt
            # text keeps it, so only the rest go to the AI.
            if added or imported_alt:
                steps = [("Drafting alt text…", _alt_step(app, added + imported_alt)), *steps]
            if steps:
                app.start_job(slug, steps[0][0], _chain(app, steps))

        if show_picker is not None:
            campaign = Campaign.load_slug(slug, app.campaigns_dir)
            return self._send_campaign(campaign, viewer, notes, 200, importing=show_picker)
        if blocked:
            campaign = Campaign.load_slug(slug, app.campaigns_dir)
            heading = "Not published yet:" if action == "approve" else "Not retried yet:"
            return self._send_campaign(campaign, viewer, notes + [("error", f"{heading} {'; '.join(blocked)}")], 400)
        app.flash(viewer.session.token, "/" if location == "/" else slug, notes)
        self._redirect(location)


def secrets_file_warning(path: Path) -> str | None:
    """A warning if `path` (.env: OAuth secret, X/LinkedIn/GitHub tokens) is accessible to other local users."""
    try:
        mode = path.stat().st_mode
    except OSError:
        return None
    if mode & 0o077:
        return f"{path} holds secrets but other users on this machine can read it. Fix: chmod 600 {path}"
    return None


def serve(
    cfg: StudioConfig,
    host: str = "127.0.0.1",
    port: int = 8787,
    mock_llm: bool = False,
    campaigns_dir: Path = CAMPAIGNS_DIR,
    allow_unconfigured_oauth: bool = False,
) -> int:
    try:
        users = auth.load_users()
    except Exception as exc:
        console.print(f"[red]Cannot read {auth.users_file()}: {escape(str(exc))}[/red]")
        return 1
    if not users:
        console.print(
            "[red]No dashboard users yet.[/red] Allowlist yourself first:\n"
            "  uv run outreach user-add <your_github_handle> --approver"
        )
        return 1
    client_id, client_secret, public = auth.oauth_settings()
    missing = [
        name
        for name, value in (
            ("GITHUB_OAUTH_CLIENT_ID", client_id),
            ("GITHUB_OAUTH_CLIENT_SECRET", client_secret),
            ("OUTREACH_PUBLIC_URL", public),
        )
        if not value
    ]
    if missing:
        callback = (
            auth.redirect_uri(public)
            if public
            else "<OUTREACH_PUBLIC_URL>/auth/callback (e.g. https://outreach.example.ts.net/auth/callback)"
        )
        setup_msg = (
            f"Sign in with GitHub is not configured. Missing in .env: {', '.join(missing)}\n"
            "1. Create a GitHub OAuth app: https://github.com/settings/applications/new\n"
            f"   Authorization callback URL: {callback}\n"
            "2. Put GITHUB_OAUTH_CLIENT_ID, GITHUB_OAUTH_CLIENT_SECRET and OUTREACH_PUBLIC_URL in .env\n"
            "3. Expose the dashboard on Tailscale Funnel: tailscale funnel --bg --https=443 http://127.0.0.1:8788"
        )
        if not allow_unconfigured_oauth or not public:
            console.print(f"[red]{escape(setup_msg)}[/red]")
            return 1
        console.print(f"[yellow]{escape(setup_msg)}[/yellow]")

    warning = secrets_file_warning(ENV_FILE)
    if warning:
        console.print(f"[yellow]{escape(warning)}[/yellow]")
    app = DashboardApp(cfg, campaigns_dir=campaigns_dir, mock_llm=mock_llm, public_url=public)
    try:
        server = DashboardServer((host, port), app)
    except OSError as exc:
        console.print(f"[red]Cannot listen on {host}:{port}: {escape(str(exc))}[/red]")
        return 1
    # Only once the port is ours: if it was taken, another server may still be running those jobs
    cleared = clear_stale_busy(campaigns_dir)
    if cleared:
        console.print(f"[yellow]Cleared {cleared} job(s) interrupted by the last shutdown.[/yellow]")
    app.start_token_checker()
    console.print(f"[bold green]Outreach Studio dashboard on http://{host}:{server.server_address[1]}[/bold green]")
    console.print(f"Public URL: {app.public_url}  (OAuth callback {auth.redirect_uri(app.public_url)})")
    if host not in _LOOPBACK:
        console.print(
            "[yellow]Listening on a network interface. Prefer the default 127.0.0.1 behind `tailscale serve`.[/yellow]"
        )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        app.stop()
        server.server_close()
    return 0
