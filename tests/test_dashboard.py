from __future__ import annotations

import http.client
import json
import os
import re
import shutil
import subprocess
import threading
import time
import urllib.parse
from html.parser import HTMLParser

import httpx
import pytest
import yaml
from conftest import REPO, png_bytes, wait_for

from outreach_studio import auth, notify, web
from outreach_studio import image_import as image_import_mod
from outreach_studio import campaign as campaign_mod
from outreach_studio.campaign import (
    Campaign,
    add_image,
    create_campaign_draft,
    images_dir,
    list_campaigns,
    set_channel_image,
    sources_dir,
)
from outreach_studio.generator import ChatReply, ImageInfo, LLMError
from outreach_studio.publishers import PublishResult, galaxy_hub
from outreach_studio.publishers import linkedin as li_pub

PUBLIC_URL = "http://studio.test"
LOGINS = {"code-approver": "Nekrut", "code-editor": "editor1", "code-stranger": "stranger", "code-squatter": "Nekrut"}
GITHUB_IDS = {"code-approver": 1, "code-editor": 2, "code-stranger": 3, "code-squatter": 666}


class FormGrab(HTMLParser):
    """What a browser would submit from the campaign form (without buttons and files)."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.fields: list[tuple[str, str]] = []
        self.file_inputs: list[str] = []
        self.buttons: dict[str, bool] = {}  # value -> enabled
        self.readonly: dict[str, bool] = {}
        self._in_form = False
        self._textarea: str | None = None
        self._select: str | None = None
        self._select_val: str | None = None
        self._select_first: str | None = None
        self._buf = ""

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "form":
            self._in_form = (a.get("action") or "").startswith("/c/")
            return
        if not self._in_form:
            return
        name = a.get("name")
        if tag == "input" and name and a.get("type") in ("hidden", "text", "url"):
            self.fields.append((name, a.get("value") or ""))
        elif tag == "input" and name and a.get("type") == "checkbox" and "checked" in a:
            self.fields.append((name, a.get("value") or "on"))
        elif tag == "input" and name and a.get("type") == "file":
            self.file_inputs.append(name)
        elif tag == "select" and name and "disabled" not in a:
            self._select, self._select_val, self._select_first = name, None, None
        elif tag == "option" and self._select is not None:
            val = a.get("value") or ""
            if self._select_first is None:
                self._select_first = val
            if "selected" in a:
                self._select_val = val
        elif tag == "textarea" and name:
            self._textarea, self._buf = name, ""
            self.readonly[name] = "readonly" in a
        elif tag == "button" and a.get("value"):
            self.buttons[a["value"]] = "disabled" not in a

    def handle_endtag(self, tag):
        if tag == "form":
            self._in_form = False
        elif tag == "select" and self._select is not None:
            chosen = self._select_val if self._select_val is not None else (self._select_first or "")
            self.fields.append((self._select, chosen))
            self._select = None
        elif tag == "textarea" and self._textarea:
            # browsers drop the newline right after <textarea>
            self.fields.append((self._textarea, self._buf.removeprefix("\n")))
            self._textarea = None

    def handle_data(self, data):
        if self._textarea:
            self._buf += data


def put_image(camp: Campaign, account_id: str, filename: str, data: bytes, cdir, user: str = "Nekrut"):
    """Add an image to the campaign's Files and put it on one channel."""
    m = add_image(camp, filename, data, user, cdir)
    assert set_channel_image(camp, account_id, m.name, True) is None
    return m


def grab(page: str) -> FormGrab:
    g = FormGrab()
    g.feed(page)
    return g


def csrf_of(page: str) -> str:
    return re.search(r'name="csrf" value="([^"]+)"', page).group(1)


class Studio:
    def __init__(self, app: web.DashboardApp, base: str) -> None:
        self.app = app
        self.base = base
        self.slack: list[str] = []
        self.published: list[dict] = []
        self.failing: set[str] = set()
        self.exchanges: list[tuple] = []
        self.clients: list[httpx.Client] = []

    @property
    def cdir(self):
        return self.app.campaigns_dir

    def client(self) -> httpx.Client:
        c = httpx.Client(base_url=self.base, follow_redirects=False, timeout=30)
        self.clients.append(c)
        return c

    def login(self, code: str = "code-approver") -> httpx.Client:
        c = self.client()
        r = c.get("/auth/github")
        assert r.status_code == 303
        state = urllib.parse.parse_qs(urllib.parse.urlsplit(r.headers["location"]).query)["state"][0]
        r = c.get("/auth/callback", params={"code": code, "state": state})
        assert r.status_code == 303 and r.headers["location"] == "/", r.text[:300]
        return c

    def make(self, accounts: str = "galaxy_hub,twitter_2,linkedin_1,linkedin_2", authors=("Nekrut",)) -> Campaign:
        return create_campaign_draft(
            "Galaxy 25.0 is out",
            self.app.cfg.select_accounts(accounts),
            mock_llm=True,
            created_by="Nekrut",
            authors=list(authors),
            campaigns_dir=self.cdir,
        )

    def load(self, slug: str) -> Campaign:
        return Campaign.load_slug(slug, self.cdir)

    def wait_idle(self, slug: str, timeout: float = 10.0) -> Campaign:
        return wait_for(lambda: (c := self.load(slug)).busy is None and c, timeout, f"job on {slug}")

    def page(self, client: httpx.Client, slug: str) -> str:
        r = client.get(f"/c/{slug}")
        assert r.status_code == 200
        return r.text

    def submit(
        self,
        client: httpx.Client,
        slug: str,
        action: str,
        page: str | None = None,
        set: dict[str, str] | None = None,
        add: list[tuple[str, str]] | None = None,
        drop: tuple[str, ...] = (),
        files: list[tuple[str, tuple[str, bytes, str]]] | None = None,
    ) -> httpx.Response:
        """Submit the campaign form like a browser (multipart, every field of the page)."""
        g = grab(page if page is not None else self.page(client, slug))
        set = set or {}
        fields = [(k, set.get(k, v)) for k, v in g.fields if k not in drop]
        fields += [(k, v) for k, v in set.items() if k not in {f for f, _ in g.fields}]
        fields += list(add or []) + [("action", action)]
        data: dict[str, list[str]] = {}
        for k, v in fields:
            data.setdefault(k, []).append(v)
        upload = list(files or [])
        sent = {name for name, _ in upload}
        upload += [(name, ("", b"", "application/octet-stream")) for name in g.file_inputs if name not in sent]
        if not upload:
            upload = [("file:none", ("", b"", "application/octet-stream"))]
        return client.post(f"/c/{slug}", data=data, files=upload)


@pytest.fixture()
def studio(tmp_path, monkeypatch, cfg):
    monkeypatch.setenv("GITHUB_OAUTH_CLIENT_ID", "cid")
    monkeypatch.setenv("GITHUB_OAUTH_CLIENT_SECRET", "csecret")
    auth.add_user("nekrut", "approver")
    auth.add_user("editor1", "editor")

    app = web.DashboardApp(cfg, campaigns_dir=tmp_path / "campaigns", mock_llm=True, public_url=PUBLIC_URL)
    server = web.DashboardServer(("127.0.0.1", 0), app)
    s = Studio(app, f"http://127.0.0.1:{server.server_address[1]}")

    def exchange(client_id, client_secret, code, redirect_uri):
        s.exchanges.append((client_id, client_secret, code, redirect_uri))
        if code == "bad":
            raise ValueError("GitHub token exchange failed: bad_verification_code")
        return f"tok:{code}"

    def fake_publish(acc, content, dry_run=False, media=None, authors=None):
        s.published.append(
            {
                "id": acc.id,
                "content": content,
                "authors": authors,
                "media": [(m.name, m.alt_text, m.path.read_bytes()) for m in media or []],
            }
        )
        ok = acc.id not in s.failing
        return PublishResult(
            account_id=acc.id,
            account_name=acc.name,
            platform=acc.platform,
            success=ok,
            url=f"https://example.org/{acc.id}" if ok else None,
            error=None if ok else "LinkedIn API HTTP 500: boom",
            content=content,
        )

    monkeypatch.setattr(auth, "github_exchange_code", exchange)
    monkeypatch.setattr(auth, "github_user", lambda token: (LOGINS[code := token.split(":", 1)[1]], GITHUB_IDS[code]))
    monkeypatch.setattr(notify, "slack_notify", lambda text: s.slack.append(text) or True)
    monkeypatch.setattr(galaxy_hub, "hub_author_ids", lambda hub_path=None: frozenset({"Nekrut", "nekrut", "editor1"}))
    monkeypatch.setattr(campaign_mod, "publish_to_galaxy_hub", fake_publish)
    for name in ("publish_to_twitter", "publish_to_linkedin", "publish_to_galaxy_social"):
        monkeypatch.setattr(
            campaign_mod,
            name,
            lambda acc, content, dry_run=False, media=None: fake_publish(acc, content, dry_run, media),
        )

    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield s
    for c in s.clients:
        c.close()
    app.stop()
    server.shutdown()
    server.server_close()


def raw_get(studio: Studio, path: str, client: httpx.Client | None = None) -> int:
    """GET without client-side path normalization (httpx collapses ../)."""
    host, port = studio.base.rsplit("//", 1)[1].split(":")
    conn = http.client.HTTPConnection(host, int(port), timeout=10)
    headers = {}
    if client is not None:
        headers["Cookie"] = f"outreach_session={client.cookies.get('outreach_session')}"
    conn.request("GET", path, headers=headers)
    status = conn.getresponse().status
    conn.close()
    return status


def _frontmatter(md: str) -> dict:
    return yaml.safe_load(md.split("---\n", 2)[1])


# ---------------------------------------------------------------------------
# Sign in
# ---------------------------------------------------------------------------


def test_login_page_and_security_headers(studio) -> None:
    c = studio.client()
    r = c.get("/")
    assert r.status_code == 303 and r.headers["location"] == "/login"
    assert c.get("/c/anything").headers["location"] == "/login"
    r = c.get("/login")
    assert r.status_code == 200
    assert "Sign in with GitHub" in r.text and 'href="/auth/github"' in r.text
    assert 'type="password"' not in r.text
    csp = r.headers["content-security-policy"]
    for part in (
        "default-src 'none'",
        "img-src 'self' data:",
        "style-src 'unsafe-inline'",
        "script-src 'unsafe-inline'",
        "form-action 'self'",
        "frame-ancestors 'none'",
    ):
        assert part in csp
    assert r.headers["x-frame-options"] == "DENY"
    assert r.headers["cache-control"] == "no-store"
    # HEAD requests (e.g. curl -I health checks) work cleanly on / and /login
    assert c.head("/").status_code == 303
    h_login = c.head("/login")
    assert h_login.status_code == 200 and h_login.content == b""
    # the old password form is gone
    assert c.post("/login", data={"username": "nekrut", "password": "x"}).headers["location"] == "/login"


def test_github_login_allowlisted(studio) -> None:
    c = studio.client()
    r = c.get("/auth/github")
    assert r.status_code == 303
    loc = r.headers["location"]
    assert loc.startswith("https://github.com/login/oauth/authorize?")
    q = urllib.parse.parse_qs(urllib.parse.urlsplit(loc).query)
    assert q["client_id"] == ["cid"] and q["redirect_uri"] == [f"{PUBLIC_URL}/auth/callback"]
    assert q["allow_signup"] == ["false"] and "scope" not in q
    state = q["state"][0]
    state_cookie = r.headers["set-cookie"]
    assert state_cookie.startswith(f"outreach_oauth_state={state};")
    assert "HttpOnly" in state_cookie and "SameSite=Lax" in state_cookie and "Path=/auth" in state_cookie
    assert "Secure" not in state_cookie  # plain-http public URL

    r = c.get("/auth/callback", params={"code": "code-approver", "state": state})
    assert r.status_code == 303 and r.headers["location"] == "/"
    assert studio.exchanges == [("cid", "csecret", "code-approver", f"{PUBLIC_URL}/auth/callback")]
    session_cookie = next(v for v in r.headers.get_list("set-cookie") if v.startswith("outreach_session="))
    assert "HttpOnly" in session_cookie and "SameSite=Lax" in session_cookie
    page = c.get("/").text
    assert "Signed in as <b>Nekrut</b>" in page and "(approver)" in page
    assert 'name="authors" value="Nekrut"' in page  # default Hub author = signed-in handle
    # state is single use
    r = c.get("/auth/callback", params={"code": "code-approver", "state": state})
    assert r.status_code == 400


