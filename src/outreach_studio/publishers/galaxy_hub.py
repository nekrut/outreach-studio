from __future__ import annotations

import datetime as dt
import difflib
import functools
import html
import os
import re
import unicodedata
import urllib.parse
from pathlib import Path
from typing import Any

import httpx
import yaml

from outreach_studio.config import AccountConfig
from outreach_studio.publishers import MediaFile, PublishResult
from outreach_studio.publishers.github import GitHubRepo, get_github_token

DEFAULT_HUB_LOCAL_PATH = Path(os.getenv("GALAXY_HUB_PATH") or Path.home() / "git" / "galaxy-hub").expanduser()


def load_valid_hub_tags(hub_path: Path = DEFAULT_HUB_LOCAL_PATH) -> set[str]:
    tags_file = hub_path / "content" / "TAGS.yaml"
    if tags_file.exists():
        data = yaml.safe_load(tags_file.read_text(encoding="utf-8"))
        if isinstance(data, list):
            return {str(t) for t in data}
    return {"galaxy", "tools", "training", "community", "development", "workflow", "ai"}


def load_valid_hub_contributors(hub_path: Path = DEFAULT_HUB_LOCAL_PATH) -> set[str]:
    contrib_file = hub_path / "content" / "CONTRIBUTORS.yaml"
    if contrib_file.exists():
        data = yaml.safe_load(contrib_file.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return {str(k) for k in data.keys()}
    return {"nekrut"}


# The example entries at the top of CONTRIBUTORS.yaml and ORGANISATIONS.yaml, not real authors
_TEMPLATE_AUTHOR_IDS = frozenset({"contributor1", "contributor2", "an-example"})


def hub_authors(hub_path: Path | None = None) -> tuple[tuple[str, str, bool], ...]:
    """Everyone the Hub's CI accepts in contributions.authorship, as (ID, name, is_organisation): the entries of its
    CONTRIBUTORS.yaml, then ORGANISATIONS.yaml (synced from training-material), each sorted by name. Empty without a
    local Hub checkout. Re-read when either file changes."""
    content = (hub_path or DEFAULT_HUB_LOCAL_PATH) / "content"
    files = (content / "CONTRIBUTORS.yaml", content / "ORGANISATIONS.yaml")
    return _read_authors(files, tuple(f.stat().st_mtime_ns if f.is_file() else 0 for f in files))


def hub_author_ids(hub_path: Path | None = None) -> frozenset[str]:
    """The IDs of hub_authors()."""
    return frozenset(a[0] for a in hub_authors(hub_path))


@functools.lru_cache(maxsize=4)
def _read_authors(files: tuple[Path, ...], stamps: tuple[int, ...]) -> tuple[tuple[str, str, bool], ...]:
    if not stamps[0]:
        return ()
    found: list[tuple[str, str, bool]] = []
    for org, (f, stamp) in enumerate(zip(files, stamps)):
        data = yaml.safe_load(f.read_text(encoding="utf-8")) if stamp else None
        if not isinstance(data, dict):
            continue
        entries = []
        for key, entry in data.items():
            if str(key) in _TEMPLATE_AUTHOR_IDS:
                continue
            name = entry.get("name") if isinstance(entry, dict) else None
            entries.append((str(key), " ".join(str(name or key).split()), bool(org)))
        found += sorted(entries, key=lambda e: (_sort_key(e[1]), e[0]))
    return tuple(found)


def _sort_key(name: str) -> str:
    """École next to Ecole, emoji ignored."""
    plain = unicodedata.normalize("NFKD", name)
    return "".join(c for c in plain if c.isalnum() or c == " ").strip().casefold()


def hub_author_problems(authors: list[str], hub_path: Path | None = None) -> list[str]:
    """Why the Hub's CI would reject these authors, with the likely fix. Empty when all are known, or when there is
    no local Hub checkout to check against."""
    known = hub_author_ids(hub_path)
    if not known:
        return []
    by_lower = {k.lower(): k for k in known}
    problems = []
    for a in authors:
        if a in known:
            continue
        if a.lower() in by_lower:
            problems.append(f"{a}: the Hub lists this contributor as {by_lower[a.lower()]} (case matters)")
            continue
        close = difflib.get_close_matches(a, known, n=2, cutoff=0.8)
        hint = (
            f"did you mean {' or '.join(close)}?"
            if close
            else "use their ID from that file (it is not always the GitHub handle), "
            "or add them to training-material's CONTRIBUTORS.yaml first"
        )
        problems.append(f"{a} is not in Galaxy Hub CONTRIBUTORS.yaml: {hint}")
    return problems


def filter_valid_hub_tags(tags: list[str], hub_path: Path = DEFAULT_HUB_LOCAL_PATH) -> list[str]:
    valid = load_valid_hub_tags(hub_path)
    valid_lower_map = {t.lower(): t for t in valid}
    filtered: list[str] = []
    for t in tags:
        clean = t.strip().lstrip("#")
        if clean in valid:
            filtered.append(clean)
        elif clean.lower() in valid_lower_map:
            filtered.append(valid_lower_map[clean.lower()])
    if not filtered:
        for fallback in ("community", "tools", "development"):
            if fallback in valid:
                filtered.append(fallback)
                break
    return filtered


class _NoAliasLoader(yaml.SafeLoader):
    """safe_load without aliases: a few hundred bytes of nested `*refs` expand to gigabytes once printed."""

    def compose_node(self, parent, index):  # type: ignore[no-untyped-def]
        if self.check_event(yaml.AliasEvent):
            raise yaml.YAMLError("aliases (*name) are not allowed")
        return super().compose_node(parent, index)


def split_hub_frontmatter(content: str) -> tuple[dict[str, Any] | None, str]:
    """(frontmatter, body) of a Hub article, frontmatter None if it has none. ValueError if it is broken."""
    content = content.strip()
    if not content.startswith("---\n"):
        return None, content
    parts = (content + "\n").split("---\n", 2)
    if len(parts) < 3:
        raise ValueError("Galaxy Hub frontmatter is not closed: add a line with only --- after it")
    try:
        meta = yaml.load(parts[1], Loader=_NoAliasLoader)  # noqa: S506 (a SafeLoader)
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        where = f" (line {mark.line + 2})" if mark is not None else ""
        raise ValueError(
            f"Galaxy Hub frontmatter is not valid YAML: {getattr(exc, 'problem', None) or exc}{where}. "
            "Put values containing ': ' in quotes."
        ) from exc
    if meta is None:
        meta = {}
    if not isinstance(meta, dict):
        raise ValueError("Galaxy Hub frontmatter must be `key: value` lines")
    for key in ("title", "tease"):
        if isinstance(meta.get(key), (list, dict)):
            raise ValueError(f"Galaxy Hub frontmatter: {key} must be plain text")
    tags = meta.get("tags")
    if tags is not None and not isinstance(tags, str):
        if not isinstance(tags, list) or any(isinstance(t, (list, dict)) for t in tags):
            raise ValueError("Galaxy Hub frontmatter: tags must be a list like [community, tools]")
    return meta, parts[2].strip()


def parse_or_format_hub_markdown(
    content: str,
    default_title: str = "Galaxy Project Update",
    default_tease: str = "New update from the Galaxy community.",
    default_tags: list[str] | None = None,
    author: str = "nekrut",
    date_str: str | None = None,
    authors: list[str] | None = None,
    force_date: bool = False,
) -> tuple[str, dict[str, Any]]:
    """Ensure the Galaxy Hub markdown has valid YAML frontmatter and validated tags.

    `authors`, when given, replaces contributions.authorship (the campaign's chosen authors win over the AI's).
    `force_date` replaces the frontmatter date with `date_str` (publishing). ValueError if the frontmatter is broken:
    "repairing" it would turn it into the title "---" and a tease full of YAML.
    """
    if date_str is None:
        date_str = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d")

    content = content.strip()
    loaded, body = split_hub_frontmatter(content)
    meta: dict[str, Any] = dict(loaded or {})

    # Extract title from first `# Heading` in body if not in frontmatter
    if not meta.get("title"):
        m = re.match(r"^#\s+(.+)$", body, flags=re.M)
        if m:
            meta["title"] = m.group(1).strip()
            body = re.sub(r"^#\s+.+\n*", "", body, count=1).strip()
        else:
            first_line = body.splitlines()[0].strip() if body else default_title
            meta["title"] = first_line[:80] if len(first_line) <= 90 else default_title

    meta["date"] = date_str if force_date else str(meta.get("date") or date_str)
    if not meta.get("tease"):
        # Use first non-empty paragraph as tease
        paragraphs = [p.strip() for p in body.split("\n\n") if p.strip() and not p.strip().startswith("#")]
        tease_candidate = paragraphs[0] if paragraphs else default_tease
        tease_candidate = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", tease_candidate)
        meta["tease"] = tease_candidate[:160]

    meta["hide_tease"] = bool(meta.get("hide_tease", False))
    raw_tags = meta.get("tags") or default_tags or ["community", "tools"]
    if isinstance(raw_tags, str):
        raw_tags = [x.strip() for x in raw_tags.split(",") if x.strip()]
    meta["tags"] = filter_valid_hub_tags([str(t) for t in raw_tags])
    meta["subsites"] = meta.get("subsites") or ["global"]
    if authors:
        contributions = meta.get("contributions") if isinstance(meta.get("contributions"), dict) else {}
        meta["contributions"] = {**contributions, "authorship": list(authors)}
    elif "contributions" not in meta:
        meta["contributions"] = {"authorship": [author]}

    frontmatter_yaml = yaml.safe_dump(meta, sort_keys=False, allow_unicode=True).strip()
    full_md = f"---\n{frontmatter_yaml}\n---\n\n{body}\n"
    return full_md, meta


def unplaced_hub_images(content: str, names: list[str]) -> list[str]:
    """Image files not referenced from the article Markdown."""
    return [n for n in names if not re.search(rf"\]\((\./)?{re.escape(n)}\)", content)]


_YOUTUBE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{6,20}$")
_VIDEO_BLOCK_RE = re.compile(
    r"\n*<!-- outreach-video-start -->.*?<!-- outreach-video-end -->\n*",
    flags=re.S,
)
THIS_GALACTIC_LIFE_PATH = "/this-galactic-life/"


def youtube_video_id(url: str | None) -> str | None:
    """Extract a YouTube video ID from watch, youtu.be, shorts, or embed/nocookie URLs."""
    if not url:
        return None
    raw = url.strip()
    try:
        parsed = urllib.parse.urlsplit(raw)
    except ValueError:
        return None
    host = parsed.netloc.lower()
    if host.startswith("www."):
        host = host[4:]
    if host == "m.youtube.com":
        host = "youtube.com"
    path = parsed.path.strip("/")
    candidate = None
    if host == "youtu.be":
        candidate = path.split("/", 1)[0]
    elif host in ("youtube.com", "youtube-nocookie.com"):
        if path == "watch":
            qs = urllib.parse.parse_qs(parsed.query)
            candidate = (qs.get("v") or [None])[0]
        else:
            parts = path.split("/")
            if len(parts) >= 2 and parts[0] in ("embed", "shorts", "v"):
                candidate = parts[1]
    if candidate and _YOUTUBE_ID_RE.fullmatch(candidate):
        return candidate
    return None


def youtube_nocookie_embed_url(video_id: str) -> str:
    return f"https://www.youtube-nocookie.com/embed/{video_id}"


def render_hub_video_embed(
    video_url: str | None = None,
    title: str = "",
    thumbnail: str | None = None,
    series_url: str = "",
    clip_name: str = "",
    subtitle_name: str = "",
) -> str:
    """Render a responsive YouTube nocookie iframe or video card for Galaxy Hub news Markdown."""
    clean_url = (video_url or "").strip()
    clean_series = (series_url or "").strip()
    label = " ".join(title.split()) or "Watch the video"
    safe_title = html.escape(label, quote=True)
    md_label = re.sub(r"[\[\]]", "", label)

    vid = youtube_video_id(clean_url)
    pieces: list[str] = []
    if vid:
        embed_url = youtube_nocookie_embed_url(vid)
        pieces.append(
            '<div class="video-embed" style="position: relative; padding-bottom: 56.25%; height: 0; '
            'overflow: hidden; max-width: 100%; border-radius: 8px; margin: 1.5rem 0;">\n'
            f'  <iframe src="{embed_url}" title="{safe_title}" '
            'style="position: absolute; top: 0; left: 0; width: 100%; height: 100%; border: 0;" '
            'allow="accelerometer; autoplay; clipboard-write; encrypted-media; gyroscope; picture-in-picture; web-share" '
            'referrerpolicy="strict-origin-when-cross-origin" allowfullscreen></iframe>\n'
            "</div>"
        )
    elif clip_name and not clean_url:
        poster = f' poster="./{html.escape(thumbnail, quote=True)}"' if thumbnail else ""
        track = (
            f'\n  <track kind="captions" src="./{html.escape(subtitle_name, quote=True)}" srclang="en" label="English" default />'
            if subtitle_name
            else ""
        )
        pieces.append(
            f'<video controls preload="metadata" style="width: 100%; max-width: 100%; border-radius: 8px; margin: 1.5rem 0;"{poster}>\n'
            f'  <source src="./{html.escape(clip_name, quote=True)}" type="video/mp4" />{track}\n'
            "</video>"
        )
    elif clean_url:
        if thumbnail:
            pieces.append(f"[![{md_label}](./{thumbnail})]({clean_url})")
        pieces.append(f"**Watch:** [{md_label}]({clean_url})")

    target_series = clean_series or (THIS_GALACTIC_LIFE_PATH if "galactic-life" in clean_url.lower() else "")
    if target_series and target_series != clean_url:
        series_name = "This Galactic Life" if "galactic-life" in target_series.lower() else "the video series"
        pieces.append(f"Watch more episodes on [{series_name}]({target_series}).")

    if not pieces:
        return ""
    inner = "\n\n".join(pieces)
    return f"<!-- outreach-video-start -->\n{inner}\n<!-- outreach-video-end -->"


def strip_hub_video_embed(content: str) -> str:
    if "<!-- outreach-video-start -->" not in content:
        return content
    cleaned = _VIDEO_BLOCK_RE.sub("\n\n", content)
    return re.sub(r"\n{3,}", "\n\n", cleaned).strip()


def apply_hub_video_embed(
    content: str,
    video_url: str | None = None,
    title: str = "",
    thumbnail: str | None = None,
    series_url: str = "",
    clip_name: str = "",
    subtitle_name: str = "",
) -> str:
    """Ensure a Hub article carries the current campaign video embed (or drop a stale auto-inserted block)."""
    block = render_hub_video_embed(
        video_url=video_url,
        title=title,
        thumbnail=thumbnail,
        series_url=series_url,
        clip_name=clip_name,
        subtitle_name=subtitle_name,
    )
    if not block:
        return strip_hub_video_embed(content)
    if "<!-- outreach-video-start -->" in content:
        return _VIDEO_BLOCK_RE.sub(f"\n\n{block}\n\n", content, count=1).strip()
    vid = youtube_video_id(video_url)
    if vid and youtube_nocookie_embed_url(vid) in content:
        return content
    if video_url and not vid and video_url in content and (not series_url or series_url in content):
        return content
    try:
        meta, body = split_hub_frontmatter(content)
    except ValueError:
        return f"{content.rstrip()}\n\n{block}"
    paragraphs = body.split("\n\n", 1)
    if len(paragraphs) == 2 and paragraphs[0].strip():
        new_body = f"{paragraphs[0].rstrip()}\n\n{block}\n\n{paragraphs[1].lstrip()}"
    elif body.strip():
        new_body = f"{body.rstrip()}\n\n{block}"
    else:
        new_body = block
    if meta is None:
        return new_body
    prefix = content.split("---\n", 2)
    return f"---\n{prefix[1]}---\n\n{new_body.strip()}"


def _hub_slug(title: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:45].strip("-") or "update"


def verify_galaxy_hub_account(account: AccountConfig) -> tuple[bool, str]:
    token = get_github_token(account.env_prefix, "GALAXY_HUB_GITHUB_TOKEN")
    if not token:
        return False, "Missing GitHub token (authenticate via `gh auth login` or set GALAXY_HUB_GITHUB_TOKEN)"
    try:
        perms = GitHubRepo(account.repo, token).permissions()
    except httpx.HTTPError as exc:
        return False, str(exc)
    if not perms.get("push"):
        return False, f"Token does not have push permission on {account.repo}"
    tags_ok = DEFAULT_HUB_LOCAL_PATH.exists()
    return True, f"Ready via {account.repo} (push=True, local TAGS.yaml={'found' if tags_ok else 'fallback'})"


def publish_to_galaxy_hub(
    account: AccountConfig,
    content: str,
    dry_run: bool = False,
    media: list[MediaFile] | None = None,
    authors: list[str] | None = None,
    extra_files: list[tuple[str, Path]] | None = None,
) -> PublishResult:
    now = dt.datetime.now(dt.timezone.utc)
    date_str = now.strftime("%Y-%m-%d")
    # The folder and branch carry the publish date: so must the listing date (not the day it was drafted)
    full_md, meta = parse_or_format_hub_markdown(content, date_str=date_str, authors=authors, force_date=True)
    title = str(meta.get("title", "galaxy-update"))
    slug = _hub_slug(title)
    folder = f"content/news/{now.strftime('%Y')}/{date_str}-{slug}"
    result = PublishResult(
        account_id=account.id, account_name=account.name, platform="galaxy_hub", success=False, content=full_md
    )

    if dry_run:
        return result.model_copy(update={
            "success": True, "dry_run": True, "post_id": f"{folder}/index.md",
            "url": f"https://galaxyproject.org/news/{date_str}-{slug}/",
        })

    token = get_github_token(account.env_prefix, "GALAXY_HUB_GITHUB_TOKEN")
    if not token:
        return result.model_copy(update={"error": "Missing GitHub token for galaxy-hub"})

    gh = GitHubRepo(account.repo, token)
    branch = f"news/{date_str}-{slug}-{now.strftime('%H%M%S')}"
    try:
        gh.create_branch(branch)
        for m in media or []:
            gh.put_file(f"{folder}/{m.name}", m.path.read_bytes(), f"Add image {m.name}", branch)
        for asset_name, asset_path in extra_files or []:
            if asset_path.is_file():
                gh.put_file(f"{folder}/{asset_name}", asset_path.read_bytes(), f"Add asset {asset_name}", branch)
        gh.put_file(f"{folder}/index.md", full_md.encode("utf-8"), f"Add news post: {title}", branch)
        pr_number, pr_url = gh.open_pr(
            title=f"News: {title}",
            head=branch,
            body=(
                f"Galaxy Hub news post drafted and approved in **Outreach Studio**.\n\n"
                f"- **Folder:** `{folder}/`\n"
                f"- **Tease:** {meta.get('tease', '')}\n"
                f"- **Tags:** `{', '.join(meta.get('tags', []))}`\n"
                f"- **Images:** {len(media or [])}"
            ),
        )
    except (httpx.HTTPError, OSError) as exc:
        return result.model_copy(update={"error": str(exc)})
    return result.model_copy(update={"success": True, "post_id": f"PR #{pr_number} ({folder})", "url": pr_url})
