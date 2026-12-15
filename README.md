# Outreach Studio

Prompt-driven outreach for the Galaxy Project. One prompt produces a Galaxy Hub news article plus a distinct post for each social channel. The team reviews the drafts on a web dashboard, edits them by hand or through a shared AI chat, adds images and source documents, and an approver publishes.

- [How it works](#how-it-works)
- [Team Quickstart](TEAM_QUICKSTART.md)
- [Channels](#channels)
- [Requirements](#requirements)
- [Setup](#setup)
- [Configuration](#configuration)
- [Users and roles](#users-and-roles)
- [Using the dashboard](#using-the-dashboard)
- [Who writes the text](#who-writes-the-text)
- [Publishing](#publishing)
- [CLI](#cli)
- [Data and storage](#data-and-storage)
- [Security](#security)
- [Development](#development)
- [Troubleshooting](#troubleshooting)

## How it works

```
prompt + files ──► generator ──► one draft per channel ──► dashboard ──► approve ──► publishers
 (sources,          (Gemini via agy,   (Hub article,          (edit, chat,            (Hub PR, galaxy-social
  images)            or Claude, ...)    LinkedIn, Bluesky…)    images, alt text)        PRs, LinkedIn API)
```

1. Someone opens **New campaign**, writes a prompt (what to say, links, people to credit), attaches files (PDFs, Word, text, web pages, images), picks channels and Hub authors.
2. A background job drafts every channel at once. With Gemini, four agents write, critique, rewrite and style-edit the drafts in the author's voice.
3. The team edits the drafts, asks the AI in a shared chat for changes, assigns images to channels and checks alt text.
4. An approver clicks **Approve & publish**. The approval checklist blocks anything broken (too long, empty, unchecked alt text, unknown Hub authors). Each channel publishes independently; a failed one can be retried without re-posting the others.

## Channels

Channels are defined in `accounts.yaml`:

| ID | Destination | How it publishes |
| :--- | :--- | :--- |
| `galaxy_hub` | galaxyproject.org/news | PR to `galaxyproject/galaxy-hub` (no auto-merge) |
| `linkedin_1` | personal LinkedIn | LinkedIn Posts API, up to 20 images |
| `linkedin_2` | Galaxy Project LinkedIn page | PR to `usegalaxy-eu/galaxy-social` (no auto-merge) |
| `gs_linkedin_brc` | BRC Analytics LinkedIn page | galaxy-social PR |
| `gs_bluesky_galaxy`, `gs_mastodon_galaxy` | Galaxy Project Bluesky, Mastodon (mstdn.science) | galaxy-social PR |
| `gs_mastodon_freiburg`, `gs_matrix_eu` | Galaxy Europe Mastodon (bawü.social), Matrix announcements room | galaxy-social PR |
| `gs_bluesky_brc`, `gs_mastodon_brc` | BRC Analytics Bluesky, Mastodon | galaxy-social PR |
| `gs_bluesky_vgp`, `gs_mastodon_vgp` | Vertebrate Genomes Project Bluesky, Mastodon | galaxy-social PR |
| `galaxy_notification` | Galaxy in-app broadcast (`/api/notifications/broadcast`) | JSON/curl export + approver-gated API POST (never auto-published) |

Every galaxy-social channel is one plugin from that repo's `plugins.yml` (`media` in `accounts.yaml`) and gets its own draft; a campaign's galaxy-social channels then share ONE pull request, one post file each (`combine_prs: false` keeps a channel on its own). The new-campaign form shows the channels as a grid, who posts (`group`) by where; only the Hub, personal LinkedIn and Galaxy Project LinkedIn are ticked by default (`preselect`).

X (`twitter_1`, `twitter_2`) is disabled: its API credits ran out on 2026-10-30. Its publisher still uses OAuth 1.0a, which X drops on 2027-01-01, so it needs an OAuth 2.0 migration before it is turned back on.

Each entry in `accounts.yaml` has:

| Field | Meaning |
| :--- | :--- |
| `platform` | `galaxy_hub`, `galaxy_social`, `linkedin` or `twitter` |
| `name`, `group` | label on the dashboard; `group` is who posts (a row of the channel grid) |
| `env_prefix` | prefix of this channel's credentials in `.env` (e.g. `LINKEDIN_1`) |
| `enabled`, `preselect` | channel on/off; ticked by default on the new-campaign form |
| `max_length` | character limit the drafts must respect (X counts URLs as 23) |
| `persona` | instructions to the AI for this channel's voice, length and structure |
| `repo`, `media`, `auto_merge` | galaxy-social / Hub only: target repo, galaxy-social plugin names, merge the PR automatically |
| `combine_prs` | galaxy-social only: share one PR with the campaign's other galaxy-social channels (default `true`) |

## Requirements

- Python 3.10+ and [uv](https://docs.astral.sh/uv/)
- `pdftotext` and `pdfimages` (poppler-utils) for PDF sources and the figures in them
- `gh` (GitHub CLI), logged in, for Galaxy Hub and galaxy-social PRs (or a token in `.env`)
- `agy` (Antigravity CLI, Gemini): writes text and drafts image alt text natively (or `claude` CLI as fallback)
- `agy` (Antigravity CLI), optional: Gemini writes the text when `OUTREACH_LLM_PROVIDER=agy`
- A checkout of [nekrut/writing](https://github.com/nekrut/writing) (`OUTREACH_STYLE_PATH`) for the writing rules and linter
- A checkout of [galaxyproject/galaxy-hub](https://github.com/galaxyproject/galaxy-hub) (`GALAXY_HUB_PATH`) to validate Hub authors and tags
- Tailscale with MagicDNS and HTTPS certificates, to reach the dashboard from other machines

## Setup

```bash
uv sync
cp .env.example .env            # fill in credentials (see comments in the file); keep it mode 600
claude                          # log in once
gh auth login                   # token for Galaxy Hub / galaxy-social PRs
uv run outreach user-add <github_handle> --approver
uv run outreach auth-check      # channels, dashboard login, Slack
```

**GitHub sign-in.** Create an OAuth app (github.com/settings/developers; later under the Galaxy org, only `.env` changes):

- Homepage URL: `https://outreach.example.ts.net`
- Callback URL: `https://outreach.example.ts.net/auth/callback`

Put its client ID and secret in `GITHUB_OAUTH_CLIENT_ID` / `GITHUB_OAUTH_CLIENT_SECRET`, and set `OUTREACH_PUBLIC_URL=https://outreach.example.ts.net`. No scopes are requested; GitHub only tells us the handle.

**Tailscale.** The server listens on `127.0.0.1:8787` only. Expose it on the tailnet with HTTPS:

```bash
tailscale serve --bg 8787
uv run outreach serve           # keep running (tmux/systemd)
```

Colleagues: share the machine with them (Tailscale admin console → Machines → your server → Share), allowlist their GitHub handle, and send them the URL.

**Slack.** Create an incoming webhook and set `SLACK_WEBHOOK_URL`. Messages go out when drafts are ready, after publishing (with links), on failures, and ~7 days before the LinkedIn token expires.

**Gemini.** To write with Gemini on your subscription, see [Who writes the text](#who-writes-the-text).

## Configuration

All settings live in `.env` (gitignored; `.env.example` documents every variable). The main ones:

| Variable | Purpose |
| :--- | :--- |
| `GITHUB_OAUTH_CLIENT_ID`, `GITHUB_OAUTH_CLIENT_SECRET` | dashboard sign-in (GitHub OAuth app) |
| `OUTREACH_PUBLIC_URL` | URL people open; also used for links in Slack and secure cookies |
| `OUTREACH_USERS_FILE` | allowlist location (default `users.json` in the repo) |
| `SLACK_WEBHOOK_URL` | Slack notifications (optional) |
| `OUTREACH_LLM_PROVIDER` | `auto` (default: the `claude` CLI), `claude-cli`, `agy`, `anthropic`, `openai`, `gemini` |
| `OUTREACH_LLM_MODEL`, `OUTREACH_LLM_EFFORT` | model override; agy reasoning effort (default `high`) |
| `OUTREACH_AGY_AUTH`, `OUTREACH_AGY_HOME` | agy billing (`subscription` or `api-key`) and its private HOME |
| `ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, `GEMINI_API_KEY` | API keys for the API providers; `GEMINI_API_KEY` is also agy's fallback |
| `OUTREACH_STYLE_PATH` | checkout of the `writing` repo (rules and linter) |
| `GALAXY_HUB_PATH` | local galaxy-hub checkout (authors, organisations, tags) |
| `GALAXY_HUB_GITHUB_TOKEN`, `GALAXY_SOCIAL_GITHUB_TOKEN` | GitHub tokens for the PRs; empty = `gh auth token` |
| `LINKEDIN_1_ACCESS_TOKEN`, `LINKEDIN_1_AUTHOR_URN` | personal LinkedIn posting (`outreach linkedin-oauth`) |
| `LINKEDIN_CLIENT_ID`, `LINKEDIN_CLIENT_SECRET` | token renewal and the expiry reminder |
| `TWITTER_*` | X credentials (X is disabled) |

## Users and roles

```bash
uv run outreach user-add <github_handle>              # editor
uv run outreach user-add <github_handle> --approver   # or change role
uv run outreach user-remove <github_handle>
uv run outreach user-list
```

The allowlist is `users.json` (gitignored, mode 600). Changes apply on the next request; removed users are signed out.

- **Editors:** create campaigns, edit, chat with the AI, upload files, archive.
- **Approvers:** everything editors do, plus Approve & publish and Retry.

## Using the dashboard

1. **New campaign:** prompt (key facts, links, people to credit), optional link to put in the posts, optional files (below), channels, Hub authors (default: you). Clicking the authors field lists everyone in the local Hub checkout's `CONTRIBUTORS.yaml` and `ORGANISATIONS.yaml` by name; type to filter by name or ID, Enter adds the first match, × removes. Without a checkout it is a plain comma-separated field of contributor IDs (usually GitHub handles). Approval is blocked while an author isn't in the local Hub checkout's `CONTRIBUTORS.yaml` or `ORGANISATIONS.yaml` (`GALAXY_HUB_PATH`), because the Hub's CI rejects the article; `git pull` there after someone is added. Drafts generate in the background; Slack says when they are ready.
2. **Files** is one upload for everything a campaign uses: images for the posts, and sources, the documents and web pages the AI reads for the details (a manuscript, a conference program, an abstract book). It is on the New campaign form and on the campaign page, where files can be added and removed at any time. The prompt says what to write about and which image goes where; images it doesn't mention wait in Files, on no channel.
   - **Sources:** up to 5 documents (PDF, Word .docx, text, Markdown; 20 MB each) and 5 web pages, about 1M characters of text in all. PDFs are read with `pdftotext`. A scanned PDF without a text layer is read page by page by Gemini, so it needs `OUTREACH_LLM_PROVIDER=agy`. Only public web pages are fetched; a page built by JavaScript has little text, so save it as PDF and upload that (a bioRxiv `.full.pdf` link works). Sources are never published. Files lists each one with a download link, a preview of the text the AI reads, and Remove. Every draft and every chat turn uses them; adding one reruns nothing, so ask the chat to use it ("add the Galaxy posters from the new PDF").
   - **A prompt that says "the uploaded manuscript" needs the manuscript in Files.** Without it the AI has only the prompt to work from.
3. **Edit by hand:** every channel shows a preview next to its text, with a live character count (X counts URLs as 23).
4. **Chat with the AI:** one shared thread per campaign. The AI remembers earlier turns, and any turn may change any draft; the chat shows which channels changed. With Gemini each turn runs the full four-agent pipeline, so it takes minutes, not seconds.
5. **Images:** add them in Files (PNG/JPEG/GIF, max 5 MB, 20 per campaign). Each image shows a button per channel: click one to put the image on that channel or take it off, or tell the AI in the chat ("use the group photo on LinkedIn and the Hub"). The AI drafts alt text when an image is added, before any AI turn, so the AI knows what each image shows. The alt text is shared by every channel; a person must edit or confirm it ("Alt text checked") before approval, for images on a channel. A Hub image goes in the article as an `![alt](file)` line, at the end when added by button; move the line to place it. Typing such a line into the article puts that image on the Hub too. An image in a published post can't be removed. Campaigns from before Files had images per channel; they move into Files the first time the campaign is opened.
6. **Images already published elsewhere:** Files has a second box, next to the upload, for images that exist somewhere already. Paste one of:
   - a **Galaxy Hub news post** that is merged: its address (`https://galaxyproject.org/news/2026-11-10-ai4social/`) or just its folder (`2026-11-10-ai4social`). It is read from the local Hub checkout (`GALAXY_HUB_PATH`) when that has the post, and otherwise from the post as galaxyproject.org publishes it (only the post's own images, never the site's logos), so a server without a checkout, or with one that hasn't pulled a post merged today, still gets them. The alt text the post wrote comes with each image, so the AI doesn't have to guess it.
   - a **web page**: every image it shows is offered, with the alt text the page gave it.
   - **one image address**, when you already have the link.

   A PDF or Word document in Files also gets an **Import images** button, which pulls the figures out of it (`pdfimages` for a PDF, `word/media/` for a .docx; anything under 150px is skipped as a logo or a rule).

   Nothing is taken in by the click: the images are listed first, and you tick the ones you want. A Hub post is Galaxy's own, so its images start ticked. Everything else starts unticked and needs a second box — *these images may be republished by the Galaxy Project* — because importing them puts them in a Hub pull request and on the social accounts. Imported images land in Files on no channel, like an upload.
7. **Approve:** the checklist lists what blocks approval (empty or too-long drafts, missing or unchecked alt text, unplaced Hub images, unknown Hub authors). Approve publishes immediately. A failed channel shows its error and a Retry button while the others still go out. Channels already published are never re-posted.
8. **Archive** hides finished campaigns from the list (the archived view still shows them; unarchive any time).

Every edit, chat turn, upload and approval is recorded with the user's handle in the campaign's history.

## Who writes the text

`OUTREACH_LLM_PROVIDER` picks the model. The default (`auto`) is the local `claude` CLI on this machine's Claude login; the API providers need their key in `.env`. Set `OUTREACH_LLM_PROVIDER=agy` to run the Gemini multi-agent pipeline.

**Gemini through agy** (`OUTREACH_LLM_PROVIDER=agy`): Gemini 4 Hydrogen at high effort runs the whole job as four agents, defined in `src/outreach_studio/agy_agents/`. An editor agent has

1. a **writer** draft every channel (`work/draft.json`),
2. a **critic** review the draft against the prompt, the sources and your writing skill (`work/critique.md`),
3. the writer **rewrite** it from the critique (`work/rewrite.json`), and
4. a **style editor** apply your writing skill sentence by sentence and run your linter until it is clean (`work/final.json`).

The dashboard's job label shows which step is running (1/4 to 4/4). A run takes 10 to 60 minutes, longer with big sources: the writer and the critic read every source in full, 46 KB per call (a 280-page abstract book took the writer 17 minutes).

- **Time limit:** 60 minutes plus 4 seconds per 1,000 characters of sources (10 seconds per scanned page).
- **Partial runs are kept:** if Gemini stops early (time limit, a dropped connection, an error), the app keeps the last step it saved and the chat says which steps were skipped. Only a run that saved nothing fails.
- **Sandbox:** each run happens in a throwaway folder holding the task, the agents, the sources and a *copy* of `git/writing`. agy auto-approves edits inside its workspace in print mode, so it never gets the real repo; `--sandbox` blocks everything outside the folder, and the linter is the only shell command it may run.
- **Billing:** to run on your Gemini subscription, sign agy's private HOME in to your Google account once from a desktop terminal (`HOME=~/.cache/outreach-studio/agy-home agy`, then `/exit`; agy keeps the sign-in in the desktop keyring) and set `OUTREACH_AGY_AUTH=subscription`. A sign-in made over SSH is saved as a file in that folder and is used without the setting. If the subscription is out of quota or its sign-in fails, the call reruns on `GEMINI_API_KEY` when one is set. `OUTREACH_AGY_AUTH=api-key` uses only the key. Check quota with `HOME=~/.cache/outreach-studio/agy-home agy -p /usage` from a desktop terminal.

agy uses its own settings and sign-in in `~/.cache/outreach-studio/agy-home`, so your interactive agy setup is untouched. Both post text and image alt text run through the active provider (`agy` / Gemini, `gemini`, or `claude-cli`); providers without wired image input fall back to the `claude` CLI. The dashboard shows which model writes.

**Writing style:** the AI writes in your voice using the rules in `git/writing` (`OUTREACH_STYLE_PATH`): the hard rules, voice, word bans and claim discipline from its `SKILL.md`. With agy, Gemini's style editor applies them and runs that repo's linter itself. With other providers, the linter checks each AI draft or chat turn and, if it flags anything, the AI gets one more turn to fix exactly those problems; whatever is still flagged appears as "Style check" on the channel card (advisory, never blocks approval). Both are re-read on every call, so a `git pull` in `git/writing` applies immediately.

## Publishing

Approval publishes every pending, enabled channel. Each result is saved as soon as it arrives, so a crash mid-way never re-posts a channel on retry.

- **Galaxy Hub:** a branch `news/<date>-<slug>-<time>` on `galaxyproject/galaxy-hub` with `content/news/<year>/<date>-<slug>/index.md` and its images, and a PR titled `News: <title>`. The listing date is the publish date. Someone merges the PR after the Hub's CI passes.
- **galaxy-social:** one PR per campaign on `usegalaxy-eu/galaxy-social`, holding every galaxy-social channel of that campaign: `posts/<year>/<stem>-<channel>.md` each with its own plugin list as frontmatter, images once under `posts/images/<stem>/`, linked by commit so they keep working after the branch is deleted. A channel with `combine_prs: false`, or one retried on its own from its card, gets a PR to itself. The PR is all-or-nothing: if it cannot be opened, no channel is marked published and a retry is clean. With `auto_merge: true` the PR is merged at once; otherwise a maintainer merges it, and galaxy-social posts it.
- **Personal LinkedIn:** posted directly through the LinkedIn Posts API (up to 20 images, with alt text). Live immediately. Personal tokens last ~60 days: with `LINKEDIN_CLIENT_ID`/`SECRET` set, the dashboard shows a banner and Slack is notified 7 days before expiry. Renew with `uv run outreach linkedin-oauth` and update `.env`.
- **X:** disabled (see [Channels](#channels)).

## CLI

```bash
uv run outreach draft "We released ..." --url https://... --authors nekrut [--source program.pdf --source https://...]
uv run outreach approve [--campaign-file campaigns/<slug>.json] [--dry-run] [--markdown-out report.md]
uv run outreach serve [--host 127.0.0.1] [--port 8787]
uv run outreach user-add <handle> [--approver] | user-remove <handle> | user-list
uv run outreach auth-check          # verify every channel's credentials, the dashboard login and Slack
uv run outreach linkedin-oauth      # get a LinkedIn access token and author URN
uv run outreach twitter-oauth       # authorize a second X account (PIN flow)
```

`approve` publishes the last `outreach draft` campaign (`campaigns/current.json`) or the one given with `--campaign-file`, including any later edits made on the dashboard. It refuses while the approval checklist has problems, and marks the campaign busy so a running dashboard won't edit or approve it meanwhile. `--dry-run` goes through the publishers without sending anything. `--mock-llm` (draft, serve) uses a template generator instead of an AI.

## Data and storage

Everything is local files, no database:

| Path | Contents |
| :--- | :--- |
| `campaigns/<slug>.json` | prompt, drafts, chat, history, sources and images lists, publish results |
| `campaigns/<slug>/images/` | the campaign's images |
| `campaigns/<slug>/sources/` | uploaded documents and the extracted text the AI reads (`*.txt`) |
| `campaigns/<slug>/video/` | optional `.srt`/`.vtt` subtitles and short `.mp4`/`.webm` video clips |
| `campaigns/current.json` | copy of the last `outreach draft` campaign, for `outreach approve` |
| `users.json` | dashboard allowlist and roles (mode 600) |
| `sessions.db` | SQLite session store surviving restarts (`OUTREACH_SESSIONS_FILE`, mode 600) |
| `.env` | credentials (mode 600) |
| `~/.cache/outreach-studio/agy-home` | agy's private HOME: settings, sign-in, logs and transcripts of every Gemini run |

`campaigns/`, `users.json`, `sessions.db` and `.env` are gitignored. Back up `campaigns/` separately.

## Security

- **Sign-in:** GitHub OAuth, then an allowlist (`users.json`) with two roles. Only approvers can publish or retry.
- **Sessions:** SQLite-backed (`sessions.db`, mode `0600`), 12 hours, surviving server restarts. Removing a user from `users.json` invalidates their session immediately. Cookies are `HttpOnly`, `SameSite=Lax`, and `Secure` when the public URL is HTTPS.
- **Requests:** every form carries a CSRF token. Pages send `X-Frame-Options: DENY` and a Content Security Policy; uploaded files are served with a sandboxing CSP. Request bodies are size-capped, and one user can run at most 3 background jobs at once.
- **Network:** the server binds to `127.0.0.1`; Tailscale makes it reachable on the tailnet only. Source links are fetched only from public addresses (no private, loopback or link-local IPs).
- **AI sandbox:** agy runs in a throwaway folder with copies of everything it needs, `--sandbox`, and a single allowed command. The Gemini key goes only to the agy process and is redacted from its error messages.
- **Secrets:** only in `.env`, never in the repo. Publishing needs a person: nothing posts without an approver's click (or `outreach approve`).

## Development

```
src/outreach_studio/
  cli.py          command-line entry point (`outreach`)
  web.py          dashboard: HTTP server, pages, forms, background jobs
  auth.py         GitHub OAuth, allowlist, sessions
  campaign.py     campaign model, storage, files, approval checks, publishing
  generator.py    prompts and AI providers (claude CLI, agy, Anthropic, OpenAI, Gemini)
  agy_agents/     Gemini pipeline: editor, writer, critic, style editor, linter helper
  sources.py      reading PDFs, Word files, text and web pages
  style.py        writing rules and linter from the `writing` repo
  config.py       accounts.yaml and credentials
  notify.py       Slack
  publishers/     galaxy_hub, galaxy_social, linkedin, twitter, GitHub REST helper
  static/         font and logo
tests/            pytest suite (fakes every AI and publisher; no network)
accounts.yaml     channels
```

```bash
uv sync --extra dev
uv run pytest                    # full suite, about 30 s
ruff check src tests
uv run outreach serve --mock-llm # dashboard with template drafts, no AI calls
```

Tests never call an AI or publish: providers, agy and the publishers are faked.

## Troubleshooting

- **"Gemini stopped early … these drafts skipped …":** the run hit its time limit or lost its connection; the drafts are from the last finished step. Ask the chat to review them, or Generate drafts again. agy's own logs are in `~/.cache/outreach-studio/agy-home/.gemini/antigravity-cli/log/`.
- **"API error (attempt 2): … stream idle timeout":** Gemini stopped answering for 5 minutes, twice. When this ends a run exactly at its time limit, the limit ended it and the message is agy's last retry error.
- **Drafts ignore the paper or program:** check Files. If the source isn't listed, the AI never saw it.
- **Hub or galaxy-social PRs fail with 401:** the GitHub login expired. Run `gh auth login`, then `uv run outreach auth-check`.
- **LinkedIn fails with 401:** the token expired; `uv run outreach linkedin-oauth`.
- **Approval blocked by an unknown author:** `git pull` in the galaxy-hub checkout, or add the person to its `CONTRIBUTORS.yaml` first.