def test_github_login_not_allowlisted(studio) -> None:
    c = studio.client()
    r = c.get("/auth/github")
    state = urllib.parse.parse_qs(urllib.parse.urlsplit(r.headers["location"]).query)["state"][0]
    r = c.get("/auth/callback", params={"code": "code-stranger", "state": state})
    assert r.status_code == 403
    assert "stranger" in r.text and "uv run outreach user-add stranger" in r.text
    assert not any(v.startswith("outreach_session=") and "Max-Age=0" not in v for v in r.headers.get_list("set-cookie"))
    assert c.get("/").headers["location"] == "/login"


def test_renamed_handle_does_not_inherit_role(studio) -> None:
    studio.login()  # pins Nekrut's GitHub id
    c = studio.client()
    r = c.get("/auth/github")
    state = urllib.parse.parse_qs(urllib.parse.urlsplit(r.headers["location"]).query)["state"][0]
    # same (freed and re-registered) handle, different account
    r = c.get("/auth/callback", params={"code": "code-squatter", "state": state})
    assert r.status_code == 403
    assert c.get("/").headers["location"] == "/login"
    assert studio.login().get("/").status_code == 200  # the real account still signs in


def test_oauth_state_must_match(studio) -> None:
    attacker = studio.client()
    victim = studio.client()
    # never issued
    assert victim.get("/auth/callback", params={"code": "code-approver", "state": "forged"}).status_code == 400
    # issued, but the param does not match this browser's cookie
    r = victim.get("/auth/github")
    assert r.status_code == 303
    assert victim.get("/auth/callback", params={"code": "code-approver", "state": "other"}).status_code == 400
    # a state issued to another browser (no matching cookie) is refused and burnt
    r = attacker.get("/auth/github")
    state = urllib.parse.parse_qs(urllib.parse.urlsplit(r.headers["location"]).query)["state"][0]
    assert victim.get("/auth/callback", params={"code": "code-approver", "state": state}).status_code == 400
    assert attacker.get("/auth/callback", params={"code": "code-approver", "state": state}).status_code == 400
    assert studio.exchanges == []
    # missing code / provider error
    r = victim.get("/auth/github")
    state = urllib.parse.parse_qs(urllib.parse.urlsplit(r.headers["location"]).query)["state"][0]
    assert victim.get("/auth/callback", params={"state": state}).status_code == 400
    assert victim.get("/auth/callback", params={"error": "access_denied"}).status_code == 400
    assert victim.get("/").headers["location"] == "/login"


def test_oauth_exchange_failure(studio) -> None:
    c = studio.client()
    r = c.get("/auth/github")
    state = urllib.parse.parse_qs(urllib.parse.urlsplit(r.headers["location"]).query)["state"][0]
    r = c.get("/auth/callback", params={"code": "bad", "state": state})
    assert r.status_code == 502 and "GitHub sign-in failed" in r.text
    assert c.get("/").headers["location"] == "/login"


def test_oauth_not_configured(studio, monkeypatch) -> None:
    monkeypatch.delenv("GITHUB_OAUTH_CLIENT_ID")
    r = studio.client().get("/auth/github")
    assert r.status_code == 503 and "not configured" in r.text


def test_secure_cookies_on_https(studio) -> None:
    studio.app.public_url = "https://outreach.example.ts.net"
    studio.app.secure_cookies = True
    c = studio.client()
    r = c.get("/auth/github")
    q = urllib.parse.parse_qs(urllib.parse.urlsplit(r.headers["location"]).query)
    assert q["redirect_uri"] == ["https://outreach.example.ts.net/auth/callback"]
    assert "Secure" in r.headers["set-cookie"]
    state = q["state"][0]
    r = c.get(
        "/auth/callback",
        params={"code": "code-approver", "state": state},
        headers={"Cookie": f"outreach_oauth_state={state}"},
    )
    assert r.status_code == 303
    session_cookie = next(v for v in r.headers.get_list("set-cookie") if v.startswith("outreach_session="))
    assert "Secure" in session_cookie and "HttpOnly" in session_cookie
    assert web.DashboardApp(studio.app.cfg, public_url="https://x.test/").secure_cookies
    assert not web.DashboardApp(studio.app.cfg).secure_cookies  # default http://localhost:8787


def test_csrf_required(studio) -> None:
    c = studio.login()
    camp = studio.make()
    assert c.post("/new", data={"prompt": "x", "accounts": "twitter_2"}).status_code == 403
    assert c.post("/new", data={"csrf": "wrong", "prompt": "x", "accounts": "twitter_2"}).status_code == 403
    assert studio.submit(c, camp.slug, "archive", drop=("csrf",)).status_code == 403
    assert studio.submit(c, camp.slug, "archive", set={"csrf": "x" * 43}).status_code == 403
    assert c.post("/logout").status_code == 403
    assert c.get("/").status_code == 200
    assert [x.slug for x in list_campaigns(studio.cdir)] == [camp.slug]
    assert not studio.load(camp.slug).archived


def test_logout(studio) -> None:
    c = studio.login()
    csrf = csrf_of(c.get("/").text)
    r = c.post("/logout", data={"csrf": csrf})
    assert r.status_code == 303 and r.headers["location"] == "/login"
    assert c.get("/").headers["location"] == "/login"


def test_removed_user_logged_out_and_role_changes_apply(studio) -> None:
    editor = studio.login("code-editor")
    camp = studio.make()
    page = studio.page(editor, camp.slug)
    assert "Only approvers can publish" in page and 'value="approve"' not in page
    auth.add_user("editor1", "approver")
    page = studio.page(editor, camp.slug)
    assert "(approver)" in page and grab(page).buttons.get("approve") is True
    auth.remove_user("editor1")
    assert editor.get("/").headers["location"] == "/login"
    auth.add_user("editor1", "editor")
    assert editor.get("/").headers["location"] == "/login"  # the old session is gone for good


def test_session_persists_across_dashboard_restart_and_manual_users_json_edit(studio) -> None:
    client = studio.login("code-editor")
    first_page = client.get("/")
    assert first_page.status_code == 200 and "Signed in as <b>editor1</b>" in first_page.text
    csrf = csrf_of(first_page.text)

    # Simulate full app restart by instantiating a brand new DashboardApp + DashboardServer
    new_app = web.DashboardApp(studio.app.cfg, campaigns_dir=studio.cdir, mock_llm=True, public_url=PUBLIC_URL)
    new_server = web.DashboardServer(("127.0.0.1", 0), new_app)
    thread = threading.Thread(target=new_server.serve_forever, daemon=True)
    thread.start()
    try:
        restarted = httpx.Client(
            base_url=f"http://127.0.0.1:{new_server.server_address[1]}",
            cookies=client.cookies,
            follow_redirects=False,
            timeout=10,
        )
        try:
            after_restart = restarted.get("/")
            assert after_restart.status_code == 200 and "Signed in as <b>editor1</b>" in after_restart.text
            assert csrf_of(after_restart.text) == csrf  # exact CSRF token preserved too

            # Direct manual edit of users.json removing editor1 also invalidates session immediately
            users = auth.load_users()
            del users["editor1"]
            auth.save_users(users)
            r = restarted.get("/")
            assert r.status_code == 303 and r.headers["location"] == "/login"
            assert new_app.sessions.get(client.cookies.get("outreach_session")) is None
        finally:
            restarted.close()
    finally:
        new_app.stop()
        new_server.shutdown()
        new_server.server_close()


# ---------------------------------------------------------------------------
# Campaigns
# ---------------------------------------------------------------------------


def test_new_campaign_job_fills_drafts(studio) -> None:
    c = studio.login()
    csrf = csrf_of(c.get("/").text)
    r = c.post(
        "/new",
        data={
            "csrf": csrf,
            "prompt": "Galaxy 25.0 <script>alert(1)</script> released",
            "url": "https://galaxyproject.org/news/",
            "authors": "Nekrut, @newbie",
            "accounts": ["galaxy_hub", "twitter_2", "linkedin_1", "linkedin_2", "twitter_1"],
        },
    )
    assert r.status_code == 303
    slug = r.headers["location"].rsplit("/", 1)[1]
    camp = studio.wait_idle(slug)
    assert list(camp.items) == ["galaxy_hub", "twitter_2", "linkedin_1", "linkedin_2"]  # disabled twitter_1 dropped
    assert all(i.content for i in camp.items.values())
    assert camp.created_by == "Nekrut" and camp.authors == ["Nekrut", "newbie"]
    assert _frontmatter(camp.items["galaxy_hub"].content)["contributions"]["authorship"] == ["Nekrut", "newbie"]
    assert "https://galaxyproject.org/news/" in camp.items["twitter_2"].content
    msg = wait_for(lambda: [s for s in studio.slack if "Drafts ready" in s], what="slack")[0]
    assert f"<{PUBLIC_URL}/c/{slug}|" in msg and "&lt;script&gt;" in msg

    page = studio.page(c, slug)
    assert "<script>alert(1)</script>" not in page
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in page
    assert '<article class="hub">' in page
    assert "newbie is not in Galaxy Hub CONTRIBUTORS.yaml" in page
    assert 'http-equiv="refresh"' not in page
    assert slug in c.get("/").text


def test_unpreselected_channels_start_unticked(studio) -> None:
    studio.app.cfg.accounts["linkedin_2"].preselect = False
    page = studio.login().get("/").text
    assert re.search(r'value="linkedin_1"[^>]* checked>', page)
    assert re.search(r'value="linkedin_2"[^>]*"><', page)  # no checked attribute


def test_channel_grid_puts_who_in_rows_and_where_in_columns() -> None:
    from outreach_studio.config import StudioConfig

    grid = web._channel_grid(StudioConfig.load(REPO / "accounts.yaml"), None)
    rows = re.findall(r'<tr><th scope="row">([^<]+)</th>(.*?)</tr>', grid)
    head = re.findall(r'<th scope="col">([^<]+)</th>', grid)
    assert head == ["Hub news", "LinkedIn", "Bluesky", "Mastodon", "Matrix", "Galaxy broadcast"]
    assert [r[0] for r in rows] == [
        "Galaxy Project", "Anton Nekrutenko", "BRC Analytics", "Galaxy Europe (Freiburg)", "Vertebrate Genomes Project"
    ]
    brc = dict(rows)["BRC Analytics"]
    assert re.findall(r'value="(\w+)"', brc) == ["gs_linkedin_brc", "gs_bluesky_brc", "gs_mastodon_brc"]
    assert brc.startswith("<td></td><td>")  # no Hub news column entry for BRC
    assert "X" not in head and "twitter" not in grid


def test_hub_author_picker_lists_the_hub_contributors(studio, monkeypatch) -> None:
    c = studio.login()
    assert '<div class="author-picker">' not in c.get("/").text  # no Hub checkout: a plain text field
    people = (
        ("nekrut", "Anton Nekrutenko", False),
        ("Oliver_Rupp", "Oliver Rupp", False),
        ("evil", "</script><b>x", False),
        ("galaxy", "Galaxy", True),
    )
    monkeypatch.setattr(web, "hub_authors", lambda hub_path=None: people)
    page = c.get("/").text
    assert 'name="authors" value="nekrut"' in page  # signed in as Nekrut; the Hub spells it nekrut
    data = re.search(r'<div class="author-picker">.*?<script type="application/json">(.*?)</script>', page, re.S)[1]
    assert json.loads(data) == [[i, n, int(org)] for i, n, org in people] and "</script><b>" not in data
    # Hub IDs are accepted even when they are not GitHub handles
    assert web.parse_authors("Oliver_Rupp, nekrut") == (["Oliver_Rupp", "nekrut"], [])
    assert web.parse_authors("Not_Listed") == ([], ["Not_Listed"])
    camp = studio.make()
    assert '<div class="author-picker"><input type="text" name="authors" value="Nekrut"' in studio.page(c, camp.slug)


