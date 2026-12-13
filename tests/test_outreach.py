from __future__ import annotations

import base64
import getpass
import hashlib
import json
import os
import subprocess
import tempfile
import threading
import time
from typing import ClassVar

import httpx
import pytest
import yaml
from conftest import GIF, JPEG, REPO, FakeResponse, png_bytes

from outreach_studio import auth, cli, generator, notify
from outreach_studio import campaign as campaign_mod
from outreach_studio.campaign import (
    MAX_IMAGE_BYTES,
    Campaign,
    ChatMessage,
    MediaItem,
    add_image,
    apply_chat_reply,
    approval_problems,
    clear_stale_busy,
    create_campaign_draft,
    draft_alt_texts,
    format_markdown_report,
    image_listing,
    images_dir,
    item_length,
    list_campaigns,
    media_files,
    new_campaign,
    normalize_hub_content,
    publish_campaign,
    remove_image,
    run_chat,
    set_channel_image,
    sniff_image_type,
)
from outreach_studio.config import StudioConfig
from outreach_studio.generator import ChatReply, ImageInfo, LLMError
from outreach_studio.publishers import MediaFile, PublishResult
from outreach_studio.publishers import galaxy_hub as hub_pub
from outreach_studio.publishers import galaxy_social as social_pub
from outreach_studio.publishers import linkedin as li_pub
from outreach_studio.publishers.twitter import X_MAX_IMAGES, build_oauth1_header, x_weighted_length


def put_image(c: Campaign, account_id: str, filename: str, data: bytes, user: str | None, cdir) -> MediaItem:
    """Add an image to the campaign's Files and put it on one channel."""
    m = add_image(c, filename, data, user, cdir)
    assert set_channel_image(c, account_id, m.name, True) is None
    return m


def _frontmatter(md: str) -> dict:
    assert md.startswith("---\n")
    return yaml.safe_load(md.split("---\n", 2)[1])


def _cli_proc(cmd, stdout: str, returncode: int = 0, stderr: str = "") -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(cmd, returncode, stdout=stdout, stderr=stderr)


def _stream(result_text: str, **extra) -> str:
    events = [
        {"type": "system", "subtype": "init", "model": "opus"},
        {"type": "assistant", "message": {"content": [{"type": "text", "text": "thinking aloud"}]}},
        {"type": "result", "subtype": "success", "is_error": False, "result": result_text, **extra},
    ]
    return "\n".join([json.dumps(events[0]), "not json at all", json.dumps(events[1]), json.dumps(events[2])]) + "\n"


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------


def test_accounts_yaml(cfg) -> None:
    assert set(cfg.accounts) == {"galaxy_hub", "twitter_1", "twitter_2", "linkedin_1", "linkedin_2"}
    assert not cfg.accounts["twitter_1"].enabled
    assert cfg.accounts["linkedin_2"].platform == "galaxy_social"
    assert cfg.accounts["linkedin_2"].auto_merge is False
    assert "nekrut" not in cfg.accounts["galaxy_hub"].persona  # authors come from the campaign
    assert [a.id for a in cfg.select_accounts("all")] == ["galaxy_hub", "twitter_2", "linkedin_1", "linkedin_2"]
    assert [a.id for a in cfg.select_accounts("twitter")] == ["twitter_2"]
    with pytest.raises(ValueError):
        cfg.select_accounts("nope")


def test_real_accounts_yaml_has_x_off_and_the_galaxy_social_channels() -> None:
    real = StudioConfig.load(REPO / "accounts.yaml")
    assert not any(a.platform == "twitter" for a in real.select_accounts("all"))
    social = [a for a in real.accounts.values() if a.platform == "galaxy_social"]
    assert all(len(a.media) == 1 and a.repo == "usegalaxy-eu/galaxy-social" and not a.auto_merge for a in social)
    # every enabled channel in galaxy-social's plugins.yml (2026-10-31), except its markdown cache
    assert {a.media[0] for a in social} == {
        "linkedin-galaxyproject", "linkedin-brc", "bluesky-galaxyproject", "mastodon-galaxyproject",
        "mastodon-eu-freiburg", "matrix-eu-announce", "bluesky-brc", "mastodon-brc", "bluesky-vgp", "mastodon-vgp",
    }
    assert all(a.max_length <= 300 for a in social if a.media[0].startswith("bluesky-"))
    assert [a.id for a in real.select_accounts("all") if a.preselect] == ["galaxy_hub", "linkedin_1", "linkedin_2"]


# ---------------------------------------------------------------------------
# Generator
# ---------------------------------------------------------------------------


def test_extract_json_keeps_inner_code_fences() -> None:
    article = "Intro\n\n```bash\nplanemo run {x}\n```\n"
    text = "Sure! Here you go:\n```json\n" + json.dumps({"galaxy_hub": article, "twitter_2": "hi"}) + "\n```"
    assert generator._extract_json(text) == {"galaxy_hub": article.strip(), "twitter_2": "hi"}


def test_parse_json_object_errors() -> None:
    with pytest.raises(LLMError, match="valid JSON"):
        generator._parse_json_object("no json here")
    with pytest.raises(LLMError, match="JSON object"):
        generator._parse_json_object("[1, 2]")


def test_claude_cli_stream_json(monkeypatch) -> None:
    seen = {}

    def fake_run(cmd, **kwargs):
        seen["cmd"], seen["kwargs"] = cmd, kwargs
        seen["mode"], seen["listing"] = os.stat(kwargs["cwd"]).st_mode & 0o777, os.listdir(kwargs["cwd"])
        return _cli_proc(cmd, _stream('{"twitter_2": "hello"}'))

    monkeypatch.setenv("ANTHROPIC_API_KEY", "")
    monkeypatch.setattr(generator.subprocess, "run", fake_run)
    assert generator._call_claude_cli("SYS", "USER PROMPT", None) == '{"twitter_2": "hello"}'

    cmd = seen["cmd"]
    assert cmd[:2] == ["claude", "-p"]
    assert cmd[cmd.index("--input-format") + 1] == "stream-json"
    assert cmd[cmd.index("--output-format") + 1] == "stream-json"
    assert cmd[cmd.index("--model") + 1] == "opus"
    assert cmd[cmd.index("--system-prompt") + 1] == "SYS"
    assert cmd[cmd.index("--setting-sources") + 1] == "local"
    assert cmd[cmd.index("--tools") + 1] == ""
    assert "ANTHROPIC_API_KEY" not in seen["kwargs"]["env"]
    # a fresh private dir, not the shared /tmp where anyone could plant .claude/settings.local.json
    workdir = seen["kwargs"]["cwd"]
    assert workdir != tempfile.gettempdir() and seen["mode"] == 0o700 and seen["listing"] == []
    assert not os.path.exists(workdir)
    message = json.loads(seen["kwargs"]["input"])
    assert message["type"] == "user"
    assert message["message"]["content"] == [{"type": "text", "text": "USER PROMPT"}]


def test_claude_cli_image_and_model_override(monkeypatch) -> None:
    seen = {}

    def fake_run(cmd, **kwargs):
        seen["cmd"], seen["input"] = cmd, kwargs["input"]
        return _cli_proc(cmd, _stream('"A bar chart of tool usage."'))

    monkeypatch.setattr(generator.subprocess, "run", fake_run)
    monkeypatch.setenv("OUTREACH_LLM_PROVIDER", "claude-cli")
    monkeypatch.setenv("OUTREACH_LLM_MODEL", "sonnet")
    data = png_bytes()
    assert generator.draft_alt_text(data, "image/png", "post text") == "A bar chart of tool usage."
    assert seen["cmd"][seen["cmd"].index("--model") + 1] == "sonnet"
    content = json.loads(seen["input"])["message"]["content"]
    assert content[0]["type"] == "image"
    assert content[0]["source"] == {
        "type": "base64",
        "media_type": "image/png",
        "data": base64.standard_b64encode(data).decode(),
    }
    assert "post text" in content[1]["text"]


def test_claude_cli_errors(monkeypatch) -> None:
    def run_with(stdout: str, rc: int = 0, stderr: str = ""):
        monkeypatch.setattr(generator.subprocess, "run", lambda cmd, **kw: _cli_proc(cmd, stdout, rc, stderr))

    run_with("", rc=1, stderr="not logged in")
    with pytest.raises(LLMError, match=r"exit 1.*not logged in"):
        generator._call_claude_cli("s", "u", None)

    run_with(json.dumps({"type": "result", "subtype": "error_max_turns", "is_error": True, "result": "too long"}))
    with pytest.raises(LLMError, match="too long"):
        generator._call_claude_cli("s", "u", None)

    def timeout(cmd, **kw):
        raise subprocess.TimeoutExpired(cmd, 900)

    monkeypatch.setattr(generator.subprocess, "run", timeout)
    with pytest.raises(LLMError, match="timed out"):
        generator._call_claude_cli("s", "u", None)


