from __future__ import annotations

import argparse
import datetime as dt
import getpass
import os
import re
import sys
import urllib.parse
from pathlib import Path

from dotenv import load_dotenv
from rich.console import Console
from rich.markup import escape
from rich.panel import Panel
from rich.table import Table

# Before the package imports: some modules read env at import time (GALAXY_HUB_PATH), and the
# user-* commands must see OUTREACH_USERS_FILE from .env just like `serve` does
load_dotenv(override=False)

from outreach_studio import auth  # noqa: E402
from outreach_studio.campaign import (  # noqa: E402
    CAMPAIGNS_DIR,
    Campaign,
    approval_problems,
    create_campaign_draft,
    format_markdown_report,
    item_length,
    publish_campaign,
)
from outreach_studio.config import StudioConfig  # noqa: E402
from outreach_studio.generator import LLMError, progress_to, reads_scanned_pdfs  # noqa: E402
from outreach_studio.publishers import PublishResult  # noqa: E402
from outreach_studio.publishers.galaxy_hub import hub_author_problems, verify_galaxy_hub_account  # noqa: E402
from outreach_studio.publishers.galaxy_notification import (  # noqa: E402
    has_galaxy_admin_credentials,
    verify_galaxy_notification_account,
)
from outreach_studio.publishers.galaxy_social import verify_galaxy_social_account  # noqa: E402
from outreach_studio.publishers.linkedin import (  # noqa: E402
    build_linkedin_oauth_url,
    exchange_linkedin_code,
    linkedin_token_expiry,
    resolve_linkedin_author_urn,
    verify_linkedin_account,
)
from outreach_studio.publishers.twitter import (  # noqa: E402
    finish_twitter_pin_oauth,
    start_twitter_pin_oauth,
    verify_twitter_account,
)

from outreach_studio.sources import SourceError, read_sources  # noqa: E402

console = Console()


def _split_list(raw: str | None) -> list[str]:
    return [x.strip().lstrip("@") for x in (raw or "").split(",") if x.strip().lstrip("@")]


def _print_results(results: list[PublishResult]) -> None:
    for res in results:
        status_badge = (
            "[yellow]DRY RUN[/yellow]"
            if res.dry_run
            else ("[green]PUBLISHED[/green]" if res.success else "[red]FAILED[/red]")
        )
        subtitle = f"chars: {len(res.content)}"
        if res.url:
            subtitle += f" | {res.url}"
        if res.error:
            subtitle += f" | error: {res.error}"
        console.print(
            Panel(
                escape(res.content),
                title=f"[bold]{res.account_id}[/bold] ({escape(res.account_name)}) — {status_badge}",
                subtitle=escape(subtitle),
                expand=False,
            )
        )


def cmd_draft(args: argparse.Namespace) -> int:
    cfg = StudioConfig.load(args.config)
    selected = cfg.select_accounts(args.accounts)
    authors = _split_list(args.authors)
    files, links = [], []
    for src in args.source or []:
        if re.match(r"^https?://", src):
            links.append(src)
        else:
            path = Path(src).expanduser()
            if not path.is_file():
                console.print(f"[red]No such source file:[/red] {escape(src)}")
                return 2
            files.append((path.name, path.read_bytes()))
    try:
        sources = read_sources(files, links, scanned_ok=args.mock_llm or reads_scanned_pdfs())
    except SourceError as exc:
        console.print(f"[red]Source:[/red] {escape(str(exc))}")
        return 2
    if authors and any(a.platform == "galaxy_hub" for a in selected):
        for problem in hub_author_problems(authors):
            console.print(f"[yellow]Hub authors:[/yellow] {escape(problem)} (approval is blocked until fixed)")
    with progress_to(
        lambda stage: console.print(f"[dim]{escape(stage)}[/dim]"),
        warn=lambda text: console.print(f"[yellow]Warning:[/yellow] {escape(text)}"),
    ):
        campaign = create_campaign_draft(
            prompt=args.prompt,
            accounts=selected,
            url=args.url,
            mock_llm=args.mock_llm,
            created_by=getpass.getuser(),
            authors=authors or None,
            sources=sources,
            video_url=args.video_url,
            video_title=args.video_title or "",
            video_series_url=args.video_series_url or "",
        )
    for item in campaign.items.values():
        if not item.enabled:
            continue
        console.print(
            Panel(
                escape(item.content),
                title=f"[bold cyan]{item.account_id}[/bold cyan] ({escape(item.account_name)}) — [yellow]DRAFT[/yellow]",
                subtitle=f"platform: {item.platform} | chars: {item_length(item)}/{item.max_length}",
                expand=False,
            )
        )
    console.print(
        f"\n[bold green]Campaign saved![/bold green] Review it in the dashboard (/c/{campaign.slug}) "
        "or run `uv run outreach approve` to publish to all channels."
    )
    return 0