def test_new_campaign_with_source_files_and_pages(studio, monkeypatch) -> None:
    from outreach_studio import sources as sources_mod

    page_text = "Galaxy talk: Ramona Okafor, Tuesday 10:40 <b>Room</b>\n" + "more " * 6000
    fetched = []

    def fake_read_url(url, transport=None):
        fetched.append(url)
        return sources_mod.Extracted("url", url, "html", "text/html", page_text, title="BDS program")

    monkeypatch.setattr(sources_mod, "read_url", fake_read_url)
    seen = {}
    real_generate = campaign_mod.generate_posts

    def spy(*args, sources=None, **kw):
        seen["sources"] = [(d.label, d.text[:20]) for d in sources or []]
        return real_generate(*args, sources=sources, **kw)

    monkeypatch.setattr(campaign_mod, "generate_posts", spy)
    c = studio.login()
    index = c.get("/").text
    assert 'enctype="multipart/form-data"' in index and 'name="file:files" multiple' in index
    csrf = csrf_of(index)
    data = {"csrf": csrf, "prompt": "Galaxy talks at BDS", "accounts": ["linkedin_1"], "authors": "",
            "source_urls": "https://bds.example.org/program\n\n"}
    files = [("file:files", ("agenda.md", b"# Agenda\n\nGalaxy <script>x</script>", "text/markdown")),
             ("file:files", ("Group Photo.png", png_bytes(), "image/png")),
             ("file:files", ("", b"", "application/octet-stream"))]  # an empty file input
    r = c.post("/new", data=data, files=files)
    assert r.status_code == 303, r.text[:500]
    slug = r.headers["location"].rsplit("/", 1)[1]
    camp = studio.wait_idle(slug)
    assert fetched == ["https://bds.example.org/program"]
    # images join Files, alt text drafted before the drafts; the prompt didn't say where, so they wait there
    assert [(m.name, m.alt_text, m.uploaded_by) for m in camp.images] == [("group-photo.png", "Mock alt text", "Nekrut")]
    assert camp.items["linkedin_1"].images == [] and camp.items["linkedin_1"].content
    assert seen["sources"] == [("agenda.md", "# Agenda\n\nGalaxy <sc"), ("https://bds.example.org/program", "Galaxy talk: Ramona ")]
    assert [(s.label, s.file, s.text_file, s.added_by) for s in camp.sources] == [
        ("agenda.md", "agenda.md", "agenda.md", "Nekrut"),
        ("https://bds.example.org/program", "", "bds-example-org-program.txt", "Nekrut"),
    ]
    page = studio.page(c, slug)
    assert '<div class="files-sub sources"><b>Documents and web pages</b>' in page
    assert grab(page).buttons.get("use:linkedin_1:group-photo.png") is True
    assert f'<a href="/c/{slug}/source/agenda.md" download>agenda.md</a>' in page
    assert '<a href="https://bds.example.org/program" target="_blank" rel="noopener noreferrer">BDS program</a>' in page
    assert "Galaxy &lt;script&gt;x&lt;/script&gt;" in page and "<script>x</script>" not in page
    assert "the rest is in the" in page  # the 30k-character page is cut in the preview
    r = c.get(f"/c/{slug}/source/bds-example-org-program.txt")
    assert r.status_code == 200 and r.text == page_text
    assert r.headers["content-type"] == "text/plain; charset=utf-8" and "sandbox" in r.headers["content-security-policy"]
    for missing in ("nope.txt", "..%2Fx.json"):
        assert c.get(f"/c/{slug}/source/{missing}").status_code == 404
    assert c.get(f"/c/{slug}/source/agenda.md", follow_redirects=False).status_code == 200
    # a bad file keeps the form and says to attach the files again
    r = c.post("/new", data=data, files=[("file:files", ("tool.exe", b"MZ", "application/octet-stream"))])
    assert r.status_code == 400 and "tool.exe: use a PDF, Word (.docx), text or Markdown file. Attach the files again." in r.text
    r = c.post("/new", data=data, files=[("file:files", ("evil.png", b"<svg onload=alert(1)>", "image/png"))])
    assert r.status_code == 400 and "evil.png: not a JPEG, PNG or GIF image. Attach the files again." in r.text
    assert "https://bds.example.org/program" in r.text  # the links are kept
    assert studio.client().get(f"/c/{slug}/source/agenda.md").status_code == 303  # signed out: to the login


def test_campaign_is_published_once_every_remaining_channel_is_out(studio) -> None:
    camp = studio.make(accounts="twitter_2,linkedin_1")
    camp.items["linkedin_1"].published = True
    camp.items["twitter_2"].publish_error = "X media upload HTTP 402"
    assert web.campaign_state(camp) == "failed"
    camp.items["twitter_2"].enabled = False  # channel removed
    assert web.campaign_state(camp) == "published"


def test_new_campaign_validation(studio) -> None:
    c = studio.login()
    csrf = csrf_of(c.get("/").text)
    base = {"csrf": csrf, "prompt": "News", "accounts": ["twitter_2"]}
    for bad, message in (
        ({"prompt": "  "}, "Enter a prompt"),
        ({"accounts": []}, "Pick at least one channel"),
        ({"accounts": ["twitter_1"]}, "enabled channel"),
        ({"url": "javascript:alert(1)"}, "http"),
        ({"authors": "ok, bad!handle"}, "Not GitHub handles"),
    ):
        r = c.post("/new", data={**base, **bad})
        assert r.status_code == 400 and message in r.text
    assert list_campaigns(studio.cdir) == []


def test_unknown_campaign_404(studio) -> None:
    c = studio.login()
    assert c.get("/c/2026-01-01-nope").status_code == 404
    csrf = csrf_of(c.get("/").text)
    assert c.post("/c/2026-01-01-nope", data={"csrf": csrf, "action": "save"}).status_code == 404
    assert c.get("/nope").status_code == 404


def test_hand_edits_and_lost_update_protection(studio) -> None:
    a = studio.login()
    b = studio.login("code-editor")
    camp = studio.make()
    page_a = studio.page(a, camp.slug)
    page_b = studio.page(b, camp.slug)

    tweet = "Edited by A: ünïcode — 🚀 & <b>"
    r = studio.submit(a, camp.slug, "save", page_a, set={"content:twitter_2": tweet + "\r\n"})
    assert r.status_code == 303 and r.headers["location"] == f"/c/{camp.slug}"
    assert studio.load(camp.slug).items["twitter_2"].content == tweet

    # B's page is stale: their untouched X field must not overwrite A's edit
    r = studio.submit(b, camp.slug, "save", page_b, set={"content:linkedin_1": "LinkedIn by B"})
    assert r.status_code == 303
    saved = studio.load(camp.slug)
    assert saved.items["twitter_2"].content == tweet
    assert saved.items["linkedin_1"].content == "LinkedIn by B"
    assert [(e.user, e.action, e.detail) for e in saved.history[-2:]] == [
        ("Nekrut", "edited", "twitter_2"),
        ("editor1", "edited", "linkedin_1"),
    ]
    page = studio.page(a, camp.slug)
    assert "Edited by A: ünïcode — 🚀 &amp; &lt;b&gt;" in page

    # Hub edits are normalized; changing authors rewrites the frontmatter
    r = studio.submit(a, camp.slug, "save", set={"content:galaxy_hub": "# New title\n\nNew body."})
    hub = studio.load(camp.slug).items["galaxy_hub"].content
    meta = _frontmatter(hub)
    assert meta["title"] == "New title" and meta["contributions"]["authorship"] == ["Nekrut"]
    r = studio.submit(b, camp.slug, "save", set={"authors": "Nekrut, @editor1"})
    assert r.status_code == 303
    saved = studio.load(camp.slug)
    assert saved.authors == ["Nekrut", "editor1"]
    assert _frontmatter(saved.items["galaxy_hub"].content)["contributions"]["authorship"] == ["Nekrut", "editor1"]
    assert "New body." in saved.items["galaxy_hub"].content


def test_stale_page_does_not_overwrite_newer_text(studio) -> None:
    a = studio.login()
    camp = studio.make("galaxy_hub,twitter_2,linkedin_1")
    page_a = studio.page(a, camp.slug)
    # meanwhile the AI (or someone) rewrites the X post and the alt-less LinkedIn post stays as is
    newer = studio.load(camp.slug)
    newer.items["twitter_2"].content = "AI version with an extra paragraph"
    newer.save(studio.cdir)

    r = studio.submit(
        a, camp.slug, "save", page_a,
        set={"content:twitter_2": "A's typo fix of the old text", "content:linkedin_1": "A's LinkedIn"},
    )
    assert r.status_code == 409 and "Nothing was saved" in r.text and "changed after you opened" in r.text
    saved = studio.load(camp.slug)
    assert saved.items["twitter_2"].content == "AI version with an extra paragraph"
    assert saved.items["linkedin_1"].content == camp.items["linkedin_1"].content
    # A's text is back in the form (the preview shows the saved one), so saving again is deliberate
    fields = dict(grab(r.text).fields)
    assert fields["content:twitter_2"] == "A's typo fix of the old text"
    assert fields["content:linkedin_1"] == "A's LinkedIn"
    assert "AI version with an extra paragraph" in r.text and "Not saved: your text" in r.text
    assert studio.submit(a, camp.slug, "save", r.text).status_code == 303
    saved = studio.load(camp.slug)
    assert saved.items["twitter_2"].content == "A's typo fix of the old text"
    assert saved.items["linkedin_1"].content == "A's LinkedIn"


def test_alt_text_rewrite_on_stale_page_refused(studio) -> None:
    a = studio.login()
    b = studio.login("code-editor")
    camp = studio.make("twitter_2")
    m = put_image(camp, "twitter_2", "a.png", png_bytes(), studio.cdir)
    m.alt_text = "Draft alt"
    camp.save(studio.cdir)
    page_b = studio.page(b, camp.slug)
    assert studio.submit(a, camp.slug, "save", set={"alt:a.png": "A's alt"}).status_code == 303
    r = studio.submit(b, camp.slug, "save", page_b, set={"alt:a.png": "B's alt"})
    assert r.status_code == 409 and "alt text of a.png" in r.text
    assert studio.load(camp.slug).images[0].alt_text == "A's alt"
    assert dict(grab(r.text).fields)["alt:a.png"] == "B's alt"


def test_editor_cannot_approve_or_retry(studio) -> None:
    editor = studio.login("code-editor")
    camp = studio.make()
    camp.items["linkedin_1"].publish_error = "LinkedIn API HTTP 500: boom"
    camp.save(studio.cdir)
    page = studio.page(editor, camp.slug)
    assert "Only approvers can publish" in page
    assert "An approver can retry this channel." in page
    assert 'value="approve"' not in page and 'value="retry:linkedin_1"' not in page
    assert studio.submit(editor, camp.slug, "approve", page).status_code == 403
    assert studio.submit(editor, camp.slug, "retry:linkedin_1", page).status_code == 403
    assert studio.published == []
    saved = studio.load(camp.slug)
    assert saved.approved_by is None and not any(i.published for i in saved.items.values())
    # but editors can still edit
    assert studio.submit(editor, camp.slug, "save", set={"content:twitter_2": "editor tweet"}).status_code == 303
    assert studio.load(camp.slug).items["twitter_2"].content == "editor tweet"


def test_approve_publishes_and_retry(studio) -> None:
    c = studio.login()
    camp = studio.make()
    studio.failing.add("linkedin_1")
    page = studio.page(c, camp.slug)
    assert grab(page).buttons.get("approve") is True
    r = studio.submit(c, camp.slug, "approve", page, set={"content:twitter_2": "Final tweet"})
    assert r.status_code == 303
    saved = studio.wait_idle(camp.slug)
    assert saved.items["twitter_2"].content == "Final tweet"
    assert [p["id"] for p in studio.published] == ["galaxy_hub", "twitter_2", "linkedin_1", "linkedin_2"]
    assert next(p for p in studio.published if p["id"] == "twitter_2")["content"] == "Final tweet"
    assert next(p for p in studio.published if p["id"] == "galaxy_hub")["authors"] == ["Nekrut"]
    assert [i.published for i in saved.items.values()] == [True, True, False, True]
    assert saved.items["linkedin_1"].publish_error == "LinkedIn API HTTP 500: boom"
    assert saved.status == "draft" and saved.approved_by == "Nekrut"
    summary = wait_for(lambda: [s for s in studio.slack if "approved" in s], what="slack summary")[0]
    assert "FAILED" in summary and "<https://example.org/galaxy_hub|view>" in summary
    assert summary.startswith(":warning:")

    page = studio.page(c, camp.slug)
    assert grab(page).buttons.get("retry:linkedin_1") is True
    assert "LinkedIn API HTTP 500: boom" in page and "FAILED" in page

    studio.failing.clear()
    studio.published.clear()
    r = studio.submit(c, camp.slug, "retry:linkedin_1", page)
    assert r.status_code == 303
    saved = studio.wait_idle(camp.slug)
    assert [p["id"] for p in studio.published] == ["linkedin_1"]
    assert saved.items["linkedin_1"].published and saved.items["linkedin_1"].publish_error is None
    assert saved.status == "published" and saved.history[-1].action == "retried"
    wait_for(lambda: [s for s in studio.slack if "retried" in s], what="retry slack")

    page = studio.page(c, camp.slug)
    assert 'value="approve"' not in page and "PUBLISHED" in page
    # nothing left: approving again publishes nothing
    studio.published.clear()
    assert studio.submit(c, camp.slug, "approve", page).status_code == 400
    assert studio.published == []


