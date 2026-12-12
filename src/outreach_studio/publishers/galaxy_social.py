from __future__ import annotations

import datetime as dt
import re
import time
from dataclasses import dataclass, field

import httpx
import yaml

from outreach_studio.config import AccountConfig
from outreach_studio.publishers import MediaFile, PublishResult
from outreach_studio.publishers.github import GitHubRepo, get_github_token


@dataclass
class SocialPost:
    """One channel's approved draft, ready to become a galaxy-social post file."""

    account: AccountConfig
    content: str
    media: list[MediaFile] = field(default_factory=list)


def verify_galaxy_social_account(account: AccountConfig) -> tuple[bool, str]:
    token = get_github_token(account.env_prefix, "GALAXY_SOCIAL_GITHUB_TOKEN")
    if not token:
        return False, "Missing GitHub token (set GALAXY_SOCIAL_GITHUB_TOKEN or authenticate `gh auth login`)"
    try:
        perms = GitHubRepo(account.repo, token).permissions()
    except httpx.HTTPError as exc:
        return False, str(exc)
    if not perms.get("push"):
        return False, f"Token does not have push permission on {account.repo}"
    return True, f"Ready via {account.repo} (targets: {', '.join(account.media)}; push=True, auto_merge={account.auto_merge})"


def _alt_for_markdown(alt: str) -> str:
    # galaxy-social parses images with !\[(.*?)\]\((.*?)\): no brackets or newlines in alt text
    return " ".join(alt.replace("[", "(").replace("]", ")").split())


def format_galaxy_social_markdown(content: str, media: list[str], images: list[tuple[str, str]] | None = None) -> str:
    """Post file for usegalaxy-eu/galaxy-social. `images` are (url, alt text), appended as Markdown images."""
    frontmatter = yaml.safe_dump({"media": media}, sort_keys=False).strip()
    text = f"---\n{frontmatter}\n---\n\n{content.strip()}\n"
    if images:
        text += "\n" + "\n".join(f"![{_alt_for_markdown(alt)}]({url})" for url, alt in images) + "\n"
    return text


_LEADING_DATE = re.compile(r"^\s*\d{4}-\d{2}-\d{2}[-_ ]+")


def _slug(text: str, limit: int = 32) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:limit].strip("-")


def _branch_words(label: str, fallback: str) -> str:
    """Words for the branch and file names. A campaign slug opens with its own date, and the stem
    already carries the publish date, so drop that leading date instead of writing it twice."""
    return _slug(_LEADING_DATE.sub("", label)) or _slug(fallback) or "post"


def _headline(content: str) -> str:
    return (content.strip().splitlines() or [""])[0][:60]