def cmd_approve(args: argparse.Namespace) -> int:
    cfg = StudioConfig.load(args.config)
    path = Path(args.campaign_file) if args.campaign_file else CAMPAIGNS_DIR / "current.json"
    # Images and the saved result live next to the campaign file
    campaigns_dir = path.resolve().parent
    campaign = Campaign.load(path)
    if path.name == "current.json":
        # A copy made by the last `outreach draft`; the campaign's own file has any later (dashboard) edits
        campaign = Campaign.load_slug(campaign.slug, campaigns_dir)
    console.print(f"Campaign [bold]{escape(campaign.slug)}[/bold]: {escape(' '.join(campaign.prompt.split())[:100])}")
    problems = approval_problems(campaign, include_broadcast=args.dry_run or args.broadcast)
    if problems:
        console.print(f"[red]Campaign '{campaign.slug}' can't be approved yet:[/red]")
        for p in problems:
            console.print(f"  - {escape(p)}")
        return 1
    # Busy like a dashboard job: a running dashboard refuses edits and a second approval meanwhile
    campaign.busy = "Publishing… (CLI)"
    campaign.save(campaigns_dir)
    try:
        results = publish_campaign(
            campaign,
            cfg,
            dry_run=args.dry_run,
            approved_by=getpass.getuser(),
            campaigns_dir=campaigns_dir,
            include_broadcast=args.broadcast,
        )
    finally:
        campaign.busy = None
        campaign.save(campaigns_dir)
    _print_results(results)
    skipped_bcast = [
        i.account_id
        for i in campaign.items.values()
        if i.enabled and not i.published and i.platform == "galaxy_notification" and not args.dry_run and not args.broadcast
    ]
    if skipped_bcast:
        console.print(
            f"[yellow]Skipped broadcast channel(s) {', '.join(skipped_bcast)}:[/yellow] "
            "Galaxy broadcasts are never auto-published; publish from the dashboard card, export JSON/curl, or pass --broadcast."
        )
    if args.markdown_out:
        Path(args.markdown_out).write_text(format_markdown_report(results), encoding="utf-8")
    failures = [r for r in results if not r.success]
    return 1 if failures else 0


def cmd_serve(args: argparse.Namespace) -> int:
    from outreach_studio import web

    cfg = StudioConfig.load(args.config)
    return web.serve(
        cfg,
        host=args.host,
        port=args.port,
        mock_llm=args.mock_llm,
        allow_unconfigured_oauth=args.allow_unconfigured_oauth,
    )


def cmd_user_add(args: argparse.Namespace) -> int:
    role = "approver" if args.approver else "editor"
    try:
        handle = auth.normalize_login(args.github_handle)
        previous = auth.get_role(handle)
        auth.add_user(handle, role)
    except ValueError as exc:
        console.print(f"[red]{escape(str(exc))}[/red]")
        return 1
    if previous is None:
        action = "Added"
    elif previous == role:
        action = "Already listed:"
    else:
        action = f"Changed {previous} ->"
    console.print(f"[green]{action} {role} '{handle}'[/green] ({auth.users_file()})")
    return 0


def cmd_user_remove(args: argparse.Namespace) -> int:
    handle = args.github_handle.strip().lstrip("@").lower()
    if not auth.remove_user(handle):
        console.print(f"[red]No such user '{escape(handle)}'[/red]")
        return 1
    console.print(f"[green]Removed '{handle}'[/green] (their open sessions end on their next request)")
    if not any(u["role"] == "approver" for u in auth.load_users().values()):
        console.print("[yellow]No approvers left: nobody can publish from the dashboard.[/yellow]")
    return 0