def test_stale_version_approve_refused(studio) -> None:
    approver = studio.login()
    editor = studio.login("code-editor")
    camp = studio.make()
    old_page = studio.page(approver, camp.slug)
    studio.submit(editor, camp.slug, "save", set={"content:twitter_2": "Sneaky last-minute change"})
    r = studio.submit(approver, camp.slug, "approve", old_page)
    assert r.status_code == 409 and "Someone changed this campaign" in r.text
    r = studio.submit(approver, camp.slug, "approve", set={"version": "garbage"})
    assert r.status_code == 409
    time.sleep(0.2)
    assert studio.published == []
    assert studio.load(camp.slug).busy is None
    # retry is version-checked too
    camp = studio.load(camp.slug)
    camp.items["linkedin_1"].publish_error = "boom"
    camp.save(studio.cdir)
    assert studio.submit(approver, camp.slug, "retry:linkedin_1", old_page).status_code == 409


def test_swapped_image_invalidates_approval(studio) -> None:
    approver = studio.login()
    camp = studio.make("twitter_2")
    m = put_image(camp, "twitter_2", "foo.png", png_bytes(2, 2), studio.cdir)
    m.alt_text, m.alt_confirmed = "A red square", True
    camp.save(studio.cdir)
    old_page = studio.page(approver, camp.slug)
    # an editor removes foo.png, uploads other bytes under the same name and restores alt text + check
    swapped = studio.load(camp.slug)
    assert campaign_mod.remove_image(swapped, "foo.png", studio.cdir) is None
    m = put_image(swapped, "twitter_2", "foo.png", png_bytes(5, 5), studio.cdir, "editor1")
    m.alt_text, m.alt_confirmed = "A red square", True
    swapped.save(studio.cdir)
    assert m.name == "foo.png"
    r = studio.submit(approver, camp.slug, "approve", old_page)
    assert r.status_code == 409 and "Someone changed this campaign" in r.text
    time.sleep(0.2)
    assert studio.published == []


def test_busy_campaign_blocks_edits(studio) -> None:
    c = studio.login()
    camp = studio.make()
    camp.busy = "AI is working…"
    camp.save(studio.cdir)
    page = studio.page(c, camp.slug)
    assert '<meta http-equiv="refresh" content="4">' in page
    g = grab(page)
    assert g.readonly and all(g.readonly[f"content:{aid}"] for aid in camp.items)
    assert g.buttons.get("approve") is not True and g.buttons.get("chat") is False
    r = studio.submit(c, camp.slug, "save", page, set={"content:twitter_2": "should not land"})
    assert r.status_code == 409 and "AI is working" in r.text
    # what the user typed is not thrown away: back in an editable form that does not auto-refresh
    kept = grab(r.text)
    assert dict(kept.fields)["content:twitter_2"] == "should not land" and not kept.readonly["content:twitter_2"]
    assert 'http-equiv="refresh"' not in r.text and "Your edits are kept below" in r.text
    assert studio.submit(c, camp.slug, "approve", page).status_code == 409
    assert studio.submit(c, camp.slug, "archive", page).status_code == 409
    saved = studio.load(camp.slug)
    assert saved.items["twitter_2"].content == camp.items["twitter_2"].content and not saved.archived
    assert studio.published == []


def test_archive_hides_from_list(studio) -> None:
    editor = studio.login("code-editor")
    camp = studio.make()
    assert camp.slug in editor.get("/").text
    r = studio.submit(editor, camp.slug, "archive")
    assert r.status_code == 303 and r.headers["location"] == "/"
    index = editor.get("/").text
    assert f"/c/{camp.slug}" not in index and "Archived" in index
    assert f"/c/{camp.slug}" in editor.get("/?archived=1").text
    page = studio.page(editor, camp.slug)
    assert "This campaign is archived" in page
    assert studio.submit(editor, camp.slug, "unarchive", page).status_code == 303
    assert f"/c/{camp.slug}" in editor.get("/").text
    assert [e.action for e in studio.load(camp.slug).history[-2:]] == ["archived", "unarchived"]


def test_chat_job_updates_drafts(studio, monkeypatch) -> None:
    calls = []

    def fake_chat_turn(
        prompt, url, accounts, current, transcript, message, user, authors=None, images=None, mock_llm=False, sources=None
    ):
        calls.append({"transcript": transcript, "message": message, "user": user, "accounts": [a.id for a in accounts]})
        return ChatReply(reply=f"Did: {message}", drafts={"twitter_2": f"tweet v{len(calls)}"})

    monkeypatch.setattr(campaign_mod, "chat_turn", fake_chat_turn)
    editor = studio.login("code-editor")
    camp = studio.make()
    r = studio.submit(editor, camp.slug, "chat", set={"chat_message": "make it punchy"})
    assert r.status_code == 303 and r.headers["location"] == f"/c/{camp.slug}#chat"
    saved = studio.wait_idle(camp.slug)
    assert saved.items["twitter_2"].content == "tweet v1"
    assert [(m.user, m.role, m.text, m.changed) for m in saved.chat] == [
        ("editor1", "user", "make it punchy", []),
        ("AI", "assistant", "Did: make it punchy", ["twitter_2"]),
    ]
    assert (saved.history[-1].user, saved.history[-1].action) == ("editor1", "revised")
    assert calls[0]["transcript"] == [] and calls[0]["user"] == "editor1"

    approver = studio.login()
    studio.submit(approver, camp.slug, "chat", set={"chat_message": "and shorter"})
    saved = studio.wait_idle(camp.slug)
    assert calls[1]["transcript"] == [("editor1", "make it punchy"), ("assistant", "Did: make it punchy")]
    assert calls[1]["message"] == "and shorter" and calls[1]["user"] == "Nekrut"
    assert saved.items["twitter_2"].content == "tweet v2"

    page = studio.page(approver, camp.slug)
    assert "<b>editor1</b>" in page and "Did: and shorter" in page
    assert f"Updated: {saved.items['twitter_2'].account_name}" in page

    # empty message: no job
    r = studio.submit(approver, camp.slug, "chat", set={"chat_message": "  "})
    assert r.status_code == 303 and studio.load(camp.slug).busy is None and len(calls) == 2
    assert "Type a message for the AI first" in studio.page(approver, camp.slug)


def test_files_pane_upload_channels_alt_text_and_publish(studio) -> None:
    c = studio.login()
    camp = studio.make("galaxy_hub,twitter_2")
    hub_png, x_png = png_bytes(3, 2), png_bytes(2, 3)
    page = studio.page(c, camp.slug)
    assert grab(page).file_inputs == ["file:files"]  # one upload for the whole campaign
    r = studio.submit(
        c,
        camp.slug,
        "save",
        page,
        files=[
            ("file:files", ("Team Photo.PNG", hub_png, "image/png")),
            ("file:files", ("chart.png", x_png, "image/png")),
            ("file:files", ("evil.png", b"<svg onload=alert(1)>", "image/png")),
        ],
    )
    assert r.status_code == 303 and r.headers["location"] == f"/c/{camp.slug}"
    saved = studio.wait_idle(camp.slug)
    assert [(m.name, m.alt_text, m.alt_confirmed, m.uploaded_by) for m in saved.images] == [
        ("team-photo.png", "Mock alt text", False, "Nekrut"),
        ("chart.png", "Mock alt text", False, "Nekrut"),
    ]
    assert (images_dir(camp.slug, studio.cdir) / "team-photo.png").read_bytes() == hub_png
    # on no channel yet, so nothing in the posts and nothing to check before approval
    assert all(not i.images for i in saved.items.values()) and "team-photo.png" not in saved.items["galaxy_hub"].content
    page = studio.page(c, camp.slug)
    assert "evil.png: not a JPEG, PNG or GIF image" in page
    g = grab(page)
    assert g.buttons.get("use:galaxy_hub:team-photo.png") is True and g.buttons.get("use:twitter_2:chart.png") is True
    assert g.buttons.get("approve") is True

    # a channel button puts the image there (saving the page's edits too); the Hub article gets its image line
    r = studio.submit(c, camp.slug, "use:galaxy_hub:team-photo.png", page, set={"content:twitter_2": "My tweet"})
    assert r.status_code == 303 and r.headers["location"] == f"/c/{camp.slug}#files"
    assert studio.submit(c, camp.slug, "use:twitter_2:chart.png").status_code == 303
    saved = studio.load(camp.slug)
    hub, tw = saved.items["galaxy_hub"], saved.items["twitter_2"]
    assert hub.images == ["team-photo.png"] and hub.content.endswith("\n\n![Mock alt text](team-photo.png)")
    assert tw.images == ["chart.png"] and tw.content == "My tweet"
    assert [e.action for e in saved.history[-2:]] == ["image on", "image on"]
    page = studio.page(c, camp.slug)
    assert f'<img src="/c/{camp.slug}/image/team-photo.png" alt="Mock alt text" />' in page  # Hub preview
    assert f'src="/c/{camp.slug}/image/chart.png"' in page
    assert grab(page).buttons.get("unuse:twitter_2:chart.png") is True
    assert "Alt text of team-photo.png not checked yet" in page and "Alt text of chart.png not checked yet" in page
    assert grab(page).buttons.get("approve") is None  # only a disabled type=button
    r = studio.submit(c, camp.slug, "approve", page)
    assert r.status_code == 400 and "Not published yet:" in r.text
    assert studio.published == []

    # human checks the AI alt text (and rewrites one); every channel uses the same alt text
    r = studio.submit(
        c,
        camp.slug,
        "save",
        page,
        set={"alt:chart.png": "Bar chart of\nweekly jobs"},
        add=[("altok:team-photo.png", "on"), ("altok:chart.png", "on")],
    )
    assert r.status_code == 303
    saved = studio.load(camp.slug)
    assert [(m.alt_text, m.alt_confirmed) for m in saved.images] == [
        ("Mock alt text", True),
        ("Bar chart of weekly jobs", True),
    ]

    page = studio.page(c, camp.slug)
    assert grab(page).buttons.get("approve") is True
    assert studio.submit(c, camp.slug, "approve", page).status_code == 303
    studio.wait_idle(camp.slug)
    by_id = {p["id"]: p for p in studio.published}
    assert by_id["galaxy_hub"]["media"] == [("team-photo.png", "Mock alt text", hub_png)]
    assert by_id["twitter_2"]["media"] == [("chart.png", "Bar chart of weekly jobs", x_png)]
    assert studio.load(camp.slug).status == "published"
    # images in published posts stay
    page = studio.page(c, camp.slug)
    assert "In a published post, so it stays." in page and 'value="rmimg:chart.png"' not in page
    assert 'name="file:files"' not in page  # nothing left to add files to


def test_unchecking_alt_text_and_concurrent_alt_edit(studio) -> None:
    a = studio.login()
    b = studio.login("code-editor")
    camp = studio.make("twitter_2")
    m = put_image(camp, "twitter_2", "a.png", png_bytes(), studio.cdir)
    m.alt_text, m.alt_confirmed = "Draft alt", False
    camp.save(studio.cdir)
    page_b = studio.page(b, camp.slug)
    studio.submit(a, camp.slug, "save", set={"alt:a.png": "Better alt"})
    # B only ticks the checkbox on a page showing the old alt text: not confirmed
    studio.submit(b, camp.slug, "save", page_b, add=[("altok:a.png", "on")])
    saved = studio.load(camp.slug)
    assert (saved.images[0].alt_text, saved.images[0].alt_confirmed) == ("Better alt", False)
    assert "changed meanwhile" in studio.page(b, camp.slug)


def test_retry_with_upload_publishes_checked_text(studio) -> None:
    c = studio.login()
    camp = studio.make("galaxy_hub,twitter_2")
    camp.items["twitter_2"].publish_error = "X API HTTP 503"
    camp.save(studio.cdir)
    tweet = camp.items["twitter_2"].content
    r = studio.submit(c, camp.slug, "retry:twitter_2", files=[("file:files", ("photo.png", png_bytes(), "image/png"))])
    assert r.status_code == 303
    saved = studio.wait_idle(camp.slug)
    # the new image waits in Files: the retry posts what the approver checked
    assert [(p["id"], p["content"], p["media"]) for p in studio.published] == [("twitter_2", tweet, [])]
    assert saved.image("photo.png").alt_text == "Mock alt text" and not saved.items["twitter_2"].images


