from __future__ import annotations

import datetime as dt
import re
import time

import httpx
import yaml

from outreach_studio.config import AccountConfig
from outreach_studio.publishers import MediaFile, PublishResult
from outreach_studio.publishers.github import GitHubRepo, get_github_token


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


def publish_to_galaxy_social(
    account: AccountConfig, content: str, dry_run: bool = False, media: list[MediaFile] | None = None
) -> PublishResult:
    result = PublishResult(
        account_id=account.id, account_name=account.name, platform="galaxy_social", success=False, content=content
    )
    if dry_run:
        return result.model_copy(update={
            "success": True, "dry_run": True, "post_id": "dry-run-galaxy-social-pr",
            "url": f"https://github.com/{account.repo}/pulls",
        })

    token = get_github_token(account.env_prefix, "GALAXY_SOCIAL_GITHUB_TOKEN")
    if not token:
        return result.model_copy(update={"error": "Missing GitHub token for galaxy-social"})

    now = dt.datetime.now(dt.timezone.utc)
    date_str = now.strftime("%Y-%m-%d")
    words = re.sub(r"[^a-z0-9]+", "-", content.lower()).strip("-")[:32].strip("-") or "post"
    stem = f"{date_str}-{now.strftime('%H%M%S')}-{words}"
    branch = f"outreach/{stem[:40]}"
    post_path = f"posts/{now.strftime('%Y')}/{stem}.md"
    gh = GitHubRepo(account.repo, token)

    try:
        gh.create_branch(branch)
        images = []
        for m in media or []:
            image_path = f"posts/images/{stem}-{m.name}"
            sha = gh.put_file(image_path, m.path.read_bytes(), f"Add image {m.name}", branch)
            # Pin to the commit: the URL keeps working after the branch is merged and deleted
            images.append((f"https://raw.githubusercontent.com/{account.repo}/{sha}/{image_path}", m.alt_text))
        md_text = format_galaxy_social_markdown(content, account.media, images)
        gh.put_file(post_path, md_text.encode("utf-8"), f"Outreach Studio post ({', '.join(account.media)})", branch)
        pr_number, pr_url = gh.open_pr(
            title=f"📢 Outreach Post ({date_str}): {content.splitlines()[0][:60]}",
            head=branch,
            body=(
                f"Post drafted and approved in **Outreach Studio**, targeting `{', '.join(account.media)}`.\n\n"
                f"File: `{post_path}`" + (f"\nImages: {len(images)}" if images else "")
            ),
        )
    except (httpx.HTTPError, OSError) as exc:
        return result.model_copy(update={"error": str(exc)})
    opened = result.model_copy(update={"success": True, "post_id": f"PR #{pr_number}", "url": pr_url})
    if not account.auto_merge:
        return opened
    # The PR exists from here on: report success (a retry would open a duplicate PR), with the merge problem
    time.sleep(1.0)
    try:
        merge = gh.merge_pr(pr_number)
        problem = None if merge.status_code in (200, 201) else f"auto-merge returned {merge.status_code}: {merge.text}"
    except httpx.HTTPError as exc:
        problem = f"auto-merge failed: {exc}"
    if problem:
        return opened.model_copy(update={"post_id": f"PR #{pr_number} (awaiting merge)", "error": f"PR opened ({problem})"})
    return opened
