# Outreach Studio — Team Quickstart (Dec 2026)

Draft Galaxy Hub news articles, social posts (LinkedIn, Bluesky, Mastodon, Matrix via `galaxy-social`), video/cartoon cards, and in-app Galaxy broadcast notifications from one shared prompt and source bundle.

## 1. Access & Sign-In

- **Dashboard URL (Tailscale Funnel):** `https://garage-max.tailf1b947.ts.net/`
- **Authentication:** Click **Sign in with GitHub**. Only allowlisted GitHub handles in `users.json` can sign in (sessions persist across server restarts for 12 hours).
  - Add an editor: `TMPDIR=/media/anton/samsung/tmp uv run outreach user-add <github_handle>`
  - Add an approver: `TMPDIR=/media/anton/samsung/tmp uv run outreach user-add <github_handle> --approver`

## 2. Editor vs. Approver Workflow

| Role | Capabilities |
| :--- | :--- |
| **Editor** | Create campaigns, attach PDFs/URLs/images/video assets, edit all channel drafts, chat with the AI editor, confirm image alt text. Cannot publish externally. |
| **Approver** (`nekrut`, `scottcain`) | Everything an editor can do, plus click **Approve & publish** (opens Galaxy Hub + `galaxy-social` PRs and posts to LinkedIn) and click the gated **Publish broadcast** button on the Galaxy Notification card. |

1. **Start a campaign:** Paste facts/links on the home page, attach source documents (`.pdf`, `.docx`, `.md`, web URLs — read by AI, never published) and media, pick Galaxy Hub contributor IDs, and click **Generate drafts**.
2. **Co-edit & refine:** Use the shared **AI chat** (`Ctrl+Enter`) or edit drafts side-by-side with live previews and character counters. Confirm alt text on every attached image.
   - **Reusing images that are already published:** in **Files**, paste a merged Galaxy Hub news post (its address or folder name, e.g. `2026-11-10-ai4social`), a web page, or one image address, and click **Find images**. Pick the ones you want from the list. A Hub post's images carry their alt text across and start ticked; anything from outside Galaxy starts unticked and needs the republish confirmation. PDFs and Word files in Files get their own **Import images** button.
3. **Approve & publish:** Approvers click **Approve & publish** once the pre-flight checklist is clear. X/Twitter channels remain disabled (`accounts.yaml`).

## 3. Video / Cartoon Card Support (*This Galactic Life*)

- Expand **Video / Cartoon episode** on a new campaign or edit the **Video / Cartoon Card** panel on `/c/<slug>`:
  - **Video / YouTube URL:** e.g. `https://youtu.be/<id>` — automatically renders a responsive privacy-enhanced `https://www.youtube-nocookie.com/embed/<id>` iframe in the Galaxy Hub news post and weaves the video link into LinkedIn, Bluesky, and Mastodon drafts.
  - **Series link:** Set `/this-galactic-life/` (or `https://galaxyproject.org/this-galactic-life/`) to append a series callout link.
  - **Assets in Files:** Drop a still thumbnail (`.png`/`.jpg` — auto-attached to social drafts), `.srt`/`.vtt` subtitles (dialogue is fed into AI drafting context), or a short `.mp4` clip.

## 4. Galaxy Broadcast Notification Channel (`galaxy_notification`)

- Tick **Galaxy broadcast** on the channel grid when an announcement warrants an in-app banner across Galaxy (`POST /api/notifications/broadcast`).
- **Non-fatiguing budgets:** `subject` <= 80 chars, Markdown `message` <= 280 chars, `variant` (`info` | `warning` | `urgent`), `expiration_hours` (default `+48h`), and 1–2 `action_links` (`action_name` + `link`, e.g. `https://galaxyproject.org/agents/`).
- **Export or Gated Publish (Never Auto-Published):**
  - Bulk **Approve & publish** *never* auto-fires a Galaxy broadcast.
  - Anyone on the team can click **Copy JSON payload** or **Copy curl** on the card.
  - When `GALAXY_ADMIN_URL` + `GALAXY_ADMIN_API_KEY` are set in `.env`, **only `approver` users** can click **Publish broadcast** on the card to POST live.

## 5. Pre-Publish Style & Quality Checklist

- [ ] **Zero invented facts:** Every number, name, tool count, date, and link comes from your prompt or attached sources.
- [ ] **Anton's style rules (`git/writing`):** No semicolons in prose, no AI cliches (*delve*, *landscape*, *empower*), concrete active sentences — check the card's **Style check** dropdown.
- [ ] **Hub frontmatter & authors:** All `contributions.authorship` IDs exist in Galaxy Hub `CONTRIBUTORS.yaml` / `ORGANISATIONS.yaml` and tags exist in `TAGS.yaml`.
- [ ] **Accessibility:** Every image used on an active channel has descriptive alt text with **Alt text checked** ticked.