def test_alt_text_uses_agy_directly_and_falls_back_for_other_apis(monkeypatch) -> None:
    # With agy configured, image alt text goes straight to agy (no claude CLI needed!)
    seen = {}
    monkeypatch.setenv("OUTREACH_LLM_PROVIDER", "agy")
    monkeypatch.setenv("OUTREACH_LLM_MODEL", "gemini-4-hydrogen-high")
    monkeypatch.setattr(generator.shutil, "which", lambda name: "/usr/bin/agy" if name == "agy" else None)
    monkeypatch.setattr(generator, "_call_claude_cli", lambda *a, **k: pytest.fail("agy should draft alt text directly"))
    monkeypatch.setattr(
        generator,
        "_call_agy",
        lambda s, u, model, effort=None, sources=None, image=None: seen.update(model=model, image=image) or "A bar chart",
    )
    assert generator.draft_alt_text(png_bytes(), "image/png", "ctx") == "A bar chart"
    assert seen["model"] == "gemini-4-hydrogen-high" and seen["image"][1] == "image/png"
    assert not generator.alt_text_uses_claude_fallback()

    # For API providers without image wiring (e.g. openai), fall back to claude CLI if installed, else raise clearly
    monkeypatch.setenv("OUTREACH_LLM_PROVIDER", "openai")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    monkeypatch.setattr(generator.shutil, "which", lambda name: None)
    with pytest.raises(LLMError, match="claude CLI"):
        generator.draft_alt_text(png_bytes(), "image/png", "ctx")
    assert generator.draft_alt_text(png_bytes(), "image/png", "ctx", mock_llm=True) == "Mock alt text"
    assert generator.alt_text_uses_claude_fallback()

    seen_cli = {}
    monkeypatch.setattr(generator.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(
        generator,
        "_call_claude_cli",
        lambda s, u, model, image: seen_cli.update(model=model, image=image) or "A chart",
    )
    assert generator.draft_alt_text(png_bytes(), "image/png", "ctx") == "A chart"
    assert seen_cli["model"] is None and seen_cli["image"][1] == "image/png"


def test_run_agy_image_writes_sandbox_file_and_skips_pipeline(monkeypatch, tmp_path) -> None:
    from pathlib import Path

    captured = {}

    class _FakeProc:
        returncode = 0

        def __init__(self, cmd, cwd, **_kw):
            captured["cmd"] = cmd
            captured["files"] = sorted(p.name for p in Path(cwd).iterdir())
            captured["task"] = (Path(cwd) / "task.md").read_text(encoding="utf-8")
            self.stdout = iter([json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": "A cosmic cyclops."}}) + "\n"])

        def poll(self):
            return 0

        def wait(self):
            return 0

    monkeypatch.setenv("OUTREACH_AGY_HOME", str(tmp_path / "agy-home"))
    monkeypatch.setenv("OUTREACH_AGY_AUTH", "api-key")
    monkeypatch.setenv("GEMINI_API_KEY", "gk")
    monkeypatch.setattr(generator.shutil, "which", lambda name: "/usr/bin/agy")
    monkeypatch.setattr(generator.subprocess, "Popen", _FakeProc)

    out = generator._call_agy("SYS", "CTX", "gemini-4-hydrogen-high", "high", image=(png_bytes(), "image/png"))
    assert out == "A cosmic cyclops."
    assert "image.png" in captured["files"]
    assert "work" not in captured["files"]  # skips 4-agent writing pipeline
    assert "--agent" not in captured["cmd"]
    assert "image.png" in captured["cmd"][captured["cmd"].index("-p") + 1]

    # Verify dashboard AI banner no longer mentions Claude when agy handles both text and alt text
    from outreach_studio import web

    monkeypatch.setenv("OUTREACH_LLM_PROVIDER", "agy")
    note = web._ai_note()
    assert "Text and image alt text are written by" in note
    assert "Claude" not in note


def test_generate_posts_via_cli_enforces_authors_and_limits(monkeypatch, cfg) -> None:
    hub = "---\ntitle: Big news\ncontributions:\n  authorship: [nekrut]\n  funding: [nsf]\n---\n\nThe body."
    payload = {"galaxy_hub": hub, "twitter_2": "word " * 100, "extra": "ignored"}
    seen = {}

    def fake_run(cmd, **kwargs):
        seen["system"] = cmd[cmd.index("--system-prompt") + 1]
        seen["input"] = kwargs["input"]
        return _cli_proc(cmd, _stream("```json\n" + json.dumps(payload) + "\n```"))

    monkeypatch.setenv("OUTREACH_LLM_PROVIDER", "claude-cli")
    monkeypatch.setattr(generator.subprocess, "run", fake_run)
    accounts = [cfg.accounts["galaxy_hub"], cfg.accounts["twitter_2"]]
    posts = generator.generate_posts("Big news", accounts, url="https://example.org/x", authors=["alice", "bob"])

    assert [p.account_id for p in posts] == ["galaxy_hub", "twitter_2"]
    meta = _frontmatter(posts[0].content)
    assert meta["contributions"] == {"authorship": ["alice", "bob"], "funding": ["nsf"]}
    assert meta["title"] == "Big news"
    # kept whole, never cut (approval flags the length): cutting broke trailing links
    assert posts[1].content == ("word " * 100).strip() and x_weighted_length(posts[1].content) > 280
    assert "authorship: [alice, bob]" in seen["system"]
    assert "https://example.org/x" in json.loads(seen["input"])["message"]["content"][0]["text"]


def test_generate_posts_keeps_trailing_link(monkeypatch, cfg) -> None:
    tweet = "A" * 262 + " https://galaxyproject.org/news/2026-10-29-release/"
    monkeypatch.setattr(generator, "_complete", lambda *a, **k: json.dumps({"twitter_2": tweet, "linkedin_1": "L" * 3500}))
    x, li = generator.generate_posts("x", [cfg.accounts["twitter_2"], cfg.accounts["linkedin_1"]])
    assert x.content == tweet and x_weighted_length(tweet) == 286
    assert li.content == "L" * 3500


def test_gemini_key_stays_out_of_urls_and_errors(monkeypatch) -> None:
    seen = {}
    key = "AIzaSECRET123"

    def fake_post(url, **kwargs):
        seen["url"], seen["kwargs"] = url, kwargs
        request = httpx.Request("POST", url, params=kwargs.get("params"))
        raise httpx.HTTPStatusError(
            f"Client error '429 Too Many Requests' for url '{request.url}'", request=request,
            response=httpx.Response(429, request=request),
        )

    monkeypatch.setattr(httpx, "post", fake_post)
    monkeypatch.setenv("OUTREACH_LLM_PROVIDER", "gemini")
    monkeypatch.setenv("GEMINI_API_KEY", key)
    monkeypatch.setenv("OUTREACH_LLM_RETRIES", "1")  # this is about the message, not the retrying
    with pytest.raises(LLMError) as err:
        generator._complete("s", "u")
    assert str(err.value) == "gemini API request failed: HTTP 429"
    assert key not in seen["url"] and "params" not in seen["kwargs"]
    assert seen["kwargs"]["headers"]["x-goog-api-key"] == key


def test_llm_calls_are_capped(monkeypatch) -> None:
    running, peak, lock = [0], [0], threading.Lock()

    def slow(system_prompt, user_prompt, model, image=None):
        with lock:
            running[0] += 1
            peak[0] = max(peak[0], running[0])
        time.sleep(0.1)
        with lock:
            running[0] -= 1
        return "{}"

    monkeypatch.setenv("OUTREACH_LLM_PROVIDER", "claude-cli")
    monkeypatch.setattr(generator, "_call_claude_cli", slow)
    threads = [threading.Thread(target=generator._complete, args=("s", "u")) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert peak[0] == generator.MAX_CONCURRENT_LLM_CALLS


def test_alt_text_refuses_images_over_claude_limit(monkeypatch) -> None:
    monkeypatch.setattr(generator, "_complete", lambda *a, **k: pytest.fail("must not call the LLM"))
    with pytest.raises(LLMError, match="too large for AI alt text"):
        generator.draft_alt_text(b"\0" * (generator.MAX_ALT_IMAGE_BYTES + 1), "image/jpeg", "ctx")
    assert len(base64.b64encode(b"\0" * generator.MAX_ALT_IMAGE_BYTES)) <= 5 * 1024 * 1024


def test_generate_posts_missing_channel(monkeypatch, cfg) -> None:
    monkeypatch.setattr(generator, "_complete", lambda *a, **k: '{"twitter_2": "hi"}')
    with pytest.raises(LLMError, match="linkedin_1"):
        generator.generate_posts("x", [cfg.accounts["twitter_2"], cfg.accounts["linkedin_1"]])


def test_no_llm_available(monkeypatch) -> None:
    monkeypatch.setattr(generator.shutil, "which", lambda name: None)
    with pytest.raises(LLMError, match="No LLM available"):
        generator._complete("s", "u")


def test_mock_generate_posts_distinct_and_within_limits(cfg) -> None:
    accounts = cfg.select_accounts("all")
    posts = generator.generate_posts(
        "We launched a new tool for reproducible workflows " * 6,
        accounts,
        url="https://example.org/t",
        mock_llm=True,
        authors=["alice"],
    )
    assert len({p.content for p in posts}) == len(accounts)
    by_id = {p.account_id: p for p in posts}
    assert x_weighted_length(by_id["twitter_2"].content) <= 280
    assert _frontmatter(by_id["galaxy_hub"].content)["contributions"]["authorship"] == ["alice"]
    for p in posts:
        assert p.platform == "galaxy_hub" or len(p.content) <= cfg.accounts[p.account_id].max_length


def test_chat_turn_image_choices(monkeypatch, cfg) -> None:
    def fake_complete(system_prompt, user_prompt, image=None, sources=None):
        return json.dumps(
            {
                "reply": "Moved the photo.",
                "drafts": {},
                "images": {"linkedin_1": ["./photo.png", "nope.png", "photo.png"], "twitter_2": ["chart.png"], "bogus": []},
            }
        )

    monkeypatch.setattr(generator, "_complete", fake_complete)
    accounts = [cfg.accounts["twitter_2"], cfg.accounts["linkedin_1"]]
    images = [ImageInfo("photo.png", "A group photo"), ImageInfo("chart.png", "A chart", ("twitter_2",))]
    reply = generator.chat_turn("p", None, accounts, {"twitter_2": "t", "linkedin_1": "l"}, [], "m", "bob", images=images)
    # only real channels and images; unchanged lists are left out
    assert reply.images == {"linkedin_1": ["photo.png"]} and reply.drafts == {}
    assert generator.chat_turn("p", None, accounts, {}, [], "m", "bob", images=images, mock_llm=True).images == {}


def test_prompts_list_the_campaign_images(cfg) -> None:
    accounts = [cfg.accounts["galaxy_hub"], cfg.accounts["twitter_2"]]
    images = [ImageInfo("photo.png", "A group photo", ("galaxy_hub",)), ImageInfo("chart.png", "")]
    system = generator._build_system_prompt(accounts, images=images)
    assert "- `photo.png`: A group photo (on galaxy_hub)" in system and "- `chart.png`: no alt text yet (on no channel)" in system
    assert '"images": {"<account_id>": ["<file name>"]}' in system
    assert "inline exactly once" in system and "`photo.png` (A group photo)" in system
    plain = generator._build_system_prompt(accounts)
    assert "Images in the campaign" not in plain and '"images"' not in plain
    chat = generator._build_chat_system_prompt(accounts, images=images)
    assert '"images" only the channels whose images change' in chat


def test_generate_posts_takes_the_ai_image_choice(monkeypatch, cfg) -> None:
    accounts = [cfg.accounts["galaxy_hub"], cfg.accounts["linkedin_1"]]
    hub = "---\ntitle: T\ntease: t\n---\n\nBody\n\n![A photo](photo.png)"
    answer = {"drafts": {"galaxy_hub": hub, "linkedin_1": "post"}, "images": {"galaxy_hub": ["photo.png"]}}
    monkeypatch.setattr(generator, "_complete", lambda *a, **k: json.dumps(answer))
    posts = generator.generate_posts("p", accounts, images=[ImageInfo("photo.png", "A photo")])
    assert [(p.account_id, p.images) for p in posts] == [("galaxy_hub", ["photo.png"]), ("linkedin_1", [])]
    # without images in Files the answer is the plain map, and posts say nothing about images
    monkeypatch.setattr(generator, "_complete", lambda *a, **k: json.dumps(answer["drafts"]))
    assert [p.images for p in generator.generate_posts("p", accounts)] == [None, None]


def test_chat_turn_returns_only_changed_drafts(monkeypatch, cfg) -> None:
    seen = {}

    def fake_complete(system_prompt, user_prompt, image=None, sources=None):
        seen["system"], seen["user"] = system_prompt, user_prompt
        return json.dumps(
            {
                "reply": "Shortened the tweet.",
                "drafts": {"twitter_2": "new tweet", "linkedin_1": "same post", "bogus": "x", "linkedin_2": "  "},
            }
        )

    monkeypatch.setattr(generator, "_complete", fake_complete)
    accounts = [cfg.accounts["twitter_2"], cfg.accounts["linkedin_1"], cfg.accounts["linkedin_2"]]
    current = {"twitter_2": "old tweet", "linkedin_1": "same post", "linkedin_2": "org post"}
    transcript = [("alice", "make it fun"), ("assistant", "Done, made it fun.")]
    reply = generator.chat_turn(
        "Topic",
        "https://example.org",
        accounts,
        current,
        transcript,
        "shorter please",
        "bob",
        images=[ImageInfo("t.png", "", ("twitter_2",))],
    )
    assert reply == ChatReply(reply="Shortened the tweet.", drafts={"twitter_2": "new tweet"})
    assert "[alice] make it fun" in seen["user"] and "[assistant] Done, made it fun." in seen["user"]
    assert "New message from bob:\nshorter please" in seen["user"]
    assert '"twitter_2": "old tweet"' in seen["user"]
    assert "`t.png` (no alt text yet)" in seen["system"]


# ---------------------------------------------------------------------------
# X / Twitter
# ---------------------------------------------------------------------------


def test_x_weighted_length() -> None:
    assert x_weighted_length("hello") == 5
    assert x_weighted_length("see https://example.org/a/very/long/path?with=query") == 4 + 23
    assert x_weighted_length("galaxyproject.org rocks") == 23 + 6
    assert x_weighted_length("日本") == 4
    assert x_weighted_length("🚀") == 2
    assert x_weighted_length("café") == x_weighted_length("cafe\u0301") == 4  # NFC


def test_x_weighted_length_links_like_x() -> None:
    # bare links on any country TLD with a path, or below another label
    assert x_weighted_length("bit.ly/3abcXYZ") == 23 and x_weighted_length("youtu.be/dQw4w9WgXcQ") == 23
    assert x_weighted_length("galaxy.ac.uk/news") == 23 and x_weighted_length("galaxy.ac.uk") == 23
    assert x_weighted_length("bit.ly") == 6  # X does not link a bare one-label country domain
    assert x_weighted_length("usegalaxy.eu") == 23 and x_weighted_length("galaxyproject.org.uk") == 23
    # trailing punctuation is not part of the link
    assert x_weighted_length("(https://x.org/a)") == 25
    assert x_weighted_length("See https://x.org/a.") == 4 + 23 + 1
    assert x_weighted_length("Visit galaxyproject.org/news/, now") == 6 + 23 + 5
    # not links
    assert x_weighted_length("me@galaxyproject.org") == 20
    assert x_weighted_length("E.coli and node.js") == 18
    assert X_MAX_IMAGES == 4


def test_x_weighted_length_is_linear() -> None:
    for text in ("a." * 50_000, "a-" * 50_000, "https://" + "." * 100_000, "x.y/" * 25_000):
        start = time.monotonic()
        x_weighted_length(text)
        assert time.monotonic() - start < 1.0, text[:12]


def test_oauth1_signature_header() -> None:
    header = build_oauth1_header(
        "POST",
        "https://api.x.com/2/tweets",
        api_key="ckey",
        api_secret="csecret",
        access_token="atoken",
        access_token_secret="asecret",
    )
    assert header.startswith("OAuth ")
    assert 'oauth_consumer_key="ckey"' in header and 'oauth_token="atoken"' in header
    assert 'oauth_signature="' in header


# ---------------------------------------------------------------------------
# LinkedIn
# ---------------------------------------------------------------------------


def test_escape_little_text() -> None:
    assert li_pub.escape_little_text("plain text, ok!") == "plain text, ok!"
    for ch in "\\|{}@[]()<>#*_~":
        assert li_pub.escape_little_text(f"a{ch}b") == f"a\\{ch}b"
    assert li_pub.escape_little_text("#Galaxy @nekrut (v2)") == "\\#Galaxy \\@nekrut \\(v2\\)"


class FakeLinkedIn:
    def __init__(self, post_status: int = 201, init_status: int = 200) -> None:
        self.posts: list[tuple[str, dict]] = []
        self.puts: list[tuple[str, dict]] = []
        self.post_status = post_status
        self.init_status = init_status

    def post(self, url, **kwargs):
        self.posts.append((url, kwargs))
        if url.endswith("/images?action=initializeUpload"):
            n = sum(1 for u, _ in self.posts if u.endswith("initializeUpload"))
            return FakeResponse(
                self.init_status,
                {"value": {"uploadUrl": f"https://upload.test/{n}", "image": f"urn:li:image:{n}"}},
                text="init failed" if self.init_status >= 400 else "",
            )
        if url.endswith("/rest/posts"):
            if self.post_status >= 400:
                return FakeResponse(self.post_status, text='{"message": "bad"}')
            return FakeResponse(self.post_status, headers={"x-restli-id": "urn:li:share:123"})
        raise AssertionError(f"unexpected POST {url}")

    def put(self, url, **kwargs):
        self.puts.append((url, kwargs))
        return FakeResponse(201)

    def body(self) -> dict:
        return next(kw["json"] for u, kw in self.posts if u.endswith("/rest/posts"))


@pytest.fixture()
def linkedin(monkeypatch, cfg):
    fake = FakeLinkedIn()
    monkeypatch.setattr(httpx, "post", fake.post)
    monkeypatch.setattr(httpx, "put", fake.put)
    monkeypatch.setenv("LINKEDIN_1_ACCESS_TOKEN", "li-token")
    monkeypatch.setenv("LINKEDIN_1_AUTHOR_URN", "urn:li:person:abc")
    return fake, cfg.accounts["linkedin_1"]


def _media(tmp_path, n: int) -> list[MediaFile]:
    files = []
    for i in range(1, n + 1):
        path = tmp_path / f"img{i}.png"
        path.write_bytes(png_bytes(i, i))
        files.append(MediaFile(path=path, name=path.name, content_type="image/png", alt_text=f"alt {i}"))
    return files


def test_linkedin_publish_text_only(linkedin) -> None:
    fake, acc = linkedin
    res = li_pub.publish_to_linkedin(acc, "Hello #Galaxy @team (beta)")
    assert res.success and res.post_id == "urn:li:share:123"
    assert res.url == "https://www.linkedin.com/feed/update/urn:li:share:123/"
    url, kwargs = fake.posts[-1]
    assert url == "https://api.linkedin.com/rest/posts"
    assert kwargs["headers"]["Authorization"] == "Bearer li-token"
    assert kwargs["headers"]["X-Restli-Protocol-Version"] == "2.0.0"
    assert kwargs["headers"]["LinkedIn-Version"] == "202610"
    assert kwargs["json"] == {
        "author": "urn:li:person:abc",
        "commentary": "Hello \\#Galaxy \\@team \\(beta\\)",
        "visibility": "PUBLIC",
        "distribution": {"feedDistribution": "MAIN_FEED", "targetEntities": [], "thirdPartyDistributionChannels": []},
        "lifecycleState": "PUBLISHED",
        "isReshareDisabledByAuthor": False,
    }
    assert fake.puts == []


def test_linkedin_publish_one_image(linkedin, tmp_path) -> None:
    fake, acc = linkedin
    media = _media(tmp_path, 1)
    res = li_pub.publish_to_linkedin(acc, "With a picture", media=media)
    assert res.success
    init_url, init_kw = fake.posts[0]
    assert init_url == "https://api.linkedin.com/rest/images?action=initializeUpload"
    assert init_kw["json"] == {"initializeUploadRequest": {"owner": "urn:li:person:abc"}}
    assert fake.puts == [("https://upload.test/1", fake.puts[0][1])]
    assert fake.puts[0][1]["headers"]["Authorization"] == "Bearer li-token"
    assert fake.puts[0][1]["content"] == media[0].path.read_bytes()
    assert fake.body()["content"] == {"media": {"id": "urn:li:image:1", "altText": "alt 1"}}


def test_linkedin_publish_two_images(linkedin, tmp_path, monkeypatch) -> None:
    fake, acc = linkedin
    monkeypatch.setenv("LINKEDIN_API_VERSION", "202701")
    res = li_pub.publish_to_linkedin(acc, "Two pictures", media=_media(tmp_path, 2))
    assert res.success
    assert [u for u, _ in fake.puts] == ["https://upload.test/1", "https://upload.test/2"]
    assert fake.body()["content"] == {
        "multiImage": {
            "images": [{"id": "urn:li:image:1", "altText": "alt 1"}, {"id": "urn:li:image:2", "altText": "alt 2"}]
        }
    }
    assert all(kw["headers"]["LinkedIn-Version"] == "202701" for _, kw in fake.posts)


def test_linkedin_publish_errors_never_raise(linkedin, tmp_path, monkeypatch) -> None:
    fake, acc = linkedin
    fake.post_status = 422
    res = li_pub.publish_to_linkedin(acc, "x")
    assert not res.success and res.error.startswith("LinkedIn API HTTP 422")

    fake.init_status = 403
    res = li_pub.publish_to_linkedin(acc, "x", media=_media(tmp_path, 1))
    assert not res.success and "LinkedIn image upload HTTP 403" in res.error

    many = _media(tmp_path, 1) * 21
    fake.posts.clear()
    res = li_pub.publish_to_linkedin(acc, "x", media=many)
    assert not res.success and "at most 20" in res.error and fake.posts == []

    monkeypatch.delenv("LINKEDIN_1_ACCESS_TOKEN")
    res = li_pub.publish_to_linkedin(acc, "x")
    assert not res.success and "Missing credentials" in res.error

    dry = li_pub.publish_to_linkedin(acc, "x", dry_run=True)
    assert dry.success and dry.dry_run


def test_linkedin_author_urn_resolution(linkedin, monkeypatch) -> None:
    fake, acc = linkedin
    monkeypatch.setenv("LINKEDIN_1_AUTHOR_URN", "abc123")
    li_pub.publish_to_linkedin(acc, "x")
    assert fake.body()["author"] == "urn:li:person:abc123"

    monkeypatch.setenv("LINKEDIN_1_AUTHOR_URN", "")
    monkeypatch.setattr(httpx, "get", lambda url, **kw: FakeResponse(200, {"sub": "sub9", "name": "Anton"}))
    fake.posts.clear()
    assert li_pub.publish_to_linkedin(acc, "x").success
    assert fake.body()["author"] == "urn:li:person:sub9"


def test_linkedin_token_expiry(monkeypatch, cfg) -> None:
    acc = cfg.accounts["linkedin_1"]
    assert li_pub.linkedin_token_expiry(acc) is None  # no credentials
    monkeypatch.setenv("LINKEDIN_1_ACCESS_TOKEN", "tok")
    assert li_pub.linkedin_token_expiry(acc) is None  # no client id/secret
    monkeypatch.setenv("LINKEDIN_CLIENT_ID", "cid")
    monkeypatch.setenv("LINKEDIN_CLIENT_SECRET", "csecret")
    seen = {}

    def fake_post(url, **kwargs):
        seen["url"], seen["data"] = url, kwargs["data"]
        return FakeResponse(200, {"active": True, "status": "active", "expires_at": 1900000000})

    monkeypatch.setattr(httpx, "post", fake_post)
    assert li_pub.linkedin_token_expiry(acc) == {"active": True, "expires_at": 1900000000, "status": "active"}
    assert seen["url"] == "https://www.linkedin.com/oauth/v2/introspectToken"
    assert seen["data"] == {"client_id": "cid", "client_secret": "csecret", "token": "tok"}

    monkeypatch.setattr(httpx, "post", lambda url, **kw: FakeResponse(200, {"active": False}))
    assert li_pub.linkedin_token_expiry(acc) == {"active": False, "expires_at": None, "status": "inactive"}
    monkeypatch.setattr(httpx, "post", lambda url, **kw: FakeResponse(500, text="down"))
    assert li_pub.linkedin_token_expiry(acc) is None
    with pytest.raises(httpx.HTTPStatusError):
        li_pub.introspect_linkedin_token("cid", "cs", "tok")
    assert li_pub.linkedin_token_expiry(cfg.accounts["twitter_2"]) is None


# ---------------------------------------------------------------------------
# GitHub-backed publishers (galaxy-social, Galaxy Hub)
# ---------------------------------------------------------------------------


class FakeRepo:
    instances: ClassVar[list[FakeRepo]] = []

    def __init__(self, repo: str, token: str) -> None:
        self.repo, self.token = repo, token
        self.branches: list[str] = []
        self.files: dict[str, bytes] = {}
        self.prs: list[dict] = []
        self.merged: list[int] = []
        FakeRepo.instances.append(self)

    def create_branch(self, branch: str) -> None:
        self.branches.append(branch)

    def put_file(self, path: str, data: bytes, message: str, branch: str) -> str:
        assert branch in self.branches
        self.files[path] = data
        return f"sha{len(self.files)}"

    def open_pr(self, title: str, head: str, body: str) -> tuple[int, str]:
        self.prs.append({"title": title, "head": head, "body": body})
        return 42, f"https://github.com/{self.repo}/pull/42"

    def merge_pr(self, number: int):
        self.merged.append(number)
        return FakeResponse(200)


@pytest.fixture()
def fake_repo(monkeypatch):
    FakeRepo.instances = []
    monkeypatch.setattr(social_pub, "GitHubRepo", FakeRepo)
    monkeypatch.setattr(hub_pub, "GitHubRepo", FakeRepo)
    monkeypatch.setattr(social_pub.time, "sleep", lambda s: None)
    monkeypatch.setenv("GH_TOKEN", "gh-token")
    return FakeRepo


def test_galaxy_social_markdown_with_images() -> None:
    md = social_pub.format_galaxy_social_markdown(
        "Hello Galaxy!\n",
        ["linkedin-galaxyproject"],
        images=[("https://raw.example/a.png", "A [bracketed]\nalt"), ("https://raw.example/b.png", "")],
    )
    assert md == (
        "---\nmedia:\n- linkedin-galaxyproject\n---\n\nHello Galaxy!\n\n"
        "![A (bracketed) alt](https://raw.example/a.png)\n![](https://raw.example/b.png)\n"
    )
    assert "![" not in social_pub.format_galaxy_social_markdown("x", ["m"])


def test_galaxy_social_opens_pr_without_merge(fake_repo, cfg, tmp_path) -> None:
    acc = cfg.accounts["linkedin_2"]
    res = social_pub.publish_to_galaxy_social(acc, "Galaxy post", media=_media(tmp_path, 2))
    assert res.success and res.url == "https://github.com/usegalaxy-eu/galaxy-social/pull/42"
    repo = fake_repo.instances[0]
    assert repo.merged == []  # accounts.yaml: auto_merge false
    post_path = next(p for p in repo.files if p.endswith(".md"))
    text = repo.files[post_path].decode()
    images = [p for p in repo.files if p.startswith("posts/images/")]
    assert len(images) == 2
    assert f"![alt 1](https://raw.githubusercontent.com/usegalaxy-eu/galaxy-social/sha1/{images[0]})" in text
    assert text.startswith("---\nmedia:\n- linkedin-galaxyproject\n---\n\nGalaxy post\n")

    merging = acc.model_copy(update={"auto_merge": True})
    assert social_pub.publish_to_galaxy_social(merging, "Another").success
    assert fake_repo.instances[-1].merged == [42]


def test_galaxy_social_merge_failure_after_pr_is_success(fake_repo, cfg, monkeypatch) -> None:
    merging = cfg.accounts["linkedin_2"].model_copy(update={"auto_merge": True})

    def timeout(self, number):
        raise httpx.ReadTimeout("timed out")

    monkeypatch.setattr(fake_repo, "merge_pr", timeout)
    res = social_pub.publish_to_galaxy_social(merging, "Post")
    # a retry would open a second PR: the channel is done, with a warning
    assert res.success and res.url.endswith("/pull/42") and "auto-merge failed" in res.error
    monkeypatch.setattr(fake_repo, "merge_pr", lambda self, number: FakeResponse(405, text="not mergeable"))
    res = social_pub.publish_to_galaxy_social(merging, "Post")
    assert res.success and "405" in res.error and "awaiting merge" in res.post_id


def _social(cfg, **changes):
    """A galaxy-social account built from the fixture's one, with the changes applied."""
    return cfg.accounts["linkedin_2"].model_copy(update=changes)


def test_galaxy_social_batch_shares_one_pr(fake_repo, cfg, tmp_path) -> None:
    linkedin = cfg.accounts["linkedin_2"]
    bluesky = _social(cfg, id="gs_bluesky", name="Bluesky", media=["bluesky-galaxyproject"])
    mastodon = _social(cfg, id="gs_mastodon", name="Mastodon", media=["mastodon-galaxyproject"])
    shared = _media(tmp_path, 1)  # the same picture on two channels
    results = social_pub.publish_galaxy_social_batch(
        [
            social_pub.SocialPost(account=linkedin, content="LinkedIn draft", media=shared),
            social_pub.SocialPost(account=bluesky, content="Bluesky draft", media=shared),
            social_pub.SocialPost(account=mastodon, content="Mastodon draft"),
        ],
        label="tabicl-release",
    )
    assert [r.account_id for r in results] == ["linkedin_2", "gs_bluesky", "gs_mastodon"]
    assert all(r.success for r in results)
    assert len({r.url for r in results}) == 1  # one PR, one link on every card

    assert len(fake_repo.instances) == 1
    repo = fake_repo.instances[0]
    assert len(repo.branches) == 1 and len(repo.prs) == 1 and repo.merged == []
    assert "tabicl-release" in repo.branches[0]

    md = {path: data.decode() for path, data in repo.files.items() if path.endswith(".md")}
    assert len(md) == 3
    by_account = {path.rsplit("-", 1)[1][:-3]: text for path, text in md.items()}
    assert set(by_account) == {"linkedin_2", "gs_bluesky", "gs_mastodon"}
    assert by_account["gs_bluesky"].startswith("---\nmedia:\n- bluesky-galaxyproject\n---\n\nBluesky draft\n")

    # one upload for the picture both channels attach, linked from both posts
    images = [path for path in repo.files if path.startswith("posts/images/")]
    assert len(images) == 1
    url = f"https://raw.githubusercontent.com/{linkedin.repo}/sha1/{images[0]}"
    assert f"![alt 1]({url})" in by_account["linkedin_2"]
    assert f"![alt 1]({url})" in by_account["gs_bluesky"]
    assert "![" not in by_account["gs_mastodon"]

    pr = repo.prs[0]
    assert "3 channels" in pr["title"]
    assert "`bluesky-galaxyproject`" in pr["body"] and "Mastodon" in pr["body"] and "1 image" in pr["body"]


def test_galaxy_social_branch_does_not_repeat_the_campaign_date(fake_repo, cfg) -> None:
    posts = [
        social_pub.SocialPost(account=cfg.accounts["linkedin_2"], content="A"),
        social_pub.SocialPost(account=_social(cfg, id="gs_bluesky", name="Bluesky"), content="B"),
    ]
    social_pub.publish_galaxy_social_batch(posts, label="2026-12-10-tabicl-on-galaxy-europe-193445")
    repo = fake_repo.instances[0]
    branch = repo.branches[0]
    # the stem already opens with the publish date: the campaign slug must not bring a second one
    assert branch.startswith("outreach/") and "2026-12-10" not in branch
    assert "tabicl" in branch
    for path in repo.files:
        assert "2026-12-10" not in path
    assert all("tabicl" in path for path in repo.files if path.endswith(".md"))


def test_galaxy_social_batch_dry_run_touches_nothing(fake_repo, cfg) -> None:
    posts = [
        social_pub.SocialPost(account=cfg.accounts["linkedin_2"], content="A"),
        social_pub.SocialPost(account=_social(cfg, id="gs_bluesky", name="Bluesky"), content="B"),
    ]
    results = social_pub.publish_galaxy_social_batch(posts, label="x", dry_run=True)
    assert [r.success and r.dry_run for r in results] == [True, True]
    assert all(r.url.endswith("/usegalaxy-eu/galaxy-social/pulls") for r in results)
    assert fake_repo.instances == []
    assert social_pub.publish_galaxy_social_batch([], label="x") == []


def test_galaxy_social_batch_failure_is_all_or_nothing(fake_repo, cfg, monkeypatch) -> None:
    def refuse(self, title, head, body):
        raise httpx.ReadTimeout("timed out")

    monkeypatch.setattr(fake_repo, "open_pr", refuse)
    posts = [
        social_pub.SocialPost(account=cfg.accounts["linkedin_2"], content="A"),
        social_pub.SocialPost(account=_social(cfg, id="gs_bluesky", name="Bluesky"), content="B"),
    ]
    results = social_pub.publish_galaxy_social_batch(posts, label="x")
    # no PR means no channel went out: a retry is clean
    assert [r.success for r in results] == [False, False]
    assert all("timed out" in (r.error or "") for r in results)


def test_galaxy_social_batch_merges_when_every_account_agrees(fake_repo, cfg) -> None:
    merging = _social(cfg, auto_merge=True)
    posts = [
        social_pub.SocialPost(account=merging, content="A"),
        social_pub.SocialPost(account=merging.model_copy(update={"id": "gs_bluesky"}), content="B"),
    ]
    assert all(r.success for r in social_pub.publish_galaxy_social_batch(posts, label="x"))
    assert fake_repo.instances[-1].merged == [42]


def _social_cfg(cfg) -> StudioConfig:
    """The fixture's channels plus three more galaxy-social ones, one of them opted out of sharing."""
    extra = [
        _social(cfg, id="gs_bluesky", name="Bluesky", media=["bluesky-galaxyproject"], max_length=300),
        _social(cfg, id="gs_mastodon", name="Mastodon", media=["mastodon-galaxyproject"], max_length=500),
        _social(cfg, id="gs_alone", name="Own PR please", media=["matrix-eu-announce"], combine_prs=False),
    ]
    return StudioConfig(accounts={**cfg.accounts, **{a.id: a for a in extra}})


def test_publish_campaign_shares_one_galaxy_social_pr(fake_repo, cfg, cdir, monkeypatch) -> None:
    full = _social_cfg(cfg)
    ids = ["linkedin_1", "linkedin_2", "gs_bluesky", "gs_mastodon", "gs_alone"]
    c = create_campaign_draft(
        "Release", [full.accounts[i] for i in ids], mock_llm=True, campaigns_dir=cdir
    )
    monkeypatch.setattr(
        campaign_mod,
        "publish_to_linkedin",
        lambda acc, content, dry_run=False, media=None: PublishResult(
            account_id=acc.id, account_name=acc.name, platform=acc.platform, success=True,
            url="https://linkedin.example/1", content=content,
        ),
    )
    results = publish_campaign(c, full, approved_by="nekrut", campaigns_dir=cdir)

    # results stay in the campaign's own channel order, one line per channel
    assert [r.account_id for r in results] == ids
    assert all(r.success for r in results)

    # the three sharing channels opened one PR; the opted-out one opened its own
    assert len(fake_repo.instances) == 2
    batched, alone = fake_repo.instances
    assert len([p for p in batched.files if p.endswith(".md")]) == 3
    # the campaign names the branch, without repeating the date its slug opens with
    assert len(batched.prs) == 1
    assert c.slug.split("-", 3)[3][:20] in batched.branches[0] and batched.branches[0].count(c.slug[:10]) == 1
    assert len([p for p in alone.files if p.endswith(".md")]) == 1
    assert len(alone.prs) == 1

    saved = Campaign.load_slug(c.slug, cdir)
    assert all(saved.items[i].published for i in ids)
    assert saved.status == "published"


def test_publish_campaign_batch_failure_leaves_nothing_published(fake_repo, cfg, cdir, monkeypatch) -> None:
    full = _social_cfg(cfg)
    ids = ["linkedin_2", "gs_bluesky", "gs_mastodon"]
    c = create_campaign_draft("Release", [full.accounts[i] for i in ids], mock_llm=True, campaigns_dir=cdir)

    def refuse(self, title, head, body):
        raise httpx.ReadTimeout("timed out")

    monkeypatch.setattr(fake_repo, "open_pr", refuse)
    results = publish_campaign(c, full, approved_by="nekrut", campaigns_dir=cdir)
    assert [r.success for r in results] == [False, False, False]
    saved = Campaign.load_slug(c.slug, cdir)
    assert not any(saved.items[i].published for i in ids)
    assert all("timed out" in (saved.items[i].publish_error or "") for i in ids)


def test_publish_campaign_retry_of_one_channel_opens_its_own_pr(fake_repo, cfg, cdir) -> None:
    full = _social_cfg(cfg)
    ids = ["linkedin_2", "gs_bluesky"]
    c = create_campaign_draft("Release", [full.accounts[i] for i in ids], mock_llm=True, campaigns_dir=cdir)
    results = publish_campaign(c, full, approved_by="nekrut", campaigns_dir=cdir, only=["gs_bluesky"])
    assert [r.account_id for r in results] == ["gs_bluesky"]
    repo = fake_repo.instances[0]
    assert len([p for p in repo.files if p.endswith(".md")]) == 1
    assert len(repo.prs) == 1


def test_hub_authors_enforced() -> None:
    md = "---\ntitle: T\ncontributions:\n  authorship: [someone]\n  funding: [nsf]\n---\n\nBody text."
    out, meta = hub_pub.parse_or_format_hub_markdown(md, authors=["alice", "bob"])
    assert meta["contributions"] == {"authorship": ["alice", "bob"], "funding": ["nsf"]}
    assert _frontmatter(out)["contributions"]["authorship"] == ["alice", "bob"]
    _, meta = hub_pub.parse_or_format_hub_markdown(md)
    assert meta["contributions"]["authorship"] == ["someone"]
    _, meta = hub_pub.parse_or_format_hub_markdown("# Title\n\nBody")
    assert meta["title"] == "Title" and meta["contributions"] == {"authorship": ["nekrut"]}


def test_broken_hub_frontmatter_is_an_error() -> None:
    bad_yaml = "---\ntitle: Galaxy 26.0: faster and friendlier\n---\n\nBody."
    with pytest.raises(ValueError, match=r"not valid YAML.*line 2"):
        hub_pub.parse_or_format_hub_markdown(bad_yaml)
    with pytest.raises(ValueError, match="not closed"):
        hub_pub.parse_or_format_hub_markdown("---\ntitle: T\n\nBody")
    with pytest.raises(ValueError, match="key: value"):
        hub_pub.parse_or_format_hub_markdown("---\n- a\n- b\n---\n\nBody")
    with pytest.raises(ValueError, match="tags must be a list"):
        hub_pub.parse_or_format_hub_markdown("---\ntitle: T\ntags: 5\n---\n\nBody")
    with pytest.raises(ValueError, match="title must be plain text"):
        hub_pub.parse_or_format_hub_markdown("---\ntitle: [a, b]\n---\n\nBody")
    # nested aliases: tiny on disk, gigabytes once printed
    bomb = "---\na: &a [x, x, x, x, x, x, x, x, x]\nb: &b [*a, *a, *a, *a, *a, *a, *a, *a, *a]\ntitle: *b\n---\n\nBody"
    with pytest.raises(ValueError, match="aliases"):
        hub_pub.parse_or_format_hub_markdown(bomb)
    # still fine: quoted colon, scalar title, empty frontmatter, comma-separated tags
    _, meta = hub_pub.parse_or_format_hub_markdown("---\ntitle: 'Galaxy 26.0: faster'\ntags: tools, ai\n---\n\nBody")
    assert meta["title"] == "Galaxy 26.0: faster"
    _, meta = hub_pub.parse_or_format_hub_markdown("---\ntitle: 2026\n---\n\nBody")
    assert meta["title"] == 2026
    _, meta = hub_pub.parse_or_format_hub_markdown("---\n---\n\n# Heading\n\nBody")
    assert meta["title"] == "Heading"


def test_broken_hub_frontmatter_blocks_approval_and_ai_text_is_kept(cfg, monkeypatch) -> None:
    bad = "---\ntitle: Galaxy 26.0: faster\n---\n\nBody."
    monkeypatch.setattr(generator, "_complete", lambda *a, **k: json.dumps({"galaxy_hub": bad}))
    (post,) = generator.generate_posts("x", [cfg.accounts["galaxy_hub"]])
    assert post.content == bad  # not "repaired" into title '---'


def test_unplaced_hub_images() -> None:
    content = "Text ![a](a.png) and ![b](./b.jpg)\n\n[link](c.gif.html) ![x](other/d.png)"
    assert hub_pub.unplaced_hub_images(content, ["a.png", "b.jpg", "c.gif", "d.png"]) == ["c.gif", "d.png"]
    assert hub_pub.unplaced_hub_images("![x](a-png)", ["a.png"]) == ["a.png"]  # dot is literal


def test_publish_to_galaxy_hub(fake_repo, cfg, tmp_path) -> None:
    acc = cfg.accounts["galaxy_hub"]
    media = _media(tmp_path, 1)
    content = "---\ntitle: Hub News\n---\n\nIntro\n\n![alt 1](img1.png)"
    dry = hub_pub.publish_to_galaxy_hub(acc, content, dry_run=True, authors=["carol"])
    assert dry.success and dry.dry_run and dry.url.endswith("-hub-news/")
    assert _frontmatter(dry.content)["contributions"]["authorship"] == ["carol"]

    res = hub_pub.publish_to_galaxy_hub(acc, content, media=media, authors=["carol"])
    assert res.success and res.url.endswith("/pull/42")
    # drafted days ago: the listing date is the publish date, like the folder
    old = hub_pub.publish_to_galaxy_hub(acc, "---\ntitle: Hub News\ndate: '2020-01-02'\n---\n\nIntro", dry_run=True)
    assert _frontmatter(old.content)["date"] == old.post_id.split("/")[3][:10] != "2020-01-02"
    repo = fake_repo.instances[0]
    assert repo.repo == "galaxyproject/galaxy-hub" and repo.merged == []
    index = next(p for p in repo.files if p.endswith("/index.md"))
    folder = index.rsplit("/", 1)[0]
    assert folder.startswith("content/news/") and folder.endswith("-hub-news")
    assert repo.files[f"{folder}/img1.png"] == media[0].path.read_bytes()
    assert _frontmatter(repo.files[index].decode())["contributions"]["authorship"] == ["carol"]


# ---------------------------------------------------------------------------
# Campaigns
# ---------------------------------------------------------------------------


@pytest.fixture()
def cdir(tmp_path):
    return tmp_path / "campaigns"


def _draft(cfg, cdir, accounts=None, **kw) -> Campaign:
    accounts = accounts or cfg.select_accounts("all")
    return create_campaign_draft("Galaxy release 25.0 is out", accounts, mock_llm=True, campaigns_dir=cdir, **kw)


def test_new_campaign_and_unique_slugs(cfg, cdir) -> None:
    accounts = cfg.select_accounts("all")
    c1 = new_campaign(
        "Hello World!",
        accounts,
        url="https://e.org",
        created_by="alice",
        authors=[" @alice ", "bob", "alice", ""],
        campaigns_dir=cdir,
    )
    assert c1.slug.endswith("-hello-world") and c1.busy == "Generating drafts…"
    assert c1.authors == ["alice", "bob"] and c1.created_by == "alice"
    assert all(i.content == "" for i in c1.items.values())
    assert [e.action for e in c1.history] == ["created"]
    assert (cdir / f"{c1.slug}.json").exists()
    assert not (cdir / "current.json").exists()  # only `outreach draft` (create_campaign_draft) sets it
    assert (cdir / "dashboard.md").exists() and not (cdir / "dashboard.html").exists()
    c2 = new_campaign("Hello World!", accounts, campaigns_dir=cdir)
    c3 = new_campaign("Hello World!", accounts, campaigns_dir=cdir)
    assert len({c1.slug, c2.slug, c3.slug}) == 3
    assert c2.slug.startswith(c1.slug + "-")
    assert c3.created_by is None and c3.history[0].user == "cli"


def test_create_campaign_draft(cfg, cdir) -> None:
    c = _draft(cfg, cdir, authors=["alice"], created_by="alice")
    assert c.busy is None
    saved = Campaign.load_slug(c.slug, cdir)
    assert saved.busy is None and all(i.content for i in saved.items.values())
    assert _frontmatter(saved.items["galaxy_hub"].content)["contributions"]["authorship"] == ["alice"]
    custom = create_campaign_draft(
        "Custom", cfg.select_accounts("twitter_2"), custom_items={"twitter_2": "hand written"}, campaigns_dir=cdir
    )
    assert custom.items["twitter_2"].content == "hand written"


def test_create_campaign_draft_failure_clears_busy(cfg, cdir, monkeypatch) -> None:
    def boom(*a, **k):
        raise LLMError("quota exceeded")

    monkeypatch.setattr(campaign_mod, "generate_posts", boom)
    with pytest.raises(LLMError):
        _draft(cfg, cdir)
    (saved,) = list_campaigns(cdir)
    assert saved.busy is None
    assert saved.chat[-1].role == "system" and "quota exceeded" in saved.chat[-1].text


def test_create_campaign_draft_interrupt_clears_busy(cfg, cdir, monkeypatch) -> None:
    def ctrl_c(*a, **k):
        raise KeyboardInterrupt

    monkeypatch.setattr(campaign_mod, "generate_posts", ctrl_c)
    with pytest.raises(KeyboardInterrupt):
        _draft(cfg, cdir)
    (saved,) = list_campaigns(cdir)
    assert saved.busy is None and saved.chat[-1].text == "Error: KeyboardInterrupt"


def test_only_cli_drafts_become_current(cfg, cdir) -> None:
    a = _draft(cfg, cdir, accounts=cfg.select_accounts("twitter_2"))
    assert Campaign.load(cdir / "current.json").slug == a.slug
    b = new_campaign("Dashboard one", cfg.select_accounts("twitter_2"), campaigns_dir=cdir)
    b.items["twitter_2"].content = "edited in the dashboard"
    b.save(cdir)
    assert Campaign.load(cdir / "current.json").slug == a.slug


def test_fill_campaign_keeps_published(cfg, cdir) -> None:
    accounts = cfg.select_accounts("all")
    c = new_campaign("Fill me", accounts, campaigns_dir=cdir)
    c.items["twitter_2"].published = True
    c.items["twitter_2"].content = "already out"
    campaign_mod.fill_campaign(c, accounts, mock_llm=True)
    assert c.items["twitter_2"].content == "already out"
    assert c.items["linkedin_1"].content


def test_old_campaign_json_loads(tmp_path) -> None:
    old = {
        "slug": "2026-01-01-old",
        "prompt": "Old campaign",
        "url": None,
        "created_at": "2026-01-01T00:00:00+00:00",
        "status": "draft",
        "items": {
            "twitter_2": {
                "account_id": "twitter_2",
                "account_name": "X",
                "platform": "twitter",
                "max_length": 280,
                "enabled": True,
                "content": "old tweet",
                "published": False,
                "publish_url": None,
                "publish_error": None,
            }
        },
    }
    path = tmp_path / "2026-01-01-old.json"
    path.write_text(json.dumps(old))
    c = Campaign.load(path)
    assert c.authors == [] and c.chat == [] and c.busy is None and not c.archived
    assert c.items["twitter_2"].images == [] and c.images == [] and c.history == []
    assert approval_problems(c) == []
    # every campaign in the repo still loads (read-only)
    for real in (REPO / "campaigns").glob("*.json"):
        Campaign.load(real)


def test_list_campaigns_archived_and_order(cfg, cdir) -> None:
    a = _draft(cfg, cdir, accounts=cfg.select_accounts("twitter_2"))
    time.sleep(0.01)
    b = create_campaign_draft("Second one", cfg.select_accounts("twitter_2"), mock_llm=True, campaigns_dir=cdir)
    assert [c.slug for c in list_campaigns(cdir)] == [b.slug, a.slug]
    b.archived = True
    b.save(cdir)
    assert [c.slug for c in list_campaigns(cdir)] == [a.slug]
    assert {c.slug for c in list_campaigns(cdir, include_archived=True)} == {a.slug, b.slug}
    with pytest.raises(FileNotFoundError):
        Campaign.load_slug("../etc/passwd", cdir)


def test_sniff_image_type() -> None:
    assert sniff_image_type(png_bytes()) == "image/png"
    assert sniff_image_type(JPEG) == "image/jpeg"
    assert sniff_image_type(GIF) == "image/gif"
    assert sniff_image_type(b"GIF87a....") == "image/gif"
    assert sniff_image_type(b"<svg xmlns=...>") is None
    assert sniff_image_type(b"") is None


def test_add_image_naming_and_dedupe(cfg, cdir) -> None:
    c = _draft(cfg, cdir)
    m1 = add_image(c, "C:\\fakepath\\My Photo!!.JPG", png_bytes(), "alice", cdir)
    assert (m1.name, m1.content_type, m1.uploaded_by) == ("my-photo.png", "image/png", "alice")
    assert m1.size == len(png_bytes()) and m1.alt_text == "" and not m1.alt_confirmed
    assert all(not i.images for i in c.items.values())  # on no channel until someone puts it there
    assert add_image(c, "my photo.png", png_bytes(3, 3), "alice", cdir).name == "my-photo-2.png"
    with pytest.raises(ValueError, match="already in Files as my-photo.png"):
        add_image(c, "again.png", png_bytes(), "alice", cdir)
    assert add_image(c, "../../etc/passwd", JPEG, None, cdir).name == "passwd.jpg"
    assert add_image(c, "", GIF, None, cdir).name == "image.gif"
    folder = images_dir(c.slug, cdir)
    assert folder == cdir / c.slug / "images"
    assert sorted(p.name for p in folder.iterdir()) == sorted(m.name for m in c.images)
    assert all(campaign_mod.MEDIA_NAME_RE.match(m.name) for m in c.images)
    assert (folder / "my-photo.png").read_bytes() == png_bytes()
    assert m1.sha256 == hashlib.sha256(png_bytes()).hexdigest()


def test_add_image_rejections(cfg, cdir, monkeypatch) -> None:
    c = _draft(cfg, cdir)
    with pytest.raises(ValueError, match="not a JPEG, PNG or GIF"):
        add_image(c, "evil.png", b"<svg onload=alert(1)>", "alice", cdir)
    with pytest.raises(ValueError, match="larger than 5 MB"):
        add_image(c, "big.png", png_bytes() + b"\0" * MAX_IMAGE_BYTES, "alice", cdir)
    monkeypatch.setattr(campaign_mod, "MAX_CAMPAIGN_IMAGES", 2)
    add_image(c, "a.png", png_bytes(1, 1), "alice", cdir)
    add_image(c, "b.png", png_bytes(1, 2), "alice", cdir)
    with pytest.raises(ValueError, match="at most 2 images"):
        add_image(c, "c.png", png_bytes(1, 3), "alice", cdir)
    assert campaign_mod.image_upload_problems([("x.png", png_bytes()), ("y.png", png_bytes()), ("z.txt", b"hi")]) == [
        "y.png: already in Files as 0",
        "z.txt: not a JPEG, PNG or GIF image",
    ]
    with pytest.raises(ValueError):
        images_dir("../x", cdir)


def test_channel_images_limits_and_gif_rule(cfg, cdir) -> None:
    c = _draft(cfg, cdir)
    names = [add_image(c, f"x{i}.png", png_bytes(i + 1, 1), "alice", cdir).name for i in range(5)]
    for name in names[:4]:
        assert set_channel_image(c, "twitter_2", name, True) is None
    assert set_channel_image(c, "twitter_2", names[0], True) is None  # already on: nothing to do
    assert "at most 4 images" in set_channel_image(c, "twitter_2", names[4], True)
    assert c.items["twitter_2"].images == names[:4]
    assert set_channel_image(c, "twitter_2", names[1], False) is None
    assert c.items["twitter_2"].images == [names[0], names[2], names[3]]
    assert "reload" in set_channel_image(c, "nope", names[0], True)
    assert "reload" in set_channel_image(c, "twitter_2", "nope.png", True)
    c.items["linkedin_1"].published = True
    assert "already published" in set_channel_image(c, "linkedin_1", names[0], True)
    # X: one GIF on its own, never mixed with photos (other channels don't care)
    gif = add_image(c, "anim.gif", GIF, "alice", cdir).name
    assert "one GIF on its own" in set_channel_image(c, "twitter_2", gif, True)
    assert set_channel_image(c, "linkedin_2", gif, True) is None
    assert set_channel_image(c, "linkedin_2", names[0], True) is None
    c.items["twitter_2"].images = [gif, names[0]]  # saved before the rule: approval catches the mix
    assert any("one GIF on its own" in p for p in approval_problems(c))


def test_hub_images_follow_the_article(cfg, cdir) -> None:
    c = _draft(cfg, cdir)
    hub = c.items["galaxy_hub"]
    m = add_image(c, "team.png", png_bytes(), "alice", cdir)
    m.alt_text = "The team [2026]"
    assert set_channel_image(c, "galaxy_hub", "team.png", True) is None
    assert hub.images == ["team.png"] and hub.content.endswith("\n\n![The team 2026](team.png)")
    assert hub.content.count("](team.png)") == 1
    assert set_channel_image(c, "galaxy_hub", "team.png", False) is None
    assert hub.images == [] and "team.png" not in hub.content and not hub.content.endswith("\n")
    # an image line typed into the article puts the image there
    hub.content += "\n\nText ![x](./team.png) more"
    campaign_mod.sync_hub_images(c, hub, place=False)
    assert hub.images == ["team.png"]


def test_remove_image_and_media_files(cfg, cdir) -> None:
    c = _draft(cfg, cdir)
    a = put_image(c, "twitter_2", "a.png", png_bytes(), "alice", cdir)
    a.alt_text = "A red square"
    set_channel_image(c, "galaxy_hub", "a.png", True)
    files = media_files(c, "twitter_2", cdir)
    assert files == [
        MediaFile(path=images_dir(c.slug, cdir) / "a.png", name="a.png", content_type="image/png", alt_text="A red square")
    ]
    assert media_files(c, "linkedin_1", cdir) == []
    assert "gone" in remove_image(c, "../a.png", cdir)
    assert remove_image(c, "a.png", cdir) is None
    assert c.images == [] and not files[0].path.exists()
    assert c.items["twitter_2"].images == [] and c.items["galaxy_hub"].images == []
    assert "](a.png)" not in c.items["galaxy_hub"].content
    # an image in a published post stays (the record of what went out)
    put_image(c, "linkedin_1", "b.png", png_bytes(3, 1), "alice", cdir)
    set_channel_image(c, "twitter_2", "b.png", True)
    c.items["linkedin_1"].published = True
    assert "published post" in remove_image(c, "b.png", cdir)
    assert c.image("b.png") and c.items["twitter_2"].images == ["b.png"]


def test_image_listing(cfg, cdir) -> None:
    c = _draft(cfg, cdir)
    put_image(c, "galaxy_hub", "a.png", png_bytes(), "alice", cdir).alt_text = "Alt A"
    set_channel_image(c, "linkedin_1", "a.png", True)
    add_image(c, "b.png", png_bytes(2, 1), "alice", cdir)
    c.items["linkedin_1"].published = True
    assert image_listing(c) == [ImageInfo("a.png", "Alt A", ("galaxy_hub",)), ImageInfo("b.png", "", ())]


def test_old_channel_images_move_into_files(cfg, cdir) -> None:
    c = _draft(cfg, cdir, accounts=cfg.select_accounts("galaxy_hub,twitter_2,linkedin_1"))
    same, other = png_bytes(), png_bytes(4, 4)
    for acc_id, name, data in (("galaxy_hub", "a.png", same), ("twitter_2", "a.png", same), ("linkedin_1", "a.png", other)):
        folder = cdir / c.slug / "media" / acc_id
        folder.mkdir(parents=True, exist_ok=True)
        (folder / name).write_bytes(data)
        sha256 = hashlib.sha256(data).hexdigest()
        old = MediaItem(name=name, content_type="image/png", size=len(data), sha256=sha256, alt_text=f"alt {acc_id}")
        c.items[acc_id].media.append(old)
    c.items["galaxy_hub"].content += "\n\n![alt](a.png)"
    c.items["linkedin_1"].published = True
    c.save(cdir)
    for _ in range(2):  # not saved yet: the next load moves them again, to the same files
        loaded = Campaign.load_slug(c.slug, cdir)
        assert [(m.name, m.alt_text) for m in loaded.images] == [("a.png", "alt galaxy_hub"), ("a-2.png", "alt linkedin_1")]
        assert {k: (i.images, i.media) for k, i in loaded.items.items()} == {
            "galaxy_hub": (["a.png"], []), "twitter_2": (["a.png"], []), "linkedin_1": (["a-2.png"], [])
        }
        assert sorted(p.name for p in images_dir(c.slug, cdir).iterdir()) == ["a-2.png", "a.png"]
    assert (images_dir(c.slug, cdir) / "a-2.png").read_bytes() == other
    loaded.save(cdir)
    assert Campaign.load_slug(c.slug, cdir).images == loaded.images


def test_draft_alt_texts(cfg, cdir, monkeypatch) -> None:
    c = _draft(cfg, cdir)
    m = add_image(c, "a.png", png_bytes(), "alice", cdir)
    m.alt_text, m.alt_confirmed = "old", True
    assert draft_alt_texts(c, ["a.png", "nope.png"], cdir, mock_llm=True) == ["nope.png: image not found"]
    assert (m.alt_text, m.alt_confirmed) == ("Mock alt text", False)

    seen = {}

    def flaky(data, media_type, context, mock_llm=False):
        seen.update(data=data, media_type=media_type, context=context)
        raise LLMError("rate limited")

    monkeypatch.setattr(campaign_mod, "draft_alt_text", flaky)
    errors = draft_alt_texts(c, ["a.png"], cdir)
    assert len(errors) == 1 and "rate limited" in errors[0]
    assert seen == {"data": png_bytes(), "media_type": "image/png", "context": c.prompt}
    assert m.alt_text == "Mock alt text"


def test_run_chat_builds_transcript(cfg, cdir, monkeypatch) -> None:
    c = _draft(cfg, cdir, authors=["alice"])
    put_image(c, "galaxy_hub", "a.png", png_bytes(), "alice", cdir).alt_text = "Alt"
    c.items["linkedin_1"].published = True
    c.chat = [
        ChatMessage(user="alice", role="user", text="make it fun"),
        ChatMessage(user="AI", role="assistant", text="Made it fun.", changed=["twitter_2"]),
        ChatMessage(user="system", role="system", text="Error: boom"),
        ChatMessage(user="bob", role="user", text="now shorter"),
    ]
    seen = {}

    def fake_chat_turn(
        prompt, url, accounts, current, transcript, message, user, authors=None, images=None, mock_llm=False, sources=None
    ):
        seen.update(
            accounts=[a.id for a in accounts],
            current=current,
            transcript=transcript,
            message=message,
            user=user,
            authors=authors,
            images=images,
        )
        return ChatReply(reply="ok", drafts={})

    monkeypatch.setattr(campaign_mod, "chat_turn", fake_chat_turn)
    before = c.model_dump()
    run_chat(c, cfg, "bob", "now shorter")
    assert c.model_dump() == before  # no mutation
    assert seen["accounts"] == ["galaxy_hub", "twitter_2", "linkedin_2"]
    assert set(seen["current"]) == {"galaxy_hub", "twitter_2", "linkedin_2"}
    assert seen["transcript"] == [("alice", "make it fun"), ("assistant", "Made it fun.")]
    assert (seen["message"], seen["user"], seen["authors"]) == ("now shorter", "bob", ["alice"])
    assert seen["images"] == [ImageInfo("a.png", "Alt", ("galaxy_hub",))]

    # a system note after the user's message (e.g. alt-text errors) doesn't defeat the de-duplication
    c.chat.append(ChatMessage(user="system", role="system", text="Could not draft alt text: x"))
    run_chat(c, cfg, "bob", "now shorter")
    assert seen["transcript"] == [("alice", "make it fun"), ("assistant", "Made it fun.")]
    # an identical earlier request the AI already answered stays in the transcript
    c.chat.append(ChatMessage(user="AI", role="assistant", text="Shorter now."))
    run_chat(c, cfg, "bob", "now shorter")
    assert seen["transcript"][-2:] == [("bob", "now shorter"), ("assistant", "Shorter now.")]


def test_apply_chat_reply(cfg, cdir) -> None:
    c = _draft(cfg, cdir)
    c.items["linkedin_1"].published = True
    old_li = c.items["linkedin_1"].content
    changed = apply_chat_reply(
        c, ChatReply(reply="Updated.", drafts={"twitter_2": "new tweet", "linkedin_1": "nope", "ghost": "x"}), "bob"
    )
    assert changed == ["twitter_2"]
    assert c.items["twitter_2"].content == "new tweet" and c.items["linkedin_1"].content == old_li
    assert c.chat[-1].role == "assistant" and c.chat[-1].changed == ["twitter_2"] and c.chat[-1].text == "Updated."
    assert (c.history[-1].user, c.history[-1].action) == ("bob", "revised")


def test_item_length(cfg, cdir) -> None:
    c = _draft(cfg, cdir)
    c.items["twitter_2"].content = "see https://example.org/" + "x" * 100
    assert item_length(c.items["twitter_2"]) == 4 + 23
    c.items["linkedin_1"].content = "日本"
    assert item_length(c.items["linkedin_1"]) == 2


def test_hub_authors_lists_people_then_organisations_by_name(tmp_path, monkeypatch) -> None:
    hub = tmp_path / "galaxy-hub"
    (hub / "content").mkdir(parents=True)
    (hub / "content/CONTRIBUTORS.yaml").write_text(
        "contributor1: {name: Contributor A (template)}\nnekrut: {name: Anton  Nekrutenko}\n"
        "Oliver_Rupp: {name: Oliver Rupp}\nbebatut: {name: Bérénice Batut}\nnoname: {github: false}\n"
    )
    (hub / "content/ORGANISATIONS.yaml").write_text(
        "an-example: {name: Example organisation}\ngalaxy: {name: Galaxy}\nepfl: {name: École Polytechnique}\n"
    )
    monkeypatch.setattr(hub_pub, "DEFAULT_HUB_LOCAL_PATH", hub)
    assert hub_pub.hub_authors() == (
        ("nekrut", "Anton Nekrutenko", False),
        ("bebatut", "Bérénice Batut", False),
        ("noname", "noname", False),
        ("Oliver_Rupp", "Oliver Rupp", False),
        ("epfl", "École Polytechnique", True),
        ("galaxy", "Galaxy", True),
    )
    assert hub_pub.hub_author_ids() == {"nekrut", "bebatut", "noname", "Oliver_Rupp", "epfl", "galaxy"}


def test_approval_blocks_hub_authors_the_hub_ci_would_reject(cfg, cdir, tmp_path, monkeypatch) -> None:
    hub = tmp_path / "galaxy-hub"
    (hub / "content").mkdir(parents=True)
    (hub / "content/CONTRIBUTORS.yaml").write_text("nekrut: {name: Anton}\nsergeikosakovskypond: {github: false}\n")
    (hub / "content/ORGANISATIONS.yaml").write_text("galaxy: {name: Galaxy}\n")
    monkeypatch.setattr(hub_pub, "DEFAULT_HUB_LOCAL_PATH", hub)
    c = _draft(cfg, cdir, authors=["nekrut", "galaxy"])  # organisations may author too
    assert approval_problems(c) == []
    label = c.items["galaxy_hub"].account_name
    c.authors = ["spond", "Nekrut", "nekrutt"]
    problems = approval_problems(c)
    assert any(p.startswith(f"{label}: spond is not in Galaxy Hub CONTRIBUTORS.yaml: use their ID") for p in problems)
    assert f"{label}: Nekrut: the Hub lists this contributor as nekrut (case matters)" in problems
    assert f"{label}: nekrutt is not in Galaxy Hub CONTRIBUTORS.yaml: did you mean nekrut?" in problems
    # without chosen authors, the article's own contributions.authorship is checked
    c.authors = []
    c.items["galaxy_hub"].content = c.items["galaxy_hub"].content.replace("- nekrut", "- spond", 1)
    assert any("spond is not in" in p for p in approval_problems(c))
    # no local Hub checkout: nothing to check against
    monkeypatch.setattr(hub_pub, "DEFAULT_HUB_LOCAL_PATH", tmp_path / "missing")
    assert approval_problems(c) == []


def test_approval_problems(cfg, cdir) -> None:
    c = _draft(cfg, cdir)
    assert approval_problems(c) == []

    c.busy = "AI is working…"
    assert any("AI is working" in p for p in approval_problems(c))
    c.busy = None

    hub = c.items["galaxy_hub"]
    tw = c.items["twitter_2"]
    li = c.items["linkedin_1"]
    tw.content = "x" * 281
    li.content = "   "
    hub.content += "\n\n" + "y" * 20000  # Hub articles have no length limit
    placed = put_image(c, "galaxy_hub", "placed.png", png_bytes(1, 1), "alice", cdir)
    loose = put_image(c, "galaxy_hub", "loose.png", png_bytes(1, 2), "alice", cdir)
    hub.content = hub.content.replace("](loose.png)", "](moved-away.png)")
    placed.alt_text, placed.alt_confirmed = "Placed", True
    loose.alt_text = "Loose"
    put_image(c, "twitter_2", "t.png", png_bytes(1, 3), "alice", cdir)
    add_image(c, "unused.png", png_bytes(1, 4), "alice", cdir)  # on no channel: not checked
    tw.images += [f"extra{i}.png" for i in range(4)]
    problems = approval_problems(c)
    joined = "\n".join(problems)
    assert f"{tw.account_name}: 281 characters, over the 280 limit" in problems
    assert f"{li.account_name}: draft is empty" in problems
    assert f"{tw.account_name}: 5 images, at most 4 allowed" in problems
    assert f"{tw.account_name}: image extra0.png is no longer in Files" in problems
    assert "Image t.png has no alt text" in problems
    assert "Alt text of loose.png not checked yet" in problems
    assert f"{hub.account_name}: image loose.png is not placed in the article" in problems
    assert "placed.png" not in joined and "unused.png" not in joined and hub.account_name + ": 2" not in joined

    # disabled and published channels are not checked
    tw.enabled = False
    li.published = True
    hub.published = True
    assert approval_problems(c) == []
    c.items["linkedin_2"].published = True
    assert approval_problems(c) == ["Nothing left to publish"]


@pytest.fixture()
def publishers(monkeypatch):
    calls: list[dict] = []
    failing: set[str] = set()
    raising: set[str] = set()

    def fake(acc, content, dry_run=False, media=None, authors=None):
        calls.append({"id": acc.id, "content": content, "dry_run": dry_run, "media": media, "authors": authors})
        if acc.id in raising:
            raise RuntimeError("publisher crashed")
        ok = acc.id not in failing
        return PublishResult(
            account_id=acc.id,
            account_name=acc.name,
            platform=acc.platform,
            success=ok,
            dry_run=dry_run,
            url=f"https://example.org/{acc.id}" if ok else None,
            error=None if ok else "HTTP 500: boom",
            content=content,
        )

    for name in ("publish_to_twitter", "publish_to_linkedin", "publish_to_galaxy_social"):
        monkeypatch.setattr(
            campaign_mod, name, lambda acc, content, dry_run=False, media=None: fake(acc, content, dry_run, media)
        )
    monkeypatch.setattr(campaign_mod, "publish_to_galaxy_hub", fake)
    return calls, failing, raising


def test_hub_frontmatter_problem_blocks_approval(cfg, cdir) -> None:
    c = _draft(cfg, cdir, accounts=cfg.select_accounts("galaxy_hub"))
    assert approval_problems(c) == []
    c.items["galaxy_hub"].content = "---\ntitle: Galaxy 26.0: faster\n---\n\nBody."
    (problem,) = approval_problems(c)
    assert problem.startswith("Galaxy Hub") and "not valid YAML" in problem


def test_publish_warning_is_kept(cfg, cdir, monkeypatch) -> None:
    c = _draft(cfg, cdir, accounts=cfg.select_accounts("linkedin_2"))

    def opened_unmerged(acc, content, dry_run=False, media=None):
        return PublishResult(
            account_id=acc.id, account_name=acc.name, platform=acc.platform, success=True,
            url="https://github.com/x/y/pull/42", error="PR opened (auto-merge failed: timed out)", content=content,
        )

    monkeypatch.setattr(campaign_mod, "publish_to_galaxy_social", opened_unmerged)
    publish_campaign(c, cfg, approved_by="nekrut", campaigns_dir=cdir)
    saved = Campaign.load_slug(c.slug, cdir)
    assert saved.items["linkedin_2"].published and saved.items["linkedin_2"].publish_error is None
    assert any(e.action == "warning" and "auto-merge failed" in e.detail for e in saved.history)


def test_publish_campaign_partial_failure_and_retry(cfg, cdir, publishers) -> None:
    calls, failing, raising = publishers
    c = create_campaign_draft(
        "Release", list(cfg.accounts.values()), mock_llm=True, authors=["alice"], campaigns_dir=cdir
    )
    assert not c.items["twitter_1"].enabled
    put_image(c, "twitter_2", "a.png", png_bytes(), "alice", cdir).alt_text = "Alt"
    failing.add("linkedin_1")
    raising.add("linkedin_2")

    results = publish_campaign(c, cfg, approved_by="nekrut", campaigns_dir=cdir)
    assert [r.account_id for r in results] == ["galaxy_hub", "twitter_2", "linkedin_1", "linkedin_2"]
    assert [r.success for r in results] == [True, True, False, False]
    by_id = {call["id"]: call for call in calls}
    assert by_id["galaxy_hub"]["authors"] == ["alice"]
    assert [m.name for m in by_id["twitter_2"]["media"]] == ["a.png"] and by_id["twitter_2"]["media"][
        0
    ].alt_text == "Alt"
    assert by_id["linkedin_1"]["media"] is None

    saved = Campaign.load_slug(c.slug, cdir)
    assert (
        saved.items["galaxy_hub"].published
        and saved.items["galaxy_hub"].publish_url == "https://example.org/galaxy_hub"
    )
    assert saved.items["linkedin_1"].publish_error == "HTTP 500: boom" and not saved.items["linkedin_1"].published
    assert "publisher crashed" in saved.items["linkedin_2"].publish_error
    assert saved.status == "draft" and saved.approved_by == "nekrut" and saved.approved_at
    assert saved.history[-1].action == "approved"

    # retry one channel: published ones are never re-posted, others not touched
    calls.clear()
    failing.clear()
    results = publish_campaign(saved, cfg, approved_by="nekrut", campaigns_dir=cdir, only=["linkedin_1"])
    assert [call["id"] for call in calls] == ["linkedin_1"] and results[0].success
    assert saved.items["linkedin_1"].published and saved.items["linkedin_1"].publish_error is None
    assert saved.status == "draft" and saved.history[-1].action == "retried"

    raising.clear()
    calls.clear()
    publish_campaign(saved, cfg, approved_by="nekrut", campaigns_dir=cdir)
    assert [call["id"] for call in calls] == ["linkedin_2"]
    assert Campaign.load_slug(c.slug, cdir).status == "published"

    calls.clear()
    assert publish_campaign(saved, cfg, campaigns_dir=cdir) == [] and calls == []


def test_publish_campaign_dry_run_and_unconfigured(cfg, cdir, publishers) -> None:
    calls, _, _ = publishers
    c = _draft(cfg, cdir, accounts=cfg.select_accounts("twitter_2,linkedin_1"))
    results = publish_campaign(c, cfg, dry_run=True, campaigns_dir=cdir)
    assert all(r.success and r.dry_run for r in results)
    assert not any(i.published for i in c.items.values()) and c.approved_by is None and c.status == "draft"

    del cfg.accounts["linkedin_1"]
    calls.clear()
    results = publish_campaign(c, cfg, approved_by="nekrut", campaigns_dir=cdir)
    assert [call["id"] for call in calls] == ["twitter_2"]
    failed = next(r for r in results if r.account_id == "linkedin_1")
    assert not failed.success and "not configured" in failed.error


def test_publish_campaign_persists_each_published_channel(cfg, cdir, monkeypatch) -> None:
    class Crash(BaseException):  # e.g. the server being killed mid-publish
        pass

    def ok(acc, content, dry_run=False, media=None):
        return PublishResult(
            account_id=acc.id,
            account_name=acc.name,
            platform=acc.platform,
            success=True,
            url="https://x.com/i/web/status/1",
            content=content,
        )

    def crash(acc, content, dry_run=False, media=None):
        raise Crash()

    c = _draft(cfg, cdir, accounts=cfg.select_accounts("twitter_2,linkedin_1"))
    monkeypatch.setattr(campaign_mod, "publish_to_twitter", ok)
    monkeypatch.setattr(campaign_mod, "publish_to_linkedin", crash)
    with pytest.raises(Crash):
        publish_campaign(c, cfg, approved_by="nekrut", campaigns_dir=cdir)
    saved = Campaign.load_slug(c.slug, cdir)
    # the tweet went out: a retry after restart must not post it again
    assert saved.items["twitter_2"].published and saved.items["twitter_2"].publish_url == "https://x.com/i/web/status/1"
    assert not saved.items["linkedin_1"].published


def test_clear_stale_busy(cfg, cdir) -> None:
    a = _draft(cfg, cdir, accounts=cfg.select_accounts("twitter_2"))
    b = create_campaign_draft("Other", cfg.select_accounts("twitter_2"), mock_llm=True, campaigns_dir=cdir)
    idle = create_campaign_draft("Idle", cfg.select_accounts("twitter_2"), mock_llm=True, campaigns_dir=cdir)
    a.busy = "AI is working…"
    a.save(cdir)
    b.busy, b.archived = "Publishing…", True
    b.save(cdir)
    assert clear_stale_busy(cdir) == 2
    for slug in (a.slug, b.slug):
        c = Campaign.load_slug(slug, cdir)
        assert c.busy is None and c.chat[-1].text == "Interrupted by a server restart; please retry."
        assert c.chat[-1].role == "system"
    assert Campaign.load_slug(idle.slug, cdir).chat == []
    assert clear_stale_busy(cdir) == 0


def test_normalize_hub_content(cfg, cdir) -> None:
    c = _draft(cfg, cdir, authors=["dana"])
    out = normalize_hub_content(c, "# A title\n\nSome body")
    assert _frontmatter(out)["contributions"]["authorship"] == ["dana"] and out == out.strip()


def test_markdown_reports(cfg, cdir) -> None:
    c = _draft(cfg, cdir, authors=["alice"])
    put_image(c, "twitter_2", "a.png", png_bytes(), "alice", cdir).alt_text = "A red square"
    md = campaign_mod.render_campaign_markdown(c)
    assert "**Hub Authors:** alice" in md and "Image `a.png`: A red square" in md
    results = [
        PublishResult(
            account_id="twitter_2",
            account_name="X",
            platform="twitter",
            success=True,
            url="https://x.com/1",
            content="hi",
        ),
        PublishResult(
            account_id="linkedin_1", account_name="LI", platform="linkedin", success=False, error="boom", content="yo"
        ),
        PublishResult(
            account_id="galaxy_hub", account_name="Hub", platform="galaxy_hub", success=True, dry_run=True, content="md"
        ),
    ]
    report = format_markdown_report(results)
    assert report.startswith("## Outreach Studio — Publication Report")
    assert "✅ **PUBLISHED**" in report and "- **Link:** https://x.com/1" in report
    assert "❌ **FAILED**" in report and "- **Error:** `boom`" in report
    assert "🧪 **DRY RUN (Preview Only)**" in report


# ---------------------------------------------------------------------------
# Auth
# ---------------------------------------------------------------------------


def test_users_allowlist_roles(tmp_path) -> None:
    path = auth.users_file()
    assert path == tmp_path / "users.json"
    assert auth.load_users() == {} and auth.get_role("nekrut") is None
    auth.add_user("@Nekrut", "approver")
    auth.add_user("alice")
    assert auth.load_users() == {"nekrut": {"role": "approver"}, "alice": {"role": "editor"}}
    assert oct(path.stat().st_mode & 0o777) == "0o600"
    assert auth.get_role("NEKRUT") == "approver" and auth.get_role("@alice") == "editor"
    assert auth.get_role("") is None and auth.get_role(None) is None
    auth.add_user("ALICE", "approver")  # update, not duplicate
    assert auth.load_users()["alice"] == {"role": "approver"}
    with pytest.raises(ValueError):
        auth.add_user("bob", "admin")
    with pytest.raises(ValueError):
        auth.add_user("bad handle!")
    with pytest.raises(ValueError):
        auth.add_user("-leading-dash")
    assert auth.remove_user("Alice") and not auth.remove_user("alice") and not auth.remove_user("ghost")
    assert set(auth.load_users()) == {"nekrut"} and auth.ROLES == ("approver", "editor")


def test_users_file_default(monkeypatch) -> None:
    monkeypatch.delenv("OUTREACH_USERS_FILE")
    assert auth.users_file() == REPO / "users.json"
    assert campaign_mod.MAX_IMAGES == {"twitter": 4, "linkedin": 20, "galaxy_social": 20, "galaxy_hub": 20}


def test_users_file_legacy_and_invalid(tmp_path) -> None:
    path = tmp_path / "users.json"
    path.write_text(json.dumps({"old": "pbkdf2$hash", "Bob": {"role": "editor"}, "eve": {"role": "admin"}}))
    assert auth.load_users() == {"bob": {"role": "editor"}}
    assert auth.get_role("old") is None and auth.get_role("eve") is None
    path.write_text("{not json")
    with pytest.raises(ValueError):
        auth.load_users()  # fail closed


def test_session_store(tmp_path, monkeypatch) -> None:
    import sqlite3

    store = auth.SessionStore()
    assert store.path.exists() and (store.path.stat().st_mode & 0o777) == 0o600
    s = store.create("Nekrut")
    assert s.user == "Nekrut" and s.token != s.csrf and len(s.csrf) >= 32
    assert store.get(s.token) == s
    # (a) Session persists across reinstantiating SessionStore (simulating server restart)
    reopened = auth.SessionStore()
    assert reopened.get(s.token) == s
    assert store.get(None) is None and store.get("") is None and store.get("nope") is None
    reopened.delete(s.token)
    assert store.get(s.token) is None and reopened.get(s.token) is None

    # (b) Expired sessions are rejected and pruned from SQLite
    short = auth.SessionStore(ttl=-1)
    t = short.create("x")
    with sqlite3.connect(short.path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM sessions WHERE token = ?", (t.token,)).fetchone()[0] == 1
    assert short.get(t.token) is None
    with sqlite3.connect(short.path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM sessions WHERE token = ?", (t.token,)).fetchone()[0] == 0

    # Creating a new session also prunes any stale expired rows left in SQLite
    stale = short.create("stale_user")
    fresh_store = auth.SessionStore(ttl=3600)
    live = fresh_store.create("live_user")
    with sqlite3.connect(fresh_store.path) as conn:
        tokens = {r[0] for r in conn.execute("SELECT token FROM sessions").fetchall()}
    assert tokens == {live.token} and stale.token not in tokens

    # (c) Removing a user from users.json invalidates their session in SQLite
    auth.add_user("tempuser", "editor")
    u_sess = fresh_store.create("TempUser")
    assert fresh_store.get(u_sess.token) == u_sess
    assert auth.remove_user("tempuser") is True
    assert fresh_store.get(u_sess.token) is None

    # Default sessions_file() and OUTREACH_SESSIONS_FILE override
    custom_db = tmp_path / "nested" / "custom-sessions.db"
    monkeypatch.setenv("OUTREACH_SESSIONS_FILE", str(custom_db))
    cstore = auth.SessionStore()
    cs = cstore.create("alice")
    assert custom_db.is_file() and (custom_db.stat().st_mode & 0o777) == 0o600
    assert auth.SessionStore(path=custom_db).get(cs.token) == cs
    monkeypatch.delenv("OUTREACH_SESSIONS_FILE")
    assert auth.sessions_file() == REPO / "sessions.db"


def test_oauth_state_single_use() -> None:
    store = auth.SessionStore()
    state = store.create_oauth_state()
    other = store.create_oauth_state()
    assert state != other
    # OAuth state also survives store reinstantiation before expiry
    assert auth.SessionStore().consume_oauth_state(state)
    assert not store.consume_oauth_state(state)  # single use
    assert not store.consume_oauth_state("forged") and not store.consume_oauth_state(None)
    expired_store = auth.SessionStore(state_ttl=-1)
    expired = expired_store.create_oauth_state()
    assert not expired_store.consume_oauth_state(expired)


def test_oauth_settings_and_urls(monkeypatch) -> None:
    assert auth.oauth_settings() == ("", "", "")
    monkeypatch.setenv("GITHUB_OAUTH_CLIENT_ID", " cid ")
    monkeypatch.setenv("GITHUB_OAUTH_CLIENT_SECRET", "secret")
    monkeypatch.setenv("OUTREACH_PUBLIC_URL", "https://garage-max.tailf1b947.ts.net/")
    client_id, secret, public = auth.oauth_settings()
    assert (client_id, secret, public) == ("cid", "secret", "https://garage-max.tailf1b947.ts.net")
    assert auth.redirect_uri(public) == "https://garage-max.tailf1b947.ts.net/auth/callback"
    url = auth.github_authorize_url("cid", auth.redirect_uri(public), "st8")
    assert url.startswith("https://github.com/login/oauth/authorize?")
    assert "client_id=cid" in url and "state=st8" in url and "allow_signup=false" in url
    assert "redirect_uri=https%3A%2F%2Fgarage-max.tailf1b947.ts.net%2Fauth%2Fcallback" in url
    assert "scope" not in url


def test_github_exchange_code_and_login(monkeypatch) -> None:
    seen = {}

    def ok_post(url, **kwargs):
        seen["url"], seen["kwargs"] = url, kwargs
        return FakeResponse(200, {"access_token": "gho_abc", "token_type": "bearer"})

    monkeypatch.setattr(httpx, "post", ok_post)
    assert auth.github_exchange_code("cid", "cs", "code1", "https://x/auth/callback") == "gho_abc"
    assert seen["url"] == "https://github.com/login/oauth/access_token"
    assert seen["kwargs"]["headers"]["Accept"] == "application/json"
    assert (
        seen["kwargs"]["data"]["code"] == "code1"
        and seen["kwargs"]["data"]["redirect_uri"] == "https://x/auth/callback"
    )

    monkeypatch.setattr(httpx, "post", lambda url, **kw: FakeResponse(200, {"error": "bad_verification_code"}))
    with pytest.raises(ValueError, match="bad_verification_code"):
        auth.github_exchange_code("cid", "cs", "code1", "r")
    monkeypatch.setattr(httpx, "post", lambda url, **kw: FakeResponse(200, {"scope": ""}))
    with pytest.raises(ValueError):
        auth.github_exchange_code("cid", "cs", "code1", "r")

    def down(url, **kw):
        raise httpx.ConnectError("no route")

    monkeypatch.setattr(httpx, "post", down)
    with pytest.raises(ValueError):
        auth.github_exchange_code("cid", "cs", "code1", "r")

    def user(url, **kwargs):
        assert url == "https://api.github.com/user"
        assert kwargs["headers"]["Authorization"] == "Bearer gho_abc"
        return FakeResponse(200, {"login": "Nekrut", "id": 1})

    monkeypatch.setattr(httpx, "get", user)
    assert auth.github_user("gho_abc") == ("Nekrut", 1)
    monkeypatch.setattr(httpx, "get", lambda url, **kw: FakeResponse(401, {"message": "Bad credentials"}))
    with pytest.raises(ValueError):
        auth.github_user("bad")
    monkeypatch.setattr(httpx, "get", lambda url, **kw: FakeResponse(200, {"login": "Nekrut"}))
    with pytest.raises(ValueError, match="no login or id"):
        auth.github_user("gho_abc")


def test_github_id_pinned_at_first_sign_in(tmp_path) -> None:
    auth.add_user("alice", "approver")
    assert auth.role_for_github_user("Alice", 101) == "approver"
    assert auth.load_users()["alice"] == {"role": "approver", "github_id": 101}
    assert auth.role_for_github_user("alice", 101) == "approver"
    # GitHub freed the handle and someone else registered it: no role
    assert auth.role_for_github_user("alice", 999) is None
    assert auth.role_for_github_user("nobody", 5) is None
    auth.add_user("alice", "editor")  # a role change keeps the pin
    assert auth.load_users()["alice"] == {"role": "editor", "github_id": 101}
    auth.remove_user("alice")
    auth.add_user("alice", "editor")  # re-adding re-pins at the next sign-in
    assert auth.role_for_github_user("alice", 999) == "editor"


# ---------------------------------------------------------------------------
# Slack
# ---------------------------------------------------------------------------


def test_slack_helpers(monkeypatch) -> None:
    assert notify.public_url("/c/x") == "http://localhost:8787/c/x"
    monkeypatch.setenv("OUTREACH_PUBLIC_URL", "https://garage-max.tailf1b947.ts.net/")
    assert notify.public_url("/c/x") == "https://garage-max.tailf1b947.ts.net/c/x"
    assert notify.slack_escape("a & <b>") == "a &amp; &lt;b&gt;"
    assert (
        notify.slack_link("https://e.org/?a=1&b=2", "R&D <news>") == "<https://e.org/?a=1&amp;b=2|R&amp;D &lt;news&gt;>"
    )


def test_slack_notify(monkeypatch) -> None:
    sent = []

    def fake_post(url, **kwargs):
        sent.append((url, kwargs))
        return FakeResponse(200)

    monkeypatch.setattr(httpx, "post", fake_post)
    assert notify.slack_notify("hi") is False and sent == []  # unset
    monkeypatch.setenv("SLACK_WEBHOOK_URL", "https://hooks.slack.test/T/B/X")
    assert notify.slack_notify("hello") is True
    assert sent == [("https://hooks.slack.test/T/B/X", {"json": {"text": "hello"}, "timeout": 10.0})]
    monkeypatch.setattr(httpx, "post", lambda url, **kw: FakeResponse(500, text="nope"))
    assert notify.slack_notify("x") is False

    def boom(url, **kw):
        raise httpx.ConnectError(f"cannot reach {url}")

    monkeypatch.setattr(httpx, "post", boom)
    assert notify.slack_notify("x") is False  # never raises


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def test_cli_removed_commands() -> None:
    choices = set(cli.build_parser()._subparsers._group_actions[0].choices)
    assert {"draft", "approve", "serve", "user-add", "user-remove", "user-list", "auth-check"} <= choices
    assert not {"post", "from-issue"} & choices


def test_cli_user_commands(capsys) -> None:
    assert cli.main(["user-list"]) == 0
    assert cli.main(["user-add", "@Nekrut", "--approver"]) == 0
    assert cli.main(["user-add", "alice"]) == 0
    assert auth.get_role("nekrut") == "approver" and auth.get_role("alice") == "editor"
    assert cli.main(["user-add", "alice", "--approver"]) == 0
    assert auth.get_role("alice") == "approver"
    assert cli.main(["user-add", "bad handle!"]) == 1
    capsys.readouterr()
    assert cli.main(["user-list"]) == 0
    out = capsys.readouterr().out
    assert "nekrut" in out and "alice" in out and "approver" in out
    assert cli.main(["user-remove", "ALICE"]) == 0 and auth.get_role("alice") is None
    assert cli.main(["user-remove", "ghost"]) == 1


def test_cli_draft_and_approve(monkeypatch, cdir, tmp_path, publishers) -> None:
    calls, _, _ = publishers
    real = cli.create_campaign_draft
    monkeypatch.setattr(cli, "create_campaign_draft", lambda **kw: real(**kw, campaigns_dir=cdir))
    config = str(REPO / "tests" / "accounts.yaml")
    rc = cli.main(
        [
            "--config",
            config,
            "draft",
            "CLI news",
            "--accounts",
            "galaxy_hub,twitter_2",
            "--authors",
            "nekrut, @bob",
            "--mock-llm",
        ]
    )
    assert rc == 0
    (c,) = list_campaigns(cdir)
    assert c.authors == ["nekrut", "bob"] and c.created_by == getpass.getuser()
    assert _frontmatter(c.items["galaxy_hub"].content)["contributions"]["authorship"] == ["nekrut", "bob"]

    path = cdir / f"{c.slug}.json"
    report = tmp_path / "report.md"
    rc = cli.main(
        ["--config", config, "approve", "--campaign-file", str(path), "--dry-run", "--markdown-out", str(report)]
    )
    assert rc == 0 and "DRY RUN" in report.read_text()
    assert {call["id"] for call in calls} == {"galaxy_hub", "twitter_2"} and all(call["dry_run"] for call in calls)

    c.items["twitter_2"].content = "x" * 400
    c.save(cdir)
    calls.clear()
    assert cli.main(["--config", config, "approve", "--campaign-file", str(path)]) == 1
    assert calls == []

    c.items["twitter_2"].content = "fine"
    c.save(cdir)
    assert cli.main(["--config", config, "approve", "--campaign-file", str(path)]) == 0
    saved = Campaign.load(path)
    assert saved.status == "published" and saved.approved_by == getpass.getuser()


def test_cli_approve_default_is_the_last_cli_draft(monkeypatch, cdir, publishers) -> None:
    calls, _, _ = publishers
    monkeypatch.setattr(cli, "CAMPAIGNS_DIR", cdir)
    config = str(REPO / "tests" / "accounts.yaml")
    mine = _draft(StudioConfig.load(config), cdir, accounts=StudioConfig.load(config).select_accounts("twitter_2"))
    # later: the dashboard edits this one and saves another campaign
    mine.items["twitter_2"].content = "edited in the dashboard"
    mine.save(cdir)
    other = new_campaign("Someone else's", StudioConfig.load(config).select_accounts("linkedin_1"), campaigns_dir=cdir)
    other.busy = None
    other.items["linkedin_1"].content = "not mine"
    other.save(cdir)

    seen_busy = []
    real_publish = cli.publish_campaign

    def spy(campaign, *a, **kw):
        seen_busy.append(Campaign.load_slug(campaign.slug, cdir).busy)
        return real_publish(campaign, *a, **kw)

    monkeypatch.setattr(cli, "publish_campaign", spy)
    assert cli.main(["--config", config, "approve"]) == 0
    assert [(c["id"], c["content"]) for c in calls] == [("twitter_2", "edited in the dashboard")]
    assert seen_busy == ["Publishing… (CLI)"]  # the dashboard refuses edits and approvals meanwhile
    saved = Campaign.load_slug(mine.slug, cdir)
    assert saved.busy is None and saved.status == "published"
    assert not Campaign.load_slug(other.slug, cdir).items["linkedin_1"].published

    # busy (e.g. a dashboard job): refused
    saved.busy = "AI is working…"
    saved.items["twitter_2"].published = False
    saved.save(cdir)
    calls.clear()
    assert cli.main(["--config", config, "approve"]) == 1 and calls == []


def test_cli_catches_llm_errors(monkeypatch) -> None:
    def boom(**kw):
        raise LLMError("claude CLI failed")

    monkeypatch.setattr(cli, "create_campaign_draft", boom)
    assert cli.main(["--config", str(REPO / "tests" / "accounts.yaml"), "draft", "x", "--accounts", "twitter_2"]) == 1


def test_cli_linkedin_oauth_prints_expiry(monkeypatch, capsys) -> None:
    monkeypatch.setattr("builtins.input", lambda prompt="": "http://localhost:8765/callback?code=abc&state=x")
    seen = {}

    def exchange(client_id, client_secret, code, redirect_uri):
        seen.update(client_id=client_id, code=code, redirect_uri=redirect_uri)
        return {"access_token": "li-tok", "expires_in": 60 * 86400}

    monkeypatch.setattr(cli, "exchange_linkedin_code", exchange)
    monkeypatch.setattr(cli, "resolve_linkedin_author_urn", lambda token: ("urn:li:person:x", "Anton"))
    rc = cli.main(
        ["--config", str(REPO / "tests" / "accounts.yaml"), "linkedin-oauth", "--client-id", "cid", "--client-secret", "cs"]
    )
    assert rc == 0
    assert seen == {"client_id": "cid", "code": "abc", "redirect_uri": "http://localhost:8765/callback"}
    out = capsys.readouterr().out
    assert "LINKEDIN_1_ACCESS_TOKEN=li-tok" in out and "LINKEDIN_1_AUTHOR_URN=urn:li:person:x" in out
    assert "Token expires" in out and "(in 60 days)" in out


def test_cli_auth_check(monkeypatch, capsys) -> None:
    for name in (
        "verify_twitter_account",
        "verify_galaxy_social_account",
        "verify_galaxy_hub_account",
        "verify_linkedin_account",
    ):
        monkeypatch.setattr(cli, name, lambda acc: (True, "ok"))
    expiry = {"active": True, "status": "active", "expires_at": int(time.time()) + 20 * 86400}
    monkeypatch.setattr(cli, "linkedin_token_expiry", lambda acc: expiry)
    config = str(REPO / "tests" / "accounts.yaml")
    assert cli.main(["--config", config, "auth-check"]) == 0
    out = capsys.readouterr().out
    assert "token expires" in out and "SLACK_WEBHOOK_URL not set" in out
    expiry.update(active=False, status="revoked")
    assert cli.main(["--config", config, "auth-check"]) == 1


# ---------------------------------------------------------------------------
# Video / Cartoon Card & Galaxy Broadcast Notification Extensions
# ---------------------------------------------------------------------------


def _mp4_bytes() -> bytes:
    return b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + b"\x00" * 32


def test_youtube_id_and_hub_video_embeds(tmp_path, monkeypatch, cfg) -> None:
    for url, expected in (
        ("https://www.youtube.com/watch?v=dQw4w9WgXcQ&feature=youtu.be", "dQw4w9WgXcQ"),
        ("https://youtu.be/2xEFtTS3DSk?si=abc", "2xEFtTS3DSk"),
        ("https://www.youtube.com/shorts/AbCdEf_1234", "AbCdEf_1234"),
        ("https://www.youtube-nocookie.com/embed/l2DSGWFEzyM", "l2DSGWFEzyM"),
        ("https://galaxyproject.org/this-galactic-life/", None),
        ("", None),
    ):
        assert hub_pub.youtube_video_id(url) == expected

    cdir = tmp_path / "campaigns"
    srt = b"1\n00:00:00,000 --> 00:00:03,000\nSam: Check the BAM header first.\n\n2\n00:00:03,500 --> 00:00:06,000\nBam: Reproducibility wins.\n"
    camp = new_campaign(
        "Episode 1 of This Galactic Life",
        cfg.select_accounts("galaxy_hub,linkedin_1,linkedin_2"),
        url="https://galaxyproject.org/agents/",
        authors=["nekrut"],
        campaigns_dir=cdir,
        video_url="https://youtu.be/2xEFtTS3DSk",
        video_title="Ep 1: Sam & Bam",
        video_series_url="/this-galactic-life/",
        video_thumbnail=("ep1-still.png", png_bytes()),
        video_uploads=[("ep1.srt", srt), ("ep1-clip.mp4", _mp4_bytes())],
    )
    campaign_mod.fill_campaign(camp, cfg.select_accounts("galaxy_hub,linkedin_1,linkedin_2"), mock_llm=True, campaigns_dir=cdir)
    camp.busy = None
    camp.save(cdir)

    hub_md = camp.items["galaxy_hub"].content
    assert 'src="https://www.youtube-nocookie.com/embed/2xEFtTS3DSk"' in hub_md
    assert 'title="Ep 1: Sam &amp; Bam"' in hub_md
    assert "[This Galactic Life](/this-galactic-life/)" in hub_md

    # Social drafts know about the YouTube URL and carry the video thumbnail attachment
    assert "https://youtu.be/2xEFtTS3DSk" in camp.items["linkedin_1"].content
    assert "https://youtu.be/2xEFtTS3DSk" in camp.items["linkedin_2"].content
    assert camp.video_thumbnail == "ep1-still.png"
    assert "ep1-still.png" in camp.items["linkedin_1"].images
    assert "ep1-still.png" in camp.items["linkedin_2"].images

    # Subtitle dialogue extracted for the LLM prompt
    vinfo = campaign_mod.video_info(camp, cdir)
    assert vinfo is not None and "Sam: Check the BAM header first." in vinfo.subtitles_text
    assert "00:00:00" not in vinfo.subtitles_text
    sys_prompt = generator._build_system_prompt([cfg.accounts["galaxy_hub"], cfg.accounts["linkedin_1"]], video=vinfo)
    assert "<video_subtitles>" in sys_prompt and "Sam: Check the BAM header first." in sys_prompt

    # Native MP4 fallback card when video_url is cleared
    camp.video_url = None
    campaign_mod.sync_hub_video(camp, camp.items["galaxy_hub"])
    assert '<source src="./ep1-clip.mp4" type="video/mp4" />' in camp.items["galaxy_hub"].content
    assert 'src="./ep1.srt"' in camp.items["galaxy_hub"].content


def test_galaxy_notification_schema_export_auth_and_gated_publish(tmp_path, monkeypatch) -> None:
    import datetime as dt

    from outreach_studio.publishers import galaxy_notification as gn_pub

    real_cfg = StudioConfig.load(REPO / "accounts.yaml")
    acc = real_cfg.accounts["galaxy_notification"]
    assert acc.platform == "galaxy_notification" and acc.enabled and not acc.preselect
    # X / Twitter remains disabled in real accounts.yaml
    assert not real_cfg.accounts["twitter_1"].enabled and not real_cfg.accounts["twitter_2"].enabled

    # Generate mock campaign including galaxy_notification
    cdir = tmp_path / "campaigns"
    camp = create_campaign_draft(
        "Verifiable Agentic Science on Public Galaxy",
        [real_cfg.accounts["galaxy_hub"], acc],
        url="https://galaxyproject.org/agents/",
        authors=["nekrut"],
        mock_llm=True,
        campaigns_dir=cdir,
    )
    notif_item = camp.items["galaxy_notification"]
    assert gn_pub.galaxy_notification_problems(notif_item.content) == []
    assert item_length(notif_item) <= 280

    # Verify exact `/api/notifications/broadcast` payload schema (ActionLink uses `action_name` + `link`, +48h default)
    fixed_now = dt.datetime(2026, 12, 3, 15, 0, 0, tzinfo=dt.timezone.utc)
    # Also verify `link_name` alias normalizes to `action_name`
    raw_with_alias = {
        "subject": "Agentic Science on Galaxy",
        "message": "Try reproducible AI workflows on UseGalaxy.",
        "variant": "info",
        "expiration_hours": 48,
        "action_links": [{"link_name": "Explore Agents", "link": "https://galaxyproject.org/agents/"}],
    }
    payload = gn_pub.build_broadcast_payload(raw_with_alias, now=fixed_now)
    assert payload == {
        "source": "galaxy_outreach",
        "category": "broadcast",
        "variant": "info",
        "publication_time": "2026-12-03T15:00:00Z",
        "expiration_time": "2026-12-05T15:00:00Z",
        "content": {
            "category": "broadcast",
            "subject": "Agentic Science on Galaxy",
            "message": "Try reproducible AI workflows on UseGalaxy.",
            "action_links": [{"action_name": "Explore Agents", "link": "https://galaxyproject.org/agents/"}],
        },
    }
    curl_cmd = gn_pub.export_broadcast_curl(raw_with_alias, now=fixed_now)
    assert "https://usegalaxy.org/api/notifications/broadcast" in curl_cmd
    assert "x-api-key: $GALAXY_ADMIN_API_KEY" in curl_cmd

    # Dry-run never touches network even without GALAXY_ADMIN_API_KEY
    dry = gn_pub.publish_to_galaxy_notification(acc, notif_item.content, dry_run=True)
    assert dry.success and dry.dry_run and dry.url == "https://usegalaxy.org/api/notifications/broadcast"

    # Without GALAXY_ADMIN_API_KEY: direct publish fails cleanly and auth-check reports missing key
    ok, msg = gn_pub.verify_galaxy_notification_account(acc)
    assert not ok and "Missing GALAXY_ADMIN_API_KEY" in msg
    no_key_res = gn_pub.publish_to_galaxy_notification(acc, notif_item.content, dry_run=False)
    assert not no_key_res.success and "Missing GALAXY_ADMIN_API_KEY" in (no_key_res.error or "")

    # Bulk publish_campaign NEVER auto-publishes galaxy_notification even when GALAXY_ADMIN_API_KEY is set!
    monkeypatch.setenv("GALAXY_ADMIN_URL", "https://galaxy.example.org")
    monkeypatch.setenv("GALAXY_ADMIN_API_KEY", "gxy-admin-secret")
    posted = []
    monkeypatch.setattr(
        campaign_mod,
        "publish_to_galaxy_hub",
        lambda a, content, dry_run=False, media=None, authors=None, extra_files=None: PublishResult(
            account_id=a.id, account_name=a.name, platform=a.platform, success=True, url="https://github.com/pr/1", content=content
        ),
    )

    def fake_post(url, **kwargs):
        posted.append((url, kwargs))
        return FakeResponse(200, {"total_notifications_sent": 1, "notification": {"id": "notif_abc123"}})

    monkeypatch.setattr(httpx, "post", fake_post)
    monkeypatch.setattr(
        httpx,
        "get",
        lambda url, **kw: FakeResponse(200, {"username": "nekrut", "is_admin": True}),
    )
    ok, msg = gn_pub.verify_galaxy_notification_account(acc)
    assert ok and "nekrut" in msg

    bulk_results = publish_campaign(camp, real_cfg, approved_by="nekrut", campaigns_dir=cdir)
    assert [r.account_id for r in bulk_results] == ["galaxy_hub"]
    assert posted == []  # broadcast was NOT sent during bulk approve!
    assert camp.items["galaxy_hub"].published and not camp.items["galaxy_notification"].published
    assert camp.status == "draft"

    # Explicit gated publish (`only=["galaxy_notification"]`) sends the broadcast
    bcast_results = publish_campaign(camp, real_cfg, approved_by="nekrut", campaigns_dir=cdir, only=["galaxy_notification"])
    assert len(bcast_results) == 1 and bcast_results[0].success and bcast_results[0].post_id == "notif_abc123"
    assert len(posted) == 1
    assert posted[0][0] == "https://galaxy.example.org/api/notifications/broadcast"
    assert posted[0][1]["headers"]["x-api-key"] == "gxy-admin-secret"
    assert posted[0][1]["json"]["category"] == "broadcast"
    assert camp.items["galaxy_notification"].published and camp.status == "published"


def test_a_busy_provider_is_tried_again_and_then_gives_its_own_reason(monkeypatch) -> None:
    """Free-tier capacity comes and goes: a 503 should cost a few seconds, not a set of drafts."""
    slept: list[float] = []
    monkeypatch.setattr(generator.time, "sleep", slept.append)
    monkeypatch.setenv("OUTREACH_LLM_PROVIDER", "gemini")
    monkeypatch.setenv("GEMINI_API_KEY", "AIzaTEST")
    busy = {"error": {"code": 503, "message": "This model is currently experiencing high demand."}}
    answers = [
        httpx.Response(503, json=busy),
        httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": '{"ok": "yes"}'}]}}]}),
    ]

    def fake_post(url, **kwargs):
        response = answers.pop(0)
        response.request = httpx.Request("POST", url)
        response.raise_for_status()
        return response

    monkeypatch.setattr(httpx, "post", fake_post)
    assert generator._complete("s", "u") == '{"ok": "yes"}'
    assert slept == [2.0] and answers == []


def test_retries_stop_at_the_limit_and_leave_a_bad_request_alone(monkeypatch) -> None:
    monkeypatch.setattr(generator.time, "sleep", lambda _: None)
    monkeypatch.setenv("OUTREACH_LLM_PROVIDER", "gemini")
    monkeypatch.setenv("GEMINI_API_KEY", "AIzaTEST")
    tries = {"n": 0}

    def answer(status, body):
        def fake_post(url, **kwargs):
            tries["n"] += 1
            response = httpx.Response(status, json=body, request=httpx.Request("POST", url))
            response.raise_for_status()

        return fake_post

    # A model that is gone is not worth asking again, and the reply says which one and what to use
    gone = {"error": {"message": "This model models/gemini-2.5-flash is no longer available to new users."}}
    monkeypatch.setattr(httpx, "post", answer(404, gone))
    with pytest.raises(LLMError, match="HTTP 404 — This model models/gemini-2.5-flash is no longer available"):
        generator._complete("s", "u")
    assert tries["n"] == 1

    # A busy provider is asked again, up to the limit, and then says why it gave up
    tries["n"] = 0
    monkeypatch.setenv("OUTREACH_LLM_RETRIES", "3")
    monkeypatch.setattr(httpx, "post", answer(503, {"error": {"message": "high demand"}}))
    with pytest.raises(LLMError, match="HTTP 503 — high demand"):
        generator._complete("s", "u")
    assert tries["n"] == 3


def test_a_dropped_connection_is_tried_again(monkeypatch) -> None:
    """What a free-tier key sees most: the server hangs up mid-generation."""
    monkeypatch.setattr(generator.time, "sleep", lambda _: None)
    monkeypatch.setenv("OUTREACH_LLM_PROVIDER", "gemini")
    monkeypatch.setenv("GEMINI_API_KEY", "AIzaTEST")
    calls = {"n": 0}

    def fake_post(url, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise httpx.RemoteProtocolError("Server disconnected without sending a response.")
        return httpx.Response(
            200,
            json={"candidates": [{"content": {"parts": [{"text": "{}"}]}}]},
            request=httpx.Request("POST", url),
        )

    monkeypatch.setattr(httpx, "post", fake_post)
    assert generator._complete("s", "u") == "{}"
    assert calls["n"] == 2


def test_the_provider_says_how_long_to_wait(monkeypatch) -> None:
    slept: list[float] = []
    monkeypatch.setattr(generator.time, "sleep", slept.append)
    monkeypatch.setenv("OUTREACH_LLM_PROVIDER", "gemini")
    monkeypatch.setenv("GEMINI_API_KEY", "AIzaTEST")
    quota = {"error": {"message": "quota", "details": [{"@type": "type.googleapis.com/google.rpc.RetryInfo",
                                                        "retryDelay": "17s"}]}}
    answers = [
        httpx.Response(429, json=quota),
        httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": "{}"}]}}]}),
    ]

    def fake_post(url, **kwargs):
        response = answers.pop(0)
        response.request = httpx.Request("POST", url)
        response.raise_for_status()
        return response

    monkeypatch.setattr(httpx, "post", fake_post)
    assert generator._complete("s", "u") == "{}"
    assert slept == [17.0]  # the provider's own RetryInfo, not our backoff


def test_the_gemini_default_model_is_one_a_new_key_can_use(monkeypatch) -> None:
    """gemini-2.5-flash was retired for new keys: the default must be a model they can actually call."""
    seen = {}
    monkeypatch.setattr(
        httpx, "post",
        lambda url, **kw: seen.update(url=url) or httpx.Response(
            200, json={"candidates": [{"content": {"parts": [{"text": "{}"}]}}]}, request=httpx.Request("POST", url)
        ),
    )
    generator._call_gemini("s", "u", "AIzaTEST", None)
    assert f"models/{generator.DEFAULT_GEMINI_MODEL}:generateContent" in seen["url"]
    assert generator.DEFAULT_GEMINI_MODEL != "gemini-2.5-flash"