def test_channel_image_limit_and_remove_image(studio) -> None:
    c = studio.login()
    camp = studio.make("twitter_2,linkedin_1")
    files = [("file:files", (f"p{i}.png", png_bytes(i + 1, 1), "image/png")) for i in range(5)]
    assert studio.submit(c, camp.slug, "save", files=files).status_code == 303
    studio.wait_idle(camp.slug)
    for i in range(5):
        studio.submit(c, camp.slug, f"use:twitter_2:p{i}.png")
    saved = studio.load(camp.slug)
    assert saved.items["twitter_2"].images == ["p0.png", "p1.png", "p2.png", "p3.png"]
    page = studio.page(c, camp.slug)
    assert "takes at most 4 images" in page
    studio.submit(c, camp.slug, "use:linkedin_1:p1.png", page)

    r = studio.submit(c, camp.slug, "rmimg:p1.png")
    assert r.status_code == 303 and r.headers["location"].endswith("#files")
    saved = studio.load(camp.slug)
    assert [m.name for m in saved.images] == ["p0.png", "p2.png", "p3.png", "p4.png"]
    assert saved.items["twitter_2"].images == ["p0.png", "p2.png", "p3.png"] and saved.items["linkedin_1"].images == []
    assert not (images_dir(camp.slug, studio.cdir) / "p1.png").exists()
    assert studio.submit(c, camp.slug, "rmimg:../p0.png").status_code == 303
    assert "That image is gone" in studio.page(c, camp.slug)
    studio.submit(c, camp.slug, "use:nope:p0.png")
    assert "reload the page" in studio.page(c, camp.slug)
    assert len(studio.load(camp.slug).images) == 4


def test_image_route_requires_auth_and_rejects_traversal(studio, tmp_path) -> None:
    c = studio.login()
    camp = studio.make("twitter_2")
    data = png_bytes()
    add_image(camp, "a.png", data, "Nekrut", studio.cdir)
    camp.save(studio.cdir)
    url = f"/c/{camp.slug}/image/a.png"

    anon = studio.client()
    r = anon.get(url)
    assert r.status_code == 303 and r.headers["location"] == "/login"

    r = c.get(url)
    assert r.status_code == 200 and r.content == data
    assert r.headers["content-type"] == "image/png" and r.headers["x-content-type-options"] == "nosniff"
    assert "sandbox" in r.headers["content-security-policy"]
    assert c.get(url, headers={"If-None-Match": r.headers["etag"]}).status_code == 304

    folder = images_dir(camp.slug, studio.cdir)
    (folder / "page.html").write_text("<script>alert(1)</script>")
    secret = tmp_path / "secret.png"
    secret.write_bytes(data)
    os.symlink(secret, folder / "link.png")
    for path in (
        f"/c/{camp.slug}/image/missing.png",
        f"/c/{camp.slug}/image/page.html",  # not an image
        f"/c/{camp.slug}/image/link.png",  # symlink out of the images folder
        f"/c/{camp.slug}/image/A.PNG",
        f"/c/{camp.slug}/image/../../{camp.slug}.json",
        f"/c/{camp.slug}/image/..%2F..%2F{camp.slug}.json",
        f"/c/{camp.slug}/image/.%2Fa.png",
        f"/c/{camp.slug}/media/twitter_2/a.png",  # the old per-channel folders are gone
        "/c/../image/a.png",
        "/c/x/image/a.png",
    ):
        assert raw_get(studio, path, c) == 404, path
    assert raw_get(studio, url, c) == 200
    assert raw_get(studio, f"/c/{camp.slug}/image/../../{camp.slug}.json") == 303  # anonymous


def test_an_empty_card_says_why_but_its_text_box_stays_empty(studio, monkeypatch) -> None:
    """A card with no text says the AI is still writing it, or that drafting failed and why, so it never looks like
    a finished empty draft. That note sits outside the text box: the form never carries it, so it can never be
    saved or published as a post, and the empty draft still cannot be approved."""
    def boom(campaign, accounts, mock_llm=False, campaigns_dir=None):
        raise LLMError("gemini API request failed: HTTP 503 — high demand")

    monkeypatch.setattr(web, "fill_campaign", boom)
    c = studio.login()
    csrf = csrf_of(c.get("/").text)
    r = c.post("/new", data={"csrf": csrf, "prompt": "Doomed", "accounts": ["twitter_2", "linkedin_1"], "authors": ""})
    slug = r.headers["location"].rsplit("/", 1)[1]
    studio.wait_idle(slug)

    page = studio.page(c, slug)
    card = page.split('id="twitter_2"', 1)[1].split("</section>", 1)[0]
    assert "No draft text." in card and "The last job failed: gemini API request failed: HTTP 503" in card
    fields = dict(grab(page).fields)
    assert fields["content:twitter_2"].strip() == "" and fields["content:linkedin_1"].strip() == ""

    # Saving the page and trying to approve it leaves the drafts empty, refuses, and posts nothing
    assert studio.submit(c, slug, "save", page).status_code == 303
    assert all(not i.content for i in studio.load(slug).items.values())
    refused = studio.submit(c, slug, "approve")
    assert "draft is empty" in refused.text
    assert studio.published == [] and all(not i.content for i in studio.load(slug).items.values())

    # While a job runs, the card says the AI is writing it, still outside the (empty) text box
    camp = studio.load(slug)
    camp.busy = "Gemini: critiquing the draft (2/4)"
    camp.save(studio.cdir)
    page = studio.page(c, slug)
    card = page.split('id="twitter_2"', 1)[1].split("</section>", 1)[0]
    assert "The AI is writing this draft" in card and "critiquing the draft (2/4)" in card
    assert "No draft text." not in card
    assert dict(grab(page).fields).get("content:twitter_2", "").strip() == ""


def test_job_failure_reports_error_and_regenerate(studio, monkeypatch) -> None:
    def boom(campaign, accounts, mock_llm=False, campaigns_dir=None):
        raise LLMError("claude CLI failed (exit 1): quota")

    monkeypatch.setattr(web, "fill_campaign", boom)
    c = studio.login()
    csrf = csrf_of(c.get("/").text)
    r = c.post("/new", data={"csrf": csrf, "prompt": "Doomed", "accounts": ["twitter_2", "linkedin_1"], "authors": ""})
    slug = r.headers["location"].rsplit("/", 1)[1]
    saved = studio.wait_idle(slug)
    assert saved.chat[-1].role == "system" and saved.chat[-1].text == "Error: claude CLI failed (exit 1): quota"
    alert = wait_for(lambda: [s for s in studio.slack if s.startswith(":x:")], what="failure slack")[0]
    assert "Generating drafts failed" in alert and "quota" in alert and f"/c/{slug}|" in alert
    page = studio.page(c, slug)
    assert "msg-error" in page and grab(page).buttons.get("regenerate") is True

    monkeypatch.setattr(web, "fill_campaign", campaign_mod.fill_campaign)
    assert studio.submit(c, slug, "regenerate", page).status_code == 303
    saved = studio.wait_idle(slug)
    assert all(i.content for i in saved.items.values())
    assert 'value="regenerate"' not in studio.page(c, slug)


def test_linkedin_token_warning(studio, monkeypatch) -> None:
    now = 1_900_000_000.0
    expiry = {"value": {"active": True, "expires_at": int(now + 3 * 86400), "status": "active"}}
    monkeypatch.setenv("LINKEDIN_1_ACCESS_TOKEN", "tok")
    monkeypatch.setattr(li_pub, "linkedin_token_expiry", lambda acc: expiry["value"])
    app = studio.app
    app.check_linkedin_tokens(now)
    assert set(app.token_warnings) == {"linkedin_1"}
    assert "expires on" in app.token_warnings["linkedin_1"] and "in 3 days" in app.token_warnings["linkedin_1"]
    assert len([s for s in studio.slack if s.startswith(":warning:")]) == 1
    app.check_linkedin_tokens(now + 3600)
    assert len([s for s in studio.slack if s.startswith(":warning:")]) == 1  # at most once a day
    c = studio.login()
    assert "linkedin-oauth" in c.get("/").text and "expires on" in c.get("/").text

    app.check_linkedin_tokens(now + 25 * 3600)
    assert len([s for s in studio.slack if s.startswith(":warning:")]) == 2

    expiry["value"] = None  # not checkable right now: keep the warning
    app.check_linkedin_tokens(now)
    assert "linkedin_1" in app.token_warnings
    expiry["value"] = {"active": True, "expires_at": int(now + 30 * 86400), "status": "active"}
    app.check_linkedin_tokens(now)
    assert app.token_warnings == {}
    expiry["value"] = {"active": False, "expires_at": None, "status": "revoked"}
    app.check_linkedin_tokens(now + 3 * 86400)
    assert "no longer valid" in app.token_warnings["linkedin_1"]


def test_serve_refuses_without_setup(cfg, tmp_path, monkeypatch) -> None:
    cdir = tmp_path / "campaigns"
    assert web.serve(cfg, port=0, campaigns_dir=cdir) == 1  # no users
    auth.add_user("nekrut", "approver")
    assert web.serve(cfg, port=0, campaigns_dir=cdir) == 1  # no OAuth app
    monkeypatch.setenv("GITHUB_OAUTH_CLIENT_ID", "cid")
    monkeypatch.setenv("GITHUB_OAUTH_CLIENT_SECRET", "secret")
    assert web.serve(cfg, port=0, campaigns_dir=cdir) == 1  # no public URL


def test_old_campaign_renders(studio) -> None:
    c = studio.login()
    studio.cdir.mkdir(parents=True, exist_ok=True)
    (studio.cdir / "2026-01-01-old.json").write_text(
        '{"slug": "2026-01-01-old", "prompt": "Old one", "url": null, "created_at": "2026-01-01T00:00:00+00:00",'
        ' "status": "draft", "items": {"twitter_2": {"account_id": "twitter_2", "account_name": "X", "platform":'
        ' "twitter", "max_length": 280, "enabled": true, "content": "old tweet", "published": false,'
        ' "publish_url": null, "publish_error": null}}}'
    )
    page = studio.page(c, "2026-01-01-old")
    assert "old tweet" in page and grab(page).buttons.get("approve") is True
    assert "Old one" in c.get("/").text


def test_parse_form_browser_multipart() -> None:
    boundary = "----WebKitFormBoundaryAbC123"
    png = png_bytes()
    body = (
        (
            f"--{boundary}\r\n"
            'Content-Disposition: form-data; name="csrf"\r\n\r\n'
            "tok\r\n"
            f"--{boundary}\r\n"
            'Content-Disposition: form-data; name="content:twitter_2"\r\n\r\n'
        ).encode()
        + "Line one\r\nÜnïcode — 🚀\r\n".encode()
        + (
            f"\r\n--{boundary}\r\n"
            'Content-Disposition: form-data; name="file:galaxy_hub"; filename="Übersicht Foto.png"\r\n'
            "Content-Type: image/png\r\n\r\n"
        ).encode()
        + png
        + b"\r\n"
        + (
            f"--{boundary}\r\n"
            'Content-Disposition: form-data; name="file:twitter_2"; filename=""\r\n'
            "Content-Type: application/octet-stream\r\n\r\n"
            f"\r\n--{boundary}--\r\n"
        ).encode()
    )
    form = web.parse_form(body, f"multipart/form-data; boundary={boundary}")
    assert form.get("csrf") == "tok"
    assert form.get("content:twitter_2") == "Line one\nÜnïcode — 🚀\n"
    (up,) = form.files["file:galaxy_hub"]
    assert up.filename == "Übersicht Foto.png" and up.data == png
    assert form.files["file:twitter_2"][0].data == b""
    urlencoded = web.parse_form(b"a=1&b=x+y&b=%C3%BC&c=", "application/x-www-form-urlencoded")
    assert form.getlist("nope") == [] and urlencoded.getlist("b") == ["x y", "ü"] and urlencoded.get("c") == ""


def test_request_too_large(studio) -> None:
    c = studio.login()
    camp = studio.make("twitter_2")
    host, port = studio.base.rsplit("//", 1)[1].split(":")
    conn = http.client.HTTPConnection(host, int(port), timeout=10)
    conn.putrequest("POST", f"/c/{camp.slug}")
    conn.putheader("Cookie", f"outreach_session={c.cookies.get('outreach_session')}")
    conn.putheader("Content-Type", "application/x-www-form-urlencoded")
    conn.putheader("Content-Length", str(web.MAX_BODY_BYTES + 1))
    conn.endheaders()
    assert conn.getresponse().status == 413
    conn.close()