def publish_galaxy_social_batch(
    posts: list[SocialPost], label: str = "", dry_run: bool = False
) -> list[PublishResult]:
    """Put every post in one pull request on galaxy-social: one branch, one file per channel.

    The posts must share a repo and an `auto_merge` setting; `label` (the campaign slug) names the
    branch. Returns one result per post, in order — they carry the same PR, so the dashboard, the
    Slack summary and the Markdown report still read one line per channel.

    A batch is all-or-nothing: if the PR cannot be opened, no channel is reported as published, so
    a retry is clean. Once it IS open, every channel is done — retrying would open a second PR.
    """
    if not posts:
        return []
    results = [
        PublishResult(
            account_id=p.account.id,
            account_name=p.account.name,
            platform="galaxy_social",
            success=False,
            content=p.content,
        )
        for p in posts
    ]
    repo = posts[0].account.repo

    if dry_run:
        return [
            r.model_copy(update={
                "success": True, "dry_run": True, "post_id": "dry-run-galaxy-social-pr",
                "url": f"https://github.com/{repo}/pulls",
            })
            for r in results
        ]

    # Channels may carry their own token (env_prefix); any one that can push the shared repo will do
    token = next(
        (t for p in posts if (t := get_github_token(p.account.env_prefix, "GALAXY_SOCIAL_GITHUB_TOKEN"))), None
    )
    if not token:
        return [r.model_copy(update={"error": "Missing GitHub token for galaxy-social"}) for r in results]

    now = dt.datetime.now(dt.timezone.utc)
    date_str = now.strftime("%Y-%m-%d")
    # The campaign names the branch; with no label (a single post) fall back to the post's own words
    words = _branch_words(label, posts[0].content)
    stem = f"{date_str}-{now.strftime('%H%M%S')}-{words}"
    branch = f"outreach/{stem[:40]}"
    gh = GitHubRepo(repo, token)

    try:
        gh.create_branch(branch)
        # One upload per distinct image, however many channels attach it; pinned to the commit so
        # the URL keeps working after the branch is merged and deleted
        urls: dict[str, str] = {}
        for post in posts:
            for m in post.media:
                if m.name in urls:
                    continue
                image_path = f"posts/images/{stem}/{m.name}"
                sha = gh.put_file(image_path, m.path.read_bytes(), f"Add image {m.name}", branch)
                urls[m.name] = f"https://raw.githubusercontent.com/{repo}/{sha}/{image_path}"

        written: list[tuple[SocialPost, str]] = []
        for post in posts:
            acc = post.account
            post_path = f"posts/{now.strftime('%Y')}/{stem}-{acc.id}.md"
            images = [(urls[m.name], m.alt_text) for m in post.media]
            md_text = format_galaxy_social_markdown(post.content, acc.media, images)
            gh.put_file(post_path, md_text.encode("utf-8"), f"Outreach Studio post ({', '.join(acc.media)})", branch)
            written.append((post, post_path))

        many = len(posts) > 1
        body = [
            f"{'Posts' if many else 'Post'} drafted and approved in **Outreach Studio**"
            + (f" for campaign `{label}`." if label else "."),
            "",
        ]
        for post, post_path in written:
            targets = ", ".join(f"`{t}`" for t in post.account.media)
            count = len(post.media)
            images_note = f", {count} image{'s' if count != 1 else ''}" if count else ""
            body.append(f"- **{post.account.name}** → `{post_path}` (targets: {targets}{images_note})")
        if urls:
            body += ["", f"Images: {len(urls)} under `posts/images/{stem}/`."]
        title = (
            f"📢 Outreach Posts ({date_str}): {len(posts)} channels — {_headline(posts[0].content)}"
            if many
            else f"📢 Outreach Post ({date_str}): {_headline(posts[0].content)}"
        )
        pr_number, pr_url = gh.open_pr(title=title, head=branch, body="\n".join(body))
    except (httpx.HTTPError, OSError) as exc:
        return [r.model_copy(update={"error": str(exc)}) for r in results]

    opened = [r.model_copy(update={"success": True, "post_id": f"PR #{pr_number}", "url": pr_url}) for r in results]
    if not all(p.account.auto_merge for p in posts):
        return opened
    # The PR exists from here on: report success (a retry would open a duplicate PR), with the merge problem
    time.sleep(1.0)
    try:
        merge = gh.merge_pr(pr_number)
        problem = None if merge.status_code in (200, 201) else f"auto-merge returned {merge.status_code}: {merge.text}"
    except httpx.HTTPError as exc:
        problem = f"auto-merge failed: {exc}"
    if problem:
        return [
            r.model_copy(update={"post_id": f"PR #{pr_number} (awaiting merge)", "error": f"PR opened ({problem})"})
            for r in opened
        ]
    return opened


def publish_to_galaxy_social(
    account: AccountConfig, content: str, dry_run: bool = False, media: list[MediaFile] | None = None
) -> PublishResult:
    """One channel on its own: a batch of one."""
    posts = [SocialPost(account=account, content=content, media=list(media or []))]
    return publish_galaxy_social_batch(posts, dry_run=dry_run)[0]