def cmd_user_list(args: argparse.Namespace) -> int:
    users = auth.load_users()
    if not users:
        console.print(f"No users in {auth.users_file()}. Add one: uv run outreach user-add <github_handle> --approver")
        return 0
    table = Table(title="Dashboard users")
    table.add_column("GitHub handle", style="bold cyan")
    table.add_column("Role")
    for login in sorted(users):
        table.add_row(login, users[login]["role"])
    console.print(table)
    console.print(f"[dim]{auth.users_file()}[/dim]")
    return 0


def _expiry_text(expires_at: int | None) -> str:
    if not expires_at:
        return ""
    when = dt.datetime.fromtimestamp(expires_at, dt.timezone.utc)
    days = (when - dt.datetime.now(dt.timezone.utc)).days
    return f"token expires {when:%Y-%m-%d} ({days} days)"


def cmd_auth_check(args: argparse.Namespace) -> int:
    cfg = StudioConfig.load(args.config)
    table = Table(title="Outreach Studio — Channel & Account Verification")
    table.add_column("Channel ID", style="bold cyan")
    table.add_column("Platform")
    table.add_column("Env Prefix")
    table.add_column("Status")
    table.add_column("Details")

    all_ok = True
    for acc in cfg.accounts.values():
        if not acc.enabled:
            table.add_row(acc.id, acc.platform, acc.env_prefix, "[dim]DISABLED[/dim]", "Disabled in accounts.yaml")
            continue
        if acc.platform == "twitter":
            ok, msg = verify_twitter_account(acc)
        elif acc.platform == "galaxy_social":
            ok, msg = verify_galaxy_social_account(acc)
        elif acc.platform == "galaxy_hub":
            ok, msg = verify_galaxy_hub_account(acc)
        elif acc.platform == "galaxy_notification":
            ok, msg = verify_galaxy_notification_account(acc)
            if not ok and not has_galaxy_admin_credentials(acc):
                table.add_row(acc.id, acc.platform, acc.env_prefix, "[yellow]EXPORT ONLY[/yellow]", escape(msg))
                continue
        else:
            ok, msg = verify_linkedin_account(acc)
            expiry = linkedin_token_expiry(acc)
            if expiry and not expiry["active"]:
                ok, msg = False, f"{msg}; token {expiry['status']}"
            elif expiry:
                msg = f"{msg}; {_expiry_text(expiry['expires_at'])}".rstrip("; ")
        if not ok:
            all_ok = False
        status_str = "[green]OK[/green]" if ok else "[red]MISSING / INVALID[/red]"
        table.add_row(acc.id, acc.platform, acc.env_prefix, status_str, escape(msg))

    console.print(table)

    client_id, client_secret, public = auth.oauth_settings()
    users = auth.load_users()
    approvers = sorted(u for u, e in users.items() if e["role"] == "approver")
    if client_id and client_secret and public:
        console.print(f"Dashboard login: GitHub OAuth app set, callback {auth.redirect_uri(public)}")
    else:
        console.print(
            "[yellow]Dashboard login: set GITHUB_OAUTH_CLIENT_ID, GITHUB_OAUTH_CLIENT_SECRET and OUTREACH_PUBLIC_URL in .env[/yellow]"
        )
    console.print(f"Dashboard users: {len(users)} ({len(approvers)} approver(s): {', '.join(approvers) or 'none'})")
    console.print(
        "Slack notifications: "
        + ("webhook set" if (os.getenv("SLACK_WEBHOOK_URL") or "").strip() else "[yellow]SLACK_WEBHOOK_URL not set[/yellow]")
    )
    return 0 if all_ok else 1