def test_hub_preview_is_safe(studio) -> None:
    c = studio.login()
    camp = studio.make("galaxy_hub")
    hub = camp.items["galaxy_hub"]
    hub.content += (
        "\n\n[click](javascript:alert(1)) <script>alert(2)</script> <img src=x onerror=alert(3)>"
        "\n\n![remote](https://evil.example/x.png) ![local](./chart.png)"
    )
    camp.save(studio.cdir)
    page = studio.page(c, camp.slug)
    preview = page.split('<article class="hub">', 1)[1].split("</article>", 1)[0]
    assert 'href="javascript:' not in preview and "<script>" not in preview and "<img src=x" not in preview
    assert "&lt;script&gt;" in preview
    assert f'src="/c/{camp.slug}/image/chart.png"' in preview
    assert 'src="https://evil.example/x.png"' in preview  # left alone; CSP img-src 'self' blocks it


def test_hostile_or_broken_hub_frontmatter(studio) -> None:
    c = studio.login("code-editor")
    camp = studio.make("galaxy_hub")
    # unquoted colon: saved as typed (nothing lost), with the YAML error, and approval waits
    r = studio.submit(c, camp.slug, "save", set={"content:galaxy_hub": "---\ntitle: Galaxy 26.0: faster\n---\n\nBody."})
    assert r.status_code == 303
    assert studio.load(camp.slug).items["galaxy_hub"].content == "---\ntitle: Galaxy 26.0: faster\n---\n\nBody."
    page = studio.page(c, camp.slug)
    assert page.count("not valid YAML") == 2  # the save error and the approval checklist
    # tags: 5 (used to 500 every viewer) and an alias bomb render fine
    for frontmatter in ("title: T\ntags: 5", "a: &a [x, x, x, x, x, x, x, x, x]\nb: &b [*a, *a, *a, *a, *a, *a, *a, *a]\ntitle: *b"):
        stored = studio.load(camp.slug)
        stored.items["galaxy_hub"].content = f"---\n{frontmatter}\n---\n\nBody."
        stored.save(studio.cdir)
        start = time.monotonic()
        r = c.get(f"/c/{camp.slug}")
        assert r.status_code == 200 and time.monotonic() - start < 2 and len(r.text) < 200_000


def test_upload_and_chat_in_one_submit(studio, monkeypatch) -> None:
    calls = []

    def fake_chat(prompt, url, accounts, current, transcript, message, user, authors=None, images=None, mock_llm=False, sources=None):
        calls.append({"transcript": list(transcript), "message": message, "user": user, "images": images})
        return ChatReply(reply="Put it in the article.", drafts={}, images={"galaxy_hub": ["photo.png"]})

    monkeypatch.setattr(campaign_mod, "chat_turn", fake_chat)
    c = studio.login()
    camp = studio.make("galaxy_hub,twitter_2")
    r = studio.submit(
        c,
        camp.slug,
        "chat",
        set={"chat_message": "put the photo in the article"},
        files=[("file:files", ("photo.png", png_bytes(), "image/png"))],
    )
    assert r.status_code == 303
    saved = studio.wait_idle(camp.slug)
    (call,) = calls
    # alt text first: the AI picks images by what they show
    assert call["images"] == [ImageInfo("photo.png", "Mock alt text", ())]
    # the AI gets the request once, as the new message, not also as an earlier turn
    assert ("Nekrut", "put the photo in the article") not in call["transcript"]
    hub = saved.items["galaxy_hub"]
    assert hub.images == ["photo.png"] and hub.content.endswith("![Mock alt text](photo.png)")
    assert saved.chat[0].text == "put the photo in the article"
    assert saved.chat[1].role == "assistant" and saved.chat[1].changed == ["galaxy_hub"]


def test_files_pane_adds_and_removes_documents(studio, monkeypatch) -> None:
    from outreach_studio import sources as sources_mod

    poster_page = "Galaxy poster P12 by Ramona Okafor. " * 20
    monkeypatch.setattr(
        sources_mod,
        "read_url",
        lambda url, transport=None: sources_mod.Extracted("url", url, "html", "text/html", poster_page, title="Posters"),
    )
    c = studio.login("code-editor")
    camp = studio.make("linkedin_1")
    r = studio.submit(
        c,
        camp.slug,
        "save",
        set={"source_urls": "https://bds.example.org/posters"},
        files=[("file:files", ("notes.md", b"# Notes\n\nGalaxy poster P12", "text/markdown"))],
    )
    assert r.status_code == 303
    saved = studio.load(camp.slug)
    assert [(s.label, s.added_by) for s in saved.sources] == [
        ("notes.md", "editor1"),
        ("https://bds.example.org/posters", "editor1"),
    ]
    assert saved.busy is None  # nothing reruns: ask the chat to use them
    page = studio.page(c, camp.slug)
    assert "<b>Documents and web pages</b>" in page and grab(page).buttons.get("rmsrc:notes.md") is True

    # limits count what the campaign already has; a refused upload says to attach the files again
    monkeypatch.setattr(web, "MAX_SOURCE_FILES", 1)
    studio.submit(c, camp.slug, "save", page, files=[("file:files", ("more.md", b"more", "text/markdown"))])
    page = studio.page(c, camp.slug)
    assert "remove one in Files first. Attach the files again." in page
    assert [s.label for s in studio.load(camp.slug).sources] == ["notes.md", "https://bds.example.org/posters"]

    assert studio.submit(c, camp.slug, "rmsrc:notes.md", page).status_code == 303
    saved = studio.load(camp.slug)
    assert [s.label for s in saved.sources] == ["https://bds.example.org/posters"]
    assert not (sources_dir(camp.slug, studio.cdir) / "notes.md").exists()
    assert (saved.history[-1].action, saved.history[-1].detail) == ("removed source", "notes.md")
    assert studio.submit(c, camp.slug, "rmsrc:notes.md").status_code == 303
    assert "That document is gone" in studio.page(c, camp.slug)


@pytest.mark.skipif(not shutil.which("node"), reason="node not installed")
def test_js_x_counter_matches_python(tmp_path) -> None:
    from outreach_studio.publishers.twitter import x_weighted_length

    js = web._JS.split("const XRE", 1)[1].split("document.querySelectorAll('textarea[data-counter]')", 1)[0]
    script = tmp_path / "xlen.js"
    script.write_text("const XRE" + js + "console.log(JSON.stringify(JSON.parse(process.argv[2]).map(xlen)));")
    samples = [
        "hello",
        "see https://example.org/a/very/long/path?with=query",
        "galaxyproject.org rocks",
        "日本語のテキスト",
        "🚀 launch 🎉",
        "café",
        "x" * 300,
        "Try usegalaxy.eu and https://galaxyproject.org/news/ now!",
        "“Smart quotes” — dashes – and ellipsis…",
        "Two links: https://a.org/x https://b.com/y?z=1",
        "bit.ly/3abcXYZ and bit.ly alone",
        "galaxy.ac.uk/news (https://x.org/a). me@galaxyproject.org",
        "E.coli, node.js, usegalaxy.eu, www.galaxyproject.org/news/!",
        "a." * 2000,
    ]
    out = subprocess.run(
        ["node", str(script), json.dumps(samples)], capture_output=True, text=True, timeout=30, check=False
    )
    assert out.returncode == 0, out.stderr
    assert json.loads(out.stdout) == [x_weighted_length(s) for s in samples]


def test_serve_starts_and_clears_stale_jobs(cfg, tmp_path, monkeypatch) -> None:
    cdir = tmp_path / "campaigns"
    camp = create_campaign_draft("Stale", cfg.select_accounts("twitter_2"), mock_llm=True, campaigns_dir=cdir)
    camp.busy = "Publishing…"
    camp.save(cdir)
    auth.add_user("nekrut", "approver")
    monkeypatch.setenv("GITHUB_OAUTH_CLIENT_ID", "cid")
    monkeypatch.setenv("GITHUB_OAUTH_CLIENT_SECRET", "secret")
    monkeypatch.setenv("OUTREACH_PUBLIC_URL", "https://outreach.example.ts.net")
    seen = {}

    def stop_at_once(self, poll_interval=0.5):
        seen["address"], seen["app"] = self.server_address, self.app
        raise KeyboardInterrupt

    monkeypatch.setattr(web.DashboardServer, "serve_forever", stop_at_once)
    assert web.serve(cfg, port=0, campaigns_dir=cdir) == 0
    assert seen["address"][0] == "127.0.0.1"
    assert seen["app"].public_url == "https://outreach.example.ts.net" and seen["app"].secure_cookies
    saved = Campaign.load_slug(camp.slug, cdir)
    assert saved.busy is None and "server restart" in saved.chat[-1].text


def test_second_server_keeps_running_jobs(cfg, tmp_path, monkeypatch) -> None:
    cdir = tmp_path / "campaigns"
    camp = create_campaign_draft("Running", cfg.select_accounts("twitter_2"), mock_llm=True, campaigns_dir=cdir)
    camp.busy = "Publishing…"
    camp.save(cdir)
    auth.add_user("nekrut", "approver")
    monkeypatch.setenv("GITHUB_OAUTH_CLIENT_ID", "cid")
    monkeypatch.setenv("GITHUB_OAUTH_CLIENT_SECRET", "secret")
    monkeypatch.setenv("OUTREACH_PUBLIC_URL", "https://studio.test")
    first = web.DashboardServer(("127.0.0.1", 0), web.DashboardApp(cfg, campaigns_dir=cdir))
    try:
        assert web.serve(cfg, port=first.server_address[1], campaigns_dir=cdir) == 1
    finally:
        first.server_close()
    assert Campaign.load_slug(camp.slug, cdir).busy == "Publishing…"  # still the first server's job


def test_secrets_file_warning(tmp_path) -> None:
    env = tmp_path / ".env"
    assert web.secrets_file_warning(env) is None  # no file
    env.write_text("X=1")
    env.chmod(0o644)
    assert "chmod 600" in web.secrets_file_warning(env)
    env.chmod(0o600)
    assert web.secrets_file_warning(env) is None


def test_new_campaign_limit_per_user(studio) -> None:
    c = studio.login()
    for n in range(web.MAX_ACTIVE_JOBS_PER_USER):
        camp = studio.make("twitter_2")
        camp.busy, camp.created_by = "Generating drafts…", "Nekrut"
        camp.save(studio.cdir)
    csrf = csrf_of(c.get("/").text)
    r = c.post("/new", data={"csrf": csrf, "prompt": "One more", "accounts": ["twitter_2"], "authors": ""})
    assert r.status_code == 429 and "running job" in r.text
    assert len(list_campaigns(studio.cdir)) == web.MAX_ACTIVE_JOBS_PER_USER
    editor = studio.login("code-editor")  # others are not affected
    csrf = csrf_of(editor.get("/").text)
    r = editor.post("/new", data={"csrf": csrf, "prompt": "Editor's", "accounts": ["twitter_2"], "authors": ""})
    assert r.status_code == 303
    studio.wait_idle(r.headers["location"].rsplit("/", 1)[1])


def test_social_preview_and_counter_markup(studio) -> None:
    c = studio.login()
    camp = studio.make("twitter_2,linkedin_1")
    camp.items["twitter_2"].content = "New: https://galaxyproject.org/news/?a=1&b=2 <b>bold</b>"
    camp.save(studio.cdir)
    page = studio.page(c, camp.slug)
    assert '<a href="https://galaxyproject.org/news/?a=1&amp;b=2" target="_blank" rel="noopener noreferrer">' in page
    assert "&lt;b&gt;bold&lt;/b&gt;" in page and "<b>bold</b>" not in page
    assert 'data-kind="x"' in page and 'data-max="280"' in page and 'data-counter="cnt-twitter_2"' in page
    assert 'id="cnt-twitter_2">' in page and f"{campaign_mod.item_length(camp.items['twitter_2'])} / 280 chars" in page