def cmd_twitter_oauth(args: argparse.Namespace) -> int:
    StudioConfig.load(args.config)
    api_key = args.api_key or os.getenv("TWITTER_1_API_KEY") or ""
    api_secret = args.api_secret or os.getenv("TWITTER_1_API_SECRET") or ""
    if not api_key or not api_secret:
        console.print("[red]Provide --api-key and --api-secret or set TWITTER_1_API_KEY / TWITTER_1_API_SECRET in .env[/red]")
        return 1

    auth_url, req_token, req_secret = start_twitter_pin_oauth(api_key, api_secret)
    console.print("\n[bold green]1. Open this URL in a browser logged into your SECOND Twitter/X account:[/bold green]")
    console.print(f"   {auth_url}\n")
    pin = input("2. Authorize the app and paste the 7-digit PIN here: ").strip()
    tokens = finish_twitter_pin_oauth(api_key, api_secret, req_token, req_secret, pin)
    console.print("\n[bold cyan]Success! Add these to your .env:[/bold cyan]")
    console.print(f"TWITTER_2_API_KEY={api_key}")
    console.print(f"TWITTER_2_API_SECRET={api_secret}")
    console.print(f"TWITTER_2_ACCESS_TOKEN={tokens.get('oauth_token', '')}")
    console.print(f"TWITTER_2_ACCESS_TOKEN_SECRET={tokens.get('oauth_token_secret', '')}")
    console.print(f"# Authenticated screen_name: @{tokens.get('screen_name', '')}")
    return 0