def test_busy_page_shows_progress_and_polls_status(studio, monkeypatch) -> None:
    c = studio.login()
    camp = studio.make()
    release = threading.Event()
    monkeypatch.setattr(web, "run_chat", lambda *a, **k: release.wait(10) and ChatReply(reply="Done.", drafts={}))
    r = studio.submit(c, camp.slug, "chat", set={"chat_message": "make it shorter"})
    assert r.status_code == 303 and r.headers["location"].endswith("#chat")
    page = studio.page(c, camp.slug)
    # spinner + label in the chat, the top note and the sticky action bar, with a running timer
    html_part = page.split("<main", 1)[1].split("<script>")[0]
    assert html_part.count('class="spin"') == 3 and 'class="msg msg-assistant thinking"' in html_part
    assert re.search(r'class="elapsed" data-elapsed="\d+">0:0\d<', page)
    assert f'id="job" hidden data-busy="AI is working…" data-status="/c/{camp.slug}/status"' in page
    # the page script polls instead of reloading every few seconds; the meta refresh is only the no-JS fallback
    assert '<noscript><meta http-equiv="refresh" content="4"></noscript>' in page
    status = c.get(f"/c/{camp.slug}/status")
    assert status.headers["content-type"] == "application/json" and status.headers["cache-control"] == "no-store"
    assert status.json()["busy"] == "AI is working…" and isinstance(status.json()["elapsed"], int)
    assert "connect-src 'self'" in r.headers["content-security-policy"]
    release.set()
    studio.wait_idle(camp.slug)
    assert c.get(f"/c/{camp.slug}/status").json() == {"busy": None, "elapsed": None}
    page = studio.page(c, camp.slug)
    main = page.split("<main", 1)[1].split("<script>")[0]
    assert 'id="job"' not in main and "thinking" not in main and 'class="spin"' not in main
    assert camp.slug not in studio.app.job_started


def test_gemini_pipeline_stages_show_as_the_job_label(studio, monkeypatch) -> None:
    from outreach_studio import generator

    c = studio.login()
    camp = studio.make()
    staged, release = threading.Event(), threading.Event()

    def chat(*a, **k):
        generator._report("Gemini: critiquing the draft (2/4)")
        staged.set()
        release.wait(10)
        return ChatReply(reply="Done.", drafts={})

    monkeypatch.setattr(web, "run_chat", chat)
    studio.submit(c, camp.slug, "chat", set={"chat_message": "tighten it"})
    assert staged.wait(10)
    assert c.get(f"/c/{camp.slug}/status").json()["busy"] == "Gemini: critiquing the draft (2/4)"
    assert "Gemini: critiquing the draft (2/4)" in studio.page(c, camp.slug)
    release.set()
    studio.wait_idle(camp.slug)
    generator._report("stray progress after the job")  # the hook is gone once the job ends
    assert studio.load(camp.slug).busy is None


def test_status_needs_sign_in_and_a_real_campaign(studio) -> None:
    camp = studio.make()
    anon = studio.client()
    assert anon.get(f"/c/{camp.slug}/status").status_code == 303
    assert studio.login().get("/c/2099-01-01-nope/status").status_code == 404


def test_static_files_are_public_and_whitelisted(studio) -> None:
    anon = studio.client()
    svg = anon.get("/static/galaxy-mark.svg")
    assert svg.status_code == 200 and svg.headers["content-type"] == "image/svg+xml" and b"<svg" in svg.content
    font = anon.get("/static/atkinson-hyperlegible-latin-700-normal.woff2")
    assert font.status_code == 200 and font.headers["content-type"] == "font/woff2" and font.content[:4] == b"wOF2"
    assert "max-age" in font.headers["cache-control"]
    for bad in ("/static/atkinson-hyperlegible-OFL.txt", "/static/%2e%2e/web.py", "/static/", "/static/web.py"):
        assert anon.get(bad).status_code == 404
    assert anon.get("/static/../web.py").status_code == 303  # normalized to /web.py: sign-in required, nothing served
    login = anon.get("/login")
    assert "font-src 'self'" in login.headers["content-security-policy"]
    assert 'src="/static/galaxy-mark.svg"' in login.text and '<span>Outreach Studio</span>' in login.text


def test_campaign_header_and_authors_from_the_hub_article(studio) -> None:
    c = studio.login()
    camp = studio.make(authors=())
    camp.authors = []  # an older campaign: authors live only in the article
    hub = camp.items["galaxy_hub"]
    hub.content = hub.content.replace("title:", "title: Orbit preprint\nold_title:", 1)
    hub.content = re.sub(r"authorship:\n(\s+- .+\n)+", "authorship:\n  - nekrut\n  - spond\n", hub.content)
    camp.save(studio.cdir)
    page = studio.page(c, camp.slug)
    assert '<h1>Orbit preprint</h1>' in page and "<title>Orbit preprint — Outreach Studio</title>" in page
    assert dict(grab(page).fields)["authors"] == "nekrut, spond"
    # untouched on save: the article keeps its list and campaign.authors stays empty
    assert studio.submit(c, camp.slug, "save", page).status_code == 303
    assert studio.load(camp.slug).authors == [] and "- spond" in studio.load(camp.slug).items["galaxy_hub"].content


def test_job_warnings_land_in_the_campaign_chat_and_slack(studio) -> None:
    from outreach_studio import generator

    camp = studio.make(accounts="linkedin_1")

    def step(campaign):
        generator._report("Gemini stopped early (a step did not finish): these drafts skipped the style editing.", "warn")
        return ":memo: Drafts ready"

    assert studio.app.start_job(camp.slug, "Generating drafts…", step)
    done = studio.wait_idle(camp.slug)
    assert done.chat[-1].role == "system" and done.chat[-1].text.startswith("Gemini stopped early")
    assert done.history[-1].action == "warning"
    assert wait_for(lambda: [s for s in studio.slack if s.startswith(":memo: Drafts ready\n:warning: Gemini stopped")])


def test_dashboard_video_card_and_assets_workflow(studio) -> None:
    mp4 = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + b"\x00" * 24
    srt = b"1\n00:00:00,000 --> 00:00:02,000\nSam: Welcome to Galaxy Studio Set A.\n"
    editor = studio.login("code-editor")
    csrf = csrf_of(editor.get("/").text)

    r = editor.post(
        "/new",
        data={
            "csrf": csrf,
            "prompt": "This Galactic Life Episode 1 cartoon launch",
            "url": "https://galaxyproject.org/agents/",
            "video_url": "https://youtu.be/2xEFtTS3DSk",
            "video_title": "Ep 1: Sam & Bam",
            "video_series_url": "/this-galactic-life/",
            "authors": "nekrut",
            "accounts": ["galaxy_hub", "linkedin_1"],
        },
        files=[
            ("file:files", ("thumb.png", png_bytes(), "image/png")),
            ("file:files", ("ep1.srt", srt, "application/x-subrip")),
            ("file:files", ("clip.mp4", mp4, "video/mp4")),
        ],
    )
    assert r.status_code == 303
    slug = r.headers["location"].rsplit("/", 1)[1]
    camp = studio.wait_idle(slug)
    assert camp.video_url == "https://youtu.be/2xEFtTS3DSk"
    assert camp.video_thumbnail == "thumb.png"
    assert {a.name for a in camp.video_assets} == {"ep1.srt", "clip.mp4"}
    assert 'src="https://www.youtube-nocookie.com/embed/2xEFtTS3DSk"' in camp.items["galaxy_hub"].content

    page = studio.page(editor, slug)
    assert 'class="video-preview-card"' in page
    assert "https://www.youtube-nocookie.com/embed/2xEFtTS3DSk" in page
    assert "/this-galactic-life/" in page

    # Download and remove video asset
    dl = editor.get(f"/c/{slug}/video/ep1.srt")
    assert dl.status_code == 200 and b"Galaxy Studio Set A" in dl.content
    assert "attachment" in dl.headers["content-disposition"]

    # Update video_url and remove clip.mp4
    r = studio.submit(editor, slug, "save", page, set={"video_url": "https://youtu.be/l2DSGWFEzyM"})
    assert r.status_code == 303
    updated = studio.load(slug)
    assert 'src="https://www.youtube-nocookie.com/embed/l2DSGWFEzyM"' in updated.items["galaxy_hub"].content

    assert studio.submit(editor, slug, "rmvid:clip.mp4").status_code == 303
    assert [a.name for a in studio.load(slug).video_assets] == ["ep1.srt"]


def test_dashboard_galaxy_notification_card_and_approver_gated_publish(studio, monkeypatch) -> None:
    from outreach_studio.config import AccountConfig

    studio.app.cfg.accounts["galaxy_notification"] = AccountConfig(
        id="galaxy_notification",
        platform="galaxy_notification",
        group="Galaxy Project",
        name="Galaxy Broadcast Notification",
        env_prefix="GALAXY",
        enabled=True,
        preselect=False,
        max_length=280,
        auto_merge=False,
        persona="Short non-fatiguing Galaxy broadcast.",
    )
    broadcasts = []
    monkeypatch.setattr(
        campaign_mod,
        "publish_to_galaxy_notification",
        lambda acc, content, dry_run=False: (
            broadcasts.append((acc.id, json.loads(content)))
            or PublishResult(
                account_id=acc.id,
                account_name=acc.name,
                platform="galaxy_notification",
                success=True,
                post_id="bcast-1",
                url="https://usegalaxy.org/admin/notifications",
                content=content,
            )
        ),
    )

    editor = studio.login("code-editor")
    approver = studio.login("code-approver")
    camp = studio.make("linkedin_1,galaxy_notification")

    # Card renders preview, JSON export, curl command, and structured fields
    ed_page = studio.page(editor, camp.slug)
    assert "/api/notifications/broadcast" in ed_page
    assert "Copy JSON payload" in ed_page and "Copy curl" in ed_page
    assert 'name="notif_subject:galaxy_notification"' in ed_page
    assert "broadcast:galaxy_notification" not in grab(ed_page).buttons

    # Editor can edit subject, message, variant, expiration_hours, and action_links
    r = studio.submit(
        editor,
        camp.slug,
        "save",
        ed_page,
        set={
            "notif_subject:galaxy_notification": "Try Galaxy Agents Today",
            "notif_message:galaxy_notification": "Inspect reproducible agent runs directly on UseGalaxy.",
            "notif_variant:galaxy_notification": "warning",
            "notif_exp:galaxy_notification": "72",
            "notif_label1:galaxy_notification": "Open Galaxy Agents",
            "notif_url1:galaxy_notification": "https://galaxyproject.org/agents/",
        },
    )
    assert r.status_code == 303
    saved_notif = json.loads(studio.load(camp.slug).items["galaxy_notification"].content)
    assert saved_notif["subject"] == "Try Galaxy Agents Today"
    assert saved_notif["variant"] == "warning" and saved_notif["expiration_hours"] == 72
    assert saved_notif["action_links"] == [{"action_name": "Open Galaxy Agents", "link": "https://galaxyproject.org/agents/"}]

    # Editor POSTing broadcast action directly is rejected with 403
    r = studio.submit(editor, camp.slug, "broadcast:galaxy_notification")
    assert r.status_code == 403 and "Only approvers can publish" in r.text

    # Approver without GALAXY_ADMIN_API_KEY: gated button disabled, direct POST rejected with 400
    ap_page = studio.page(approver, camp.slug)
    assert "Set <code>GALAXY_ADMIN_API_KEY</code>" in ap_page
    assert "broadcast:galaxy_notification" not in grab(ap_page).buttons
    r = studio.submit(approver, camp.slug, "broadcast:galaxy_notification", ap_page)
    assert r.status_code == 400 and "GALAXY_ADMIN_API_KEY" in r.text

    # Bulk `approve` publishes linkedin_1 and NEVER auto-publishes galaxy_notification, even when key IS set
    monkeypatch.setenv("GALAXY_ADMIN_API_KEY", "gxy-admin-key")
    ap_page = studio.page(approver, camp.slug)
    assert grab(ap_page).buttons.get("broadcast:galaxy_notification") is True
    r = studio.submit(approver, camp.slug, "approve", ap_page)
    assert r.status_code == 303
    after_bulk = studio.wait_idle(camp.slug)
    assert after_bulk.items["linkedin_1"].published
    assert not after_bulk.items["galaxy_notification"].published
    assert broadcasts == []

    # Approver clicks gated `broadcast:galaxy_notification` button -> publishes broadcast!
    ap_page2 = studio.page(approver, camp.slug)
    r = studio.submit(approver, camp.slug, "broadcast:galaxy_notification", ap_page2)
    assert r.status_code == 303
    done = studio.wait_idle(camp.slug)
    assert done.items["galaxy_notification"].published and done.status == "published"
    assert len(broadcasts) == 1 and broadcasts[0][1]["subject"] == "Try Galaxy Agents Today"


def test_serve_allow_unconfigured_oauth_starts_cleanly(cfg, tmp_path, monkeypatch) -> None:
    cdir = tmp_path / "campaigns"
    auth.add_user("nekrut", "approver")
    monkeypatch.setenv("OUTREACH_PUBLIC_URL", "https://outreach.example.ts.net")
    # Default strict mode refuses when GITHUB_OAUTH_CLIENT_ID/SECRET are missing
    assert web.serve(cfg, port=0, campaigns_dir=cdir) == 1
    # --allow-unconfigured-oauth starts cleanly (login page serves 200, /auth/github serves 503 setup banner)
    monkeypatch.setattr(web.DashboardServer, "serve_forever", lambda self, poll_interval=0.5: (_ for _ in ()).throw(KeyboardInterrupt()))
    assert web.serve(cfg, port=0, campaigns_dir=cdir, allow_unconfigured_oauth=True) == 0


# ---------------------------------------------------------------------------
# Importing images from somewhere other than an upload
# ---------------------------------------------------------------------------


def _hub_with_post(tmp_path, monkeypatch) -> None:
    """A Galaxy Hub checkout holding one merged news post with two images, one of them with alt text."""
    post = tmp_path / "hub" / "content" / "news" / "2026" / "2026-10-21-ibsb2026"
    post.mkdir(parents=True)
    (post / "index.md").write_text('# IBSB\n\n![View of Jena](./jena.png)\n\n![](./plain.png)\n', encoding="utf-8")
    (post / "jena.png").write_bytes(png_bytes(800, 600))
    (post / "plain.png").write_bytes(png_bytes(640, 480))
    monkeypatch.setattr(galaxy_hub, "DEFAULT_HUB_LOCAL_PATH", tmp_path / "hub")


def test_images_are_imported_from_a_merged_hub_post(studio, tmp_path, monkeypatch) -> None:
    _hub_with_post(tmp_path, monkeypatch)
    c = studio.login()
    camp = studio.make("galaxy_hub,linkedin_1")

    # Find them: nothing is in the campaign yet, the page just shows what the post has
    r = studio.submit(c, camp.slug, "find-images", set={"import_find": "2026-10-21-ibsb2026"})
    assert r.status_code == 200
    assert "Images from Galaxy Hub news post 2026-10-21-ibsb2026" in r.text
    assert "jena.png" in r.text and "Alt text: View of Jena" in r.text
    assert studio.load(camp.slug).images == []
    # Galaxy's own post: no republish box, and both images start ticked
    assert "may be republished by the Galaxy Project" not in r.text
    assert r.text.count('name="pick"') == 2 and r.text.count('name="pick" value="jena.png" checked') == 1

    # Import them, with what the browser would send back from that picker
    r = studio.submit(c, camp.slug, "import-images", page=r.text)
    assert r.status_code == 303 and r.headers["location"].endswith("#files")
    saved = studio.wait_idle(camp.slug)
    assert [m.name for m in saved.images] == ["jena.png", "plain.png"]
    assert (images_dir(camp.slug, studio.cdir) / "jena.png").read_bytes() == png_bytes(800, 600)
    # the alt text the post wrote comes across; the bare one is drafted by the AI, and neither is confirmed
    assert saved.image("jena.png").alt_text == "View of Jena"
    assert saved.image("plain.png").alt_text and not saved.image("plain.png").alt_confirmed
    # they are on no channel: someone clicks one, or asks the AI
    assert [i.images for i in saved.items.values()] == [[], []]
    page = studio.page(c, camp.slug)
    assert "Imported 2 images" in page and "1 with alt text from there" in page
    studio.submit(c, camp.slug, "use:linkedin_1:jena.png", page)
    assert studio.load(camp.slug).items["linkedin_1"].images == ["jena.png"]


def test_importing_from_outside_galaxy_needs_a_second_yes(studio, tmp_path, monkeypatch) -> None:
    page_html = '<html><body><img src="/figure.png" alt="A workflow"></body></html>'
    from outreach_studio import sources as sources_mod

    monkeypatch.setattr(sources_mod, "_addresses", lambda host, port: ["93.184.216.34"])
    real_fetch = sources_mod.fetch
    answers = {
        "https://news.example.org/post": httpx.Response(200, html=page_html),
        "https://news.example.org/figure.png": httpx.Response(
            200, content=png_bytes(900, 600), headers={"content-type": "image/png"}
        ),
    }
    transport = httpx.MockTransport(lambda rq: answers.get(str(rq.url), httpx.Response(404)))
    monkeypatch.setattr(
        sources_mod, "fetch", lambda url, t=None, max_bytes=sources_mod.MAX_SOURCE_BYTES: real_fetch(url, transport, max_bytes)
    )
    monkeypatch.setattr(image_import_mod, "fetch", sources_mod.fetch)

    c = studio.login()
    camp = studio.make("linkedin_1")
    r = studio.submit(c, camp.slug, "find-images", set={"import_find": "https://news.example.org/post"})
    assert r.status_code == 200 and "Images from web page news.example.org" in r.text
    # Off by default: the box is unticked and the republish warning is there
    assert "These images come from outside the Galaxy Project" in r.text
    assert 'name="pick" value="https://news.example.org/figure.png"' in r.text
    assert "checked" not in r.text.split('name="pick"')[1].split(">")[0]

    # Ticking an image but not the republish box imports nothing
    picked = [("pick", "https://news.example.org/figure.png")]
    r = studio.submit(c, camp.slug, "import-images", page=r.text, add=picked)
    assert r.status_code == 200 and "say these images may be republished" in r.text
    assert studio.load(camp.slug).images == []

    # With both, it comes in and keeps the alt text the page gave it
    r = studio.submit(c, camp.slug, "import-images", page=r.text, add=picked + [("import_ok", "1")])
    assert r.status_code == 303
    saved = studio.wait_idle(camp.slug)
    assert [m.name for m in saved.images] == ["figure.png"]
    assert saved.image("figure.png").alt_text == "A workflow"


def test_a_reference_that_goes_nowhere_says_so_and_changes_nothing(studio, tmp_path, monkeypatch) -> None:
    from outreach_studio.sources import SourceError

    _hub_with_post(tmp_path, monkeypatch)
    monkeypatch.setattr(image_import_mod, "fetch", lambda *a, **kw: (_ for _ in ()).throw(SourceError("HTTP 404")))
    c = studio.login()
    camp = studio.make("linkedin_1")
    # A near miss and a reference that is neither an address nor a folder: both come back as a note on the page
    r = studio.submit(c, camp.slug, "find-images", set={"import_find": "2026-10-21-ibsb-2026"})
    assert r.status_code == 303 and r.headers["location"].endswith("#files")
    assert "Did you mean 2026-10-21-ibsb2026" in studio.page(c, camp.slug)
    studio.submit(c, camp.slug, "find-images", set={"import_find": "yesterday's post"})
    assert "use a Galaxy Hub news address" in studio.page(c, camp.slug)
    assert studio.load(camp.slug).images == []


def test_the_hub_import_box_brings_a_posts_images_in_before_drafting(studio, tmp_path, monkeypatch) -> None:
    """The prompt names a merged post and the box is ticked: its images are in Files, with their alt text,
    before the AI writes a word, so the drafts can place them. Collection runs outside app.lock."""
    import threading

    _hub_with_post(tmp_path, monkeypatch)
    seen = {}
    can_acquire: list[bool] = []
    real_generate = campaign_mod.generate_posts
    real_collect_hub = web.collect_hub_images_from_text

    def spy_collect_hub(*args, **kw):
        def probe() -> None:
            got = studio.app.lock.acquire(blocking=False)
            can_acquire.append(got)
            if got:
                studio.app.lock.release()

        t = threading.Thread(target=probe)
        t.start()
        t.join()
        return real_collect_hub(*args, **kw)

    def spy(*args, images=None, **kw):
        seen["images"] = [(i.name, i.alt) for i in images or []]
        return real_generate(*args, images=images, **kw)

    monkeypatch.setattr(web, "collect_hub_images_from_text", spy_collect_hub)
    monkeypatch.setattr(campaign_mod, "generate_posts", spy)
    c = studio.login()
    index = c.get("/").text
    # off by default
    assert 'name="import_hub_images" value="1">' in index
    data = {
        "csrf": csrf_of(index),
        "prompt": "take a look at https://galaxyproject.org/news/2026-10-21-ibsb2026/ and craft posts; "
        "pull images from the news item to include in posts",
        "accounts": ["linkedin_1"],
        "authors": "",
        "import_hub_images": "1",
    }
    r = c.post("/new", data=data, files=[("file:files", ("", b"", "application/octet-stream"))])
    assert r.status_code == 303, r.text[:400]
    assert can_acquire == [True]
    slug = r.headers["location"].rsplit("/", 1)[1]
    saved = studio.wait_idle(slug)

    assert [m.name for m in saved.images] == ["jena.png", "plain.png"]
    assert saved.image("jena.png").alt_text == "View of Jena"  # straight from the post, not drafted
    assert saved.items["linkedin_1"].images == []  # on no channel: a person or the AI places them
    # the AI was told what it had to work with, before writing
    assert seen["images"] == [("jena.png", "View of Jena"), ("plain.png", saved.image("plain.png").alt_text)]
    assert any("Imported 2 image(s) from Galaxy Hub" in m.text for m in saved.chat)


def test_the_hub_import_box_does_nothing_when_no_post_is_named(studio, tmp_path, monkeypatch) -> None:
    _hub_with_post(tmp_path, monkeypatch)
    c = studio.login()
    index = c.get("/").text
    data = {"csrf": csrf_of(index), "prompt": "Announce the new release", "accounts": ["linkedin_1"],
            "authors": "", "import_hub_images": "1"}
    r = c.post("/new", data=data, files=[("file:files", ("", b"", "application/octet-stream"))])
    slug = r.headers["location"].rsplit("/", 1)[1]
    saved = studio.wait_idle(slug)
    assert saved.images == []
    assert any("No Galaxy Hub news post named in the prompt" in m.text for m in saved.chat)


def test_unticked_the_hub_import_box_leaves_the_prompt_alone(studio, tmp_path, monkeypatch) -> None:
    _hub_with_post(tmp_path, monkeypatch)
    c = studio.login()
    index = c.get("/").text
    data = {"csrf": csrf_of(index), "prompt": "see https://galaxyproject.org/news/2026-10-21-ibsb2026/",
            "accounts": ["linkedin_1"], "authors": ""}
    r = c.post("/new", data=data, files=[("file:files", ("", b"", "application/octet-stream"))])
    slug = r.headers["location"].rsplit("/", 1)[1]
    saved = studio.wait_idle(slug)
    assert saved.images == [] and not any("Imported" in m.text for m in saved.chat)


def test_import_picker_escapes_detail_html() -> None:
    origin = image_import_mod.Origin(
        kind="page",
        ref="https://news.example.org/post",
        label="web page news.example.org",
        external=True,
        candidates=[
            image_import_mod.Candidate(
                key="https://news.example.org/a.png",
                name="a.png",
                detail='<script>alert("xss")</script>',
                preview="https://news.example.org/a.png",
            )
        ],
    )
    rendered = web._import_picker(origin, "")
    assert "<script>" not in rendered and "&lt;script&gt;alert(&quot;xss&quot;)&lt;/script&gt;" in rendered


def test_importing_images_from_attached_document_with_spaced_name_and_outside_lock(studio, monkeypatch) -> None:
    import io
    import zipfile

    from outreach_studio import sources as sources_mod
    from outreach_studio.campaign import add_source, source_key
    from outreach_studio.sources import Extracted

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("word/document.xml", "<xml/>")
        z.writestr("word/media/image1.png", png_bytes(900, 600))

    c = studio.login()
    camp = studio.make("linkedin_1")
    src = add_source(
        camp,
        Extracted("file", "Program 2026.docx", "docx", sources_mod.DOCX_TYPE, "Talks", buf.getvalue()),
        "nekrut",
        studio.cdir,
    )
    camp.save(studio.cdir)
    key = source_key(src)
    assert key != src.label  # sanitized file name differs from display label

    # Clicking Import images on the attached document renders the picker with source:<key>
    r = studio.submit(c, camp.slug, f"find-images:source:{key}")
    assert r.status_code == 200 and f'name="import_ref" value="source:{key}"' in r.text

    # Collecting the picked image must happen outside app.lock (another thread can acquire it)
    can_acquire: list[bool] = []
    real_collect = web.collect

    def spy_collect(*args, **kwargs):
        import threading

        def probe() -> None:
            got = studio.app.lock.acquire(blocking=False)
            can_acquire.append(got)
            if got:
                studio.app.lock.release()

        t = threading.Thread(target=probe)
        t.start()
        t.join()
        return real_collect(*args, **kwargs)

    monkeypatch.setattr(web, "collect", spy_collect)

    r = studio.submit(
        c,
        camp.slug,
        "import-images",
        page=r.text,
        add=[("pick", "word/media/image1.png"), ("import_ok", "1")],
    )
    assert r.status_code == 303 and r.headers["location"].endswith("#files")
    assert can_acquire == [True]
    saved = studio.wait_idle(camp.slug)
    assert [m.name for m in saved.images] == ["program-2026-1.png"]