def cmd_linkedin_oauth(args: argparse.Namespace) -> int:
    StudioConfig.load(args.config)
    client_id = args.client_id or os.getenv("LINKEDIN_CLIENT_ID") or ""
    client_secret = args.client_secret or os.getenv("LINKEDIN_CLIENT_SECRET") or ""
    if not client_id or not client_secret:
        console.print("[red]Provide --client-id and --client-secret or set LINKEDIN_CLIENT_ID / LINKEDIN_CLIENT_SECRET in .env[/red]")
        return 1

    redirect_uri = f"http://localhost:{args.port}/callback"
    url = build_linkedin_oauth_url(client_id=client_id, redirect_uri=redirect_uri)
    console.print(
        f"\n[bold green]1. Make sure '{redirect_uri}' is added under Authorized Redirect URLs in your LinkedIn App Auth tab.[/bold green]"
    )
    console.print("[bold green]2. Open this URL in the browser logged into the target LinkedIn account:[/bold green]")
    console.print(f"   {url}\n")
    raw_input = input(
        f"3. After clicking Allow, paste the full redirected {redirect_uri}?code=... URL (or just the code): "
    ).strip()

    if "code=" in raw_input:
        parsed = urllib.parse.urlsplit(raw_input)
        qs = dict(urllib.parse.parse_qsl(parsed.query))
        code = qs.get("code", "")
    else:
        code = raw_input

    if not code:
        console.print("[red]Failed to parse authorization code.[/red]")
        return 1

    token_data = exchange_linkedin_code(client_id, client_secret, code, redirect_uri=redirect_uri)
    access_token = token_data["access_token"]
    urn, info = resolve_linkedin_author_urn(access_token)
    prefix = args.env_prefix.upper()
    console.print(f"\n[bold cyan]Success ({info})! Add these to your .env:[/bold cyan]")
    console.print(f"{prefix}_ACCESS_TOKEN={access_token}")
    if urn:
        console.print(f"{prefix}_AUTHOR_URN={urn}")
    expires_in = token_data.get("expires_in")
    if expires_in:
        expires = dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=int(expires_in))
        console.print(
            f"# Token expires {expires:%Y-%m-%d} (in {int(expires_in) // 86400} days); "
            "re-run this command before then (the dashboard warns ~7 days ahead)."
        )
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="outreach",
        description="Outreach Studio: Prompt-driven Galaxy Hub news & multi-account social media studio",
    )
    parser.add_argument("--config", default=None, help="Path to accounts.yaml")
    sub = parser.add_subparsers(dest="command", required=True)

    p_draft = sub.add_parser("draft", help="Generate a multi-channel campaign draft (Galaxy Hub + X + LinkedIn)")
    p_draft.add_argument("prompt", help="Subject or prompt describing the news item")
    p_draft.add_argument("--url", default=None, help="Optional URL to include")
    p_draft.add_argument("--accounts", default="all", help="Channels to include (default: all)")
    p_draft.add_argument("--authors", default=None, help="Galaxy Hub authors, comma-separated GitHub handles")
    p_draft.add_argument(
        "--source",
        action="append",
        help="File (PDF, .docx, .txt, .md) or web page the AI reads for details; repeatable, never published",
    )
    p_draft.add_argument("--video-url", default=None, help="Optional YouTube or video URL to embed/link")
    p_draft.add_argument("--video-title", default=None, help="Optional video episode title or caption")
    p_draft.add_argument(
        "--video-series-url",
        default=None,
        help="Optional video series page URL (e.g. /this-galactic-life/)",
    )
    p_draft.add_argument("--mock-llm", action="store_true", help="Use deterministic template generator")
    p_draft.set_defaults(func=cmd_draft)

    p_approve = sub.add_parser("approve", help="Approve and publish the current drafted campaign to all channels")
    p_approve.add_argument("--campaign-file", default=None, help="Path to campaign JSON (default: campaigns/current.json)")
    p_approve.add_argument("--dry-run", action="store_true", help="Test publishing without sending to live APIs")
    p_approve.add_argument(
        "--broadcast",
        action="store_true",
        help="Also publish galaxy_notification to /api/notifications/broadcast (skipped by default)",
    )
    p_approve.add_argument("--markdown-out", default=None, help="Write Markdown publication report to file")
    p_approve.set_defaults(func=cmd_approve)

    p_serve = sub.add_parser("serve", help="Run the review dashboard (Sign in with GitHub; create, edit, chat, approve)")
    p_serve.add_argument("--host", default="127.0.0.1", help="Interface to bind (default: 127.0.0.1; expose via tailscale serve)")
    p_serve.add_argument("--port", type=int, default=8787, help="Port to listen on (default: 8787)")
    p_serve.add_argument("--mock-llm", action="store_true", help="Use deterministic template generator")
    p_serve.add_argument(
        "--allow-unconfigured-oauth",
        action="store_true",
        help="Start the dashboard even when GITHUB_OAUTH_CLIENT_ID/SECRET are not set yet (shows 503 setup note on /auth/github)",
    )
    p_serve.set_defaults(func=cmd_serve)

    p_uadd = sub.add_parser("user-add", help="Allowlist a GitHub handle for the dashboard (or change its role)")
    p_uadd.add_argument("github_handle")
    p_uadd.add_argument("--approver", action="store_true", help="Allow publishing (default role: editor)")
    p_uadd.set_defaults(func=cmd_user_add)

    p_urm = sub.add_parser("user-remove", help="Remove a GitHub handle from the dashboard allowlist")
    p_urm.add_argument("github_handle")
    p_urm.set_defaults(func=cmd_user_remove)

    p_uls = sub.add_parser("user-list", help="List dashboard users and roles")
    p_uls.set_defaults(func=cmd_user_list)

    p_auth = sub.add_parser("auth-check", help="Verify credentials for Galaxy Hub, X, LinkedIn, and galaxy-social")
    p_auth.set_defaults(func=cmd_auth_check)

    p_tw = sub.add_parser("twitter-oauth", help="Authorize a 2nd Twitter/X account via 3-legged OAuth PIN flow")
    p_tw.add_argument("--api-key", default=None, help="X App Consumer Key (defaults to TWITTER_1_API_KEY)")
    p_tw.add_argument("--api-secret", default=None, help="X App Consumer Secret (defaults to TWITTER_1_API_SECRET)")
    p_tw.set_defaults(func=cmd_twitter_oauth)

    p_li = sub.add_parser("linkedin-oauth", help="Obtain a LinkedIn OAuth 2.0 Access Token & Author URN")
    p_li.add_argument("--client-id", default=None, help="LinkedIn App Client ID")
    p_li.add_argument("--client-secret", default=None, help="LinkedIn App Client Secret")
    p_li.add_argument("--env-prefix", default="LINKEDIN_1", help="Env prefix to print (default: LINKEDIN_1)")
    p_li.add_argument("--port", type=int, default=8765, help="Local callback port (default: 8765)")
    p_li.set_defaults(func=cmd_linkedin_oauth)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except LLMError as exc:
        console.print(f"[red]LLM error:[/red] {escape(str(exc))}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
