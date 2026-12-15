from __future__ import annotations

import json
from pathlib import Path

import pytest

from outreach_studio import generator, style, web

SKILL_MD = """---
name: nekrut-writing
---

# Writing in the author's voice

Intro text that is not a rule.

## 1. HARD RULES

**No semicolons in prose.** Ever.

---

## 2. VOICE IN ONE SCREEN

Confident first-person plural.

## 3. WORD AND PHRASE BANS

### 3.1 Author-specific bans

Ban `ships`.

### 3.2 Contested terminology (federal proposals, 2026)

Remove `equity`.

### 3.3 General AI tells

delve, tapestry.

## 4. CLAIM DISCIPLINE

**Cite every number or cut it.**

## 6. PAGE-LIMIT MECHANICS

Figure plus caption is atomic.
"""

# Same interface as the writing repo's papers/scripts/lint_manuscript_style.py
LINTER = '''
import re

def lint_text(text, is_abstract=False):
    violations = []
    for m in re.finditer(r";", text):
        violations.append({"type": "SEMICOLON_IN_PROSE", "match": ";", "snippet": text[max(0, m.start() - 20):m.end() + 20], "severity": "ERROR"})
    for m in re.finditer(r"\\bdelv(?:e|ing)\\b", text, flags=re.I):
        violations.append({"type": "LEXICAL_BANNED_WORD", "match": m.group(0), "snippet": text, "severity": "ERROR"})
    violations.append({"type": "LOW_BURSTINESS_FLAT_CADENCE", "match": "flat", "snippet": "", "severity": "WARNING"})
    return {"violations": violations, "text_seen": text}
'''


@pytest.fixture()
def writing_repo(tmp_path, monkeypatch) -> Path:
    repo = tmp_path / "writing"
    (repo / "papers" / "scripts").mkdir(parents=True)
    (repo / "SKILL.md").write_text(SKILL_MD)
    (repo / "papers" / "scripts" / "lint_manuscript_style.py").write_text(LINTER)
    monkeypatch.setenv("OUTREACH_STYLE_PATH", str(repo))
    return repo


def test_style_guide_keeps_outreach_sections(writing_repo) -> None:
    guide = style.style_guide()
    for kept in ("HARD RULES", "No semicolons", "VOICE IN ONE SCREEN", "3.1 Author-specific", "3.3 General AI", "CLAIM DISCIPLINE"):
        assert kept in guide
    for dropped in ("name: nekrut-writing", "Intro text", "Contested terminology", "equity", "PAGE-LIMIT", "---"):
        assert dropped not in guide


def test_style_guide_follows_edits_and_falls_back_to_whole_file(writing_repo) -> None:
    (writing_repo / "SKILL.md").write_text("# Rules\n\nNever say delve.\n")
    assert style.style_guide() == "# Rules\n\nNever say delve."


def test_no_writing_repo_means_no_rules_and_no_lint() -> None:
    assert style.style_guide() == ""
    assert style.lint("We delve; deeply.") == []
    assert "<writing_rules>" not in generator._build_system_prompt([])


def test_to_prose_strips_markup_and_keeps_title_and_tease() -> None:
    md = (
        "---\ntitle: Orbit is out\ntease: A preprint about agents\ntags: [ai]\n---\n\n"
        "## Why it matters\n\nRead [the preprint](https://example.org/a;b) at https://x.org/p;q or `a;b`.\n\n"
        "| tool | note |\n|---|---|\n| a | b; c |\n\n![chart; bars](fig.png)\n\n- 90% faster\n#UseGalaxy @nekrut"
    )
    prose = style.to_prose(md)
    assert prose.startswith("Orbit is out.\n\nA preprint about agents.")
    assert "Why it matters." in prose and "Read the preprint at" in prose
    assert ";" not in prose  # URLs, inline code, table rows and image alt text are not the author's prose
    assert "90\\% faster." in prose  # % escaped so the LaTeX-minded linter does not cut the line
    assert "UseGalaxy nekrut." in prose


def test_lint_reports_errors_and_skips_manuscript_cadence_checks(writing_repo) -> None:
    problems = style.lint("We delve into data; it works.")
    assert len(problems) == 2
    assert problems[0].startswith("semicolon in prose: “;”")
    assert problems[1].startswith("lexical banned word: “delve”")
    assert style.lint("Clean text.") == []


def test_lint_picks_up_linter_edits_and_survives_a_broken_linter(writing_repo) -> None:
    path = writing_repo / "papers" / "scripts" / "lint_manuscript_style.py"
    assert style.lint("a; b")
    path.write_text("def lint_text(text, is_abstract=False):\n    return {'violations': []}\n")
    import os

    os.utime(path, (1, 1))  # a fresh mtime makes the cache reload it
    assert style.lint("a; b") == []
    path.write_text("raise SystemExit('broken')\n")
    os.utime(path, (2, 2))
    assert style.lint("a; b") == []


def test_prompts_carry_the_writing_rules(writing_repo, cfg) -> None:
    accounts = [cfg.accounts["twitter_2"]]
    for prompt in (generator._build_system_prompt(accounts), generator._build_chat_system_prompt(accounts)):
        assert "<writing_rules>" in prompt and "No semicolons in prose" in prompt and "equity" not in prompt


def test_generate_posts_repairs_flagged_drafts_once(writing_repo, monkeypatch, cfg) -> None:
    calls = []

    def fake_complete(system_prompt, user_prompt, image=None, sources=None):
        calls.append((system_prompt, user_prompt))
        if len(calls) == 1:
            return json.dumps({"twitter_2": "We delve into agents; read on.", "linkedin_1": "A clean post."})
        return json.dumps({"reply": "Fixed.", "drafts": {"twitter_2": "We study agents. Read on.", "linkedin_1": "x"}})

    monkeypatch.setattr(generator, "_complete", fake_complete)
    posts = generator.generate_posts("Agents", [cfg.accounts["twitter_2"], cfg.accounts["linkedin_1"]])
    assert {p.account_id: p.content for p in posts} == {
        "twitter_2": "We study agents. Read on.",
        "linkedin_1": "A clean post.",  # not flagged, so the repair turn may not touch it
    }
    assert len(calls) == 2
    assert "semicolon in prose" in calls[1][1] and "- twitter_2:" in calls[1][1] and "linkedin_1:" not in calls[1][1]


def test_generate_posts_skips_repair_when_clean_and_keeps_drafts_if_repair_fails(
    writing_repo, monkeypatch, cfg
) -> None:
    replies = iter([json.dumps({"twitter_2": "Clean."})])
    monkeypatch.setattr(generator, "_complete", lambda *a, **k: next(replies))
    assert generator.generate_posts("x", [cfg.accounts["twitter_2"]])[0].content == "Clean."

    replies = iter([json.dumps({"twitter_2": "Bad; text."}), "not json"])
    monkeypatch.setattr(generator, "_complete", lambda *a, **k: next(replies))
    assert generator.generate_posts("x", [cfg.accounts["twitter_2"]])[0].content == "Bad; text."


def test_chat_turn_repairs_only_changed_drafts(writing_repo, monkeypatch, cfg) -> None:
    calls = []

    def fake_complete(system_prompt, user_prompt, image=None, sources=None):
        calls.append(user_prompt)
        if len(calls) == 1:
            return json.dumps({"reply": "Done.", "drafts": {"twitter_2": "Now with a semicolon; oops."}})
        return json.dumps({"reply": "Fixed.", "drafts": {"twitter_2": "Now without one."}})

    monkeypatch.setattr(generator, "_complete", fake_complete)
    current = {"twitter_2": "Old.", "linkedin_1": "Untouched; old semicolon."}
    reply = generator.chat_turn(
        "Topic", None, [cfg.accounts["twitter_2"], cfg.accounts["linkedin_1"]], current, [], "edit", "bob"
    )
    assert reply.reply == "Done." and reply.drafts == {"twitter_2": "Now without one."}
    assert "Campaign topic / prompt:\nTopic" in calls[1] and "Untouched" not in calls[1]


def test_card_style_notes(writing_repo) -> None:
    assert web._style_notes("Clean.") == ""
    notes = web._style_notes("a; b; c <script>", limit=1)
    assert "Style check: 2 issues" in notes and "…and 1 more" in notes and "<script>" not in notes


def _agy_result(response: str, **extra) -> str:
    return json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": response, **extra}})


def _agy_sub(conv: str, kind: str) -> str:
    sub = {"type_name": kind, "role": kind, "conversation_id": conv}
    return json.dumps({"event": "step_update", "step_update": {"subagent_info": {"subagents": [sub]}}})


class FakePopen:
    """Stands in for agy: `behave(cmd, kw)` returns (stdout lines, exit code, stderr) and may write files."""

    def __init__(self, behave, cmd, **kw):
        lines, self.returncode, stderr = behave(cmd, kw)
        self.stdout = iter(line + "\n" for line in lines)
        kw["stderr"].write(stderr)

    def wait(self):
        return self.returncode

    def poll(self):
        return self.returncode

    def kill(self):
        pass


def _fake_agy(monkeypatch, behave) -> None:
    real = generator.subprocess.Popen  # subprocess.run (the snapshot's git ls-files) goes through Popen too
    monkeypatch.setattr(
        generator.subprocess, "Popen", lambda cmd, **kw: FakePopen(behave, cmd, **kw) if cmd[0] == "agy" else real(cmd, **kw)
    )


@pytest.fixture
def agy_env(monkeypatch, tmp_path):
    monkeypatch.setenv("GEMINI_API_KEY", "gk-secret")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "ak")
    monkeypatch.setenv("OUTREACH_AGY_HOME", str(tmp_path / "agy-home"))
    monkeypatch.setattr(generator.shutil, "which", lambda name: f"/usr/bin/{name}")
    return tmp_path


def test_agy_runs_the_gemini_pipeline_sandboxed_on_a_copy_of_the_writing_skills(
    writing_repo, agy_env, monkeypatch
) -> None:
    import subprocess
    import sys

    subprocess.run(["git", "init", "-q", str(writing_repo)], check=True)
    subprocess.run(["git", "-C", str(writing_repo), "add", "SKILL.md", "papers"], check=True)
    (writing_repo / "untracked-draft.md").write_text("private")
    seen = {}

    def behave(cmd, kw):
        work = Path(kw["cwd"])
        seen.update(cmd=cmd, env=kw["env"], task=(work / "task.md").read_text(),
                    files=sorted(str(p.relative_to(work)) for p in work.rglob("*") if p.is_file()),
                    style_editor=(work / ".agents/agents/style-editor.md").read_text())
        (work / "work/rewrite.json").write_text('{"twitter_2": "Rewritten."}')
        (work / "work/final.json").write_text('{"twitter_2": "Styled."}')
        events = [_agy_sub("a", "writer"), _agy_sub("a", "writer"), _agy_sub("b", "critic"), _agy_sub("c", "writer"),
                  _agy_sub("d", "style-editor"), "not json", _agy_result("done")]
        return events, 0, ""

    _fake_agy(monkeypatch, behave)
    stages = []
    with generator.progress_to(stages.append):
        out = generator._call_agy("SYSTEM RULES", "USER REQUEST", None)
    assert out == '{"twitter_2": "Styled."}'  # the style editor's file, not the editor's "done"
    assert stages == [
        "Gemini: writing the first draft (1/4)",
        "Gemini: critiquing the draft (2/4)",
        "Gemini: rewriting after the critique (3/4)",
        "Gemini: applying your writing skills (4/4)",
    ]
    cmd = seen["cmd"]
    assert cmd[:2] == ["agy", "-p"] and "--sandbox" in cmd and "--dangerously-skip-permissions" not in cmd
    assert cmd[cmd.index("--agent") + 1] == "outreach-editor"
    # the one shell command headless agy may run: the author's linter; and this run is on the API key
    settings = json.loads(cmd[cmd.index("--settings") + 1])
    assert settings["permissions"]["allow"] == [f"command({sys.executable} tools/lint_drafts.py)"]
    assert settings["modelProvider"] == "gemini"
    assert cmd[cmd.index("--output-format") + 1] == "stream-json"
    assert cmd[cmd.index("--model") + 1] == "gemini-4-hydrogen-high" and cmd[cmd.index("--effort") + 1] == "high"
    assert seen["task"].index("SYSTEM RULES") < seen["task"].index("USER REQUEST")
    agents = {f for f in seen["files"] if f.startswith(".agents/agents/")}
    assert agents == {f".agents/agents/{n}.md" for n in ("outreach-editor", "writer", "critic", "style-editor")}
    assert "tools/lint_drafts.py" in seen["files"] and "tools/style.py" in seen["files"]
    assert f"{sys.executable} tools/lint_drafts.py" in seen["style_editor"] and "{python}" not in seen["style_editor"]
    # tracked skill files only, never the real repo and never untracked personal files
    assert "writing/SKILL.md" in seen["files"] and "writing/untracked-draft.md" not in seen["files"]
    env = seen["env"]
    assert env["GEMINI_API_KEY"] == "gk-secret" and "ANTHROPIC_API_KEY" not in env
    assert env["HOME"] == str(agy_env / "agy-home")


def _sign_in_agy(home: Path) -> None:
    token = home / generator.AGY_TOKEN_FILE
    token.parent.mkdir(parents=True, exist_ok=True)
    token.write_text("{}")


def test_agy_writes_on_the_gemini_subscription_when_signed_in(agy_env, monkeypatch) -> None:
    home = agy_env / "agy-home"
    monkeypatch.setenv("SSH_CONNECTION", "10.0.0.1 1 10.0.0.2 22")
    _sign_in_agy(home)
    saved = home / ".gemini/antigravity-cli/settings.json"
    saved.write_text(json.dumps({"modelProvider": "gemini", "model": "kept"}))  # pinned by older versions
    seen = {}

    def behave(cmd, kw):
        seen.update(cmd=cmd, env=kw["env"])
        return [_agy_result('{"twitter_2": "Hi."}')], 0, ""

    _fake_agy(monkeypatch, behave)
    assert generator._call_agy("s", "u", None) == '{"twitter_2": "Hi."}'
    assert "GEMINI_API_KEY" not in seen["env"] and seen["env"]["HOME"] == str(home)
    assert "SSH_CONNECTION" not in seen["env"]  # so agy reads a desktop keyring sign-in
    assert "--settings" not in seen["cmd"]  # no modelProvider: agy uses the Google sign-in
    assert json.loads(saved.read_text()) == {"model": "kept"}
    monkeypatch.setenv("OUTREACH_LLM_PROVIDER", "agy")
    assert generator.text_model_label() == "Gemini 4 Hydrogen (high effort, via agy, Gemini subscription)"
    monkeypatch.setenv("OUTREACH_AGY_AUTH", "api-key")
    assert generator.text_model_label() == "Gemini 4 Hydrogen (high effort, via agy, Gemini API key)"
    # a keyring sign-in leaves no file: the setting says so
    (home / generator.AGY_TOKEN_FILE).unlink()
    assert generator.agy_auth() == "api-key"
    monkeypatch.setenv("OUTREACH_AGY_AUTH", "subscription")
    assert generator.agy_auth() == "subscription"


def test_agy_switches_to_the_api_key_when_the_subscription_is_unavailable(agy_env, monkeypatch) -> None:
    _sign_in_agy(agy_env / "agy-home")
    runs = []

    def behave(cmd, kw):
        on_key = "GEMINI_API_KEY" in kw["env"]
        runs.append("key" if on_key else "subscription")
        if on_key:
            return [_agy_result('{"twitter_2": "Paid."}')], 0, ""
        return [json.dumps({"event": "result", "result": {"status": "ERROR", "error": "Individual quota reached",
                                                          "finished_reason": "error"}})], 3, ""

    _fake_agy(monkeypatch, behave)
    stages = []
    with generator.progress_to(stages.append):
        assert generator._call_agy("s", "u", None) == '{"twitter_2": "Paid."}'
    assert runs == ["subscription", "key"]
    assert stages == ["Gemini: subscription unavailable, switching to the API key"]
    # with no key, the quota error stands
    monkeypatch.delenv("GEMINI_API_KEY")
    with pytest.raises(generator.LLMError, match="Individual quota"):
        generator._call_agy("s", "u", None)
    # other errors are not about the account and are not retried
    monkeypatch.setenv("GEMINI_API_KEY", "gk-secret")
    runs.clear()
    _fake_agy(monkeypatch, lambda cmd, kw: (runs.append(1) or [_agy_result("x", finished_reason="print_timeout")], 0, ""))
    with pytest.raises(generator.LLMError, match="print_timeout"):
        generator._call_agy("s", "u", None)
    assert runs == [1]


def test_agy_pipeline_falls_back_to_the_last_saved_step(writing_repo, agy_env, monkeypatch) -> None:
    def behave(cmd, kw):
        (Path(kw["cwd"]) / "work/rewrite.json").write_text('{"twitter_2": "Rewritten."}')
        return [_agy_result("I could not finish the style edit.")], 0, ""

    _fake_agy(monkeypatch, behave)
    assert generator._call_agy("s", "u", None) == '{"twitter_2": "Rewritten."}'


def test_agy_pipeline_keeps_the_last_saved_step_when_the_run_dies(writing_repo, agy_env, monkeypatch) -> None:
    error = json.dumps({"event": "result", "result": {"status": "ERROR", "error": "stream idle timeout"}})
    saved = {"draft.json": '{"twitter_2": "First draft."}'}

    def behave(cmd, kw):
        for name, text in saved.items():
            (Path(kw["cwd"]) / "work" / name).write_text(text)
        return [error], 3, ""

    _fake_agy(monkeypatch, behave)
    warnings = []
    with generator.progress_to(lambda stage: None, warn=warnings.append):
        assert generator._call_agy("S", "U", None) == '{"twitter_2": "First draft."}'
    assert warnings[0].startswith(
        "Gemini stopped early (a step failed: Gemini (agy) error: stream idle timeout): these drafts skipped the critique"
    )
    monkeypatch.setattr(generator, "AGY_TIMEOUT_SECONDS", 0)  # agy reports its last retry error at the limit too
    warnings.clear()
    with generator.progress_to(lambda stage: None, warn=warnings.append):
        generator._call_agy("S", "U", None)
    assert warnings[0].startswith("Gemini stopped early (it reached the 0-minute limit)")
    saved.clear()
    with pytest.raises(generator.LLMError, match="stream idle timeout"):
        generator._call_agy("S", "U", None)


def test_agy_without_the_writing_repo_makes_one_plain_call(agy_env, monkeypatch) -> None:
    seen = {}

    def behave(cmd, kw):
        seen["cmd"] = cmd
        return [_agy_result('{"twitter_2": "Hi."}')], 0, ""

    _fake_agy(monkeypatch, behave)
    assert generator._call_agy("s", "u", None) == '{"twitter_2": "Hi."}'
    assert "--agent" not in seen["cmd"] and "Read task.md" in seen["cmd"][2]


def test_agy_errors(agy_env, monkeypatch) -> None:
    monkeypatch.delenv("GEMINI_API_KEY")
    with pytest.raises(generator.LLMError, match="Gemini subscription .*HOME=.* agy.* or GEMINI_API_KEY"):
        generator._call_agy("s", "u", None)
    monkeypatch.setenv("GEMINI_API_KEY", "gk-secret")
    cases = [
        (json.dumps({"event": "result", "result": {"status": "ERROR", "error": "quota for gk-secret",
                                                    "finished_reason": "error"}}), "quota for <GEMINI_API_KEY>"),
        (_agy_result("partial", finished_reason="print_timeout"), "print_timeout"),
        (_agy_result("  "), "no text"),
        ("not json", r"agy failed \(exit 3\): boom <GEMINI_API_KEY>"),
    ]
    for line, message in cases:
        _fake_agy(monkeypatch, lambda cmd, kw, line=line: ([line], 3, "boom gk-secret"))
        with pytest.raises(generator.LLMError, match=message):
            generator._call_agy("s", "u", None)


def test_lint_drafts_helper_lints_with_the_copied_skills(writing_repo, tmp_path) -> None:
    import shutil
    import subprocess
    import sys

    ws = tmp_path / "workspace"
    (ws / "tools").mkdir(parents=True)
    shutil.copyfile(generator.AGY_AGENTS_DIR / "lint_drafts.py", ws / "tools/lint_drafts.py")
    shutil.copyfile(style.__file__, ws / "tools/style.py")
    shutil.copytree(writing_repo, ws / "writing")
    (ws / "chat.json").write_text(json.dumps({"reply": "ok", "drafts": {"twitter_2": "We delve; badly."}}))
    out = subprocess.run([sys.executable, "tools/lint_drafts.py", "chat.json"], cwd=ws, capture_output=True,
                         text=True, env={"PATH": "/usr/bin:/bin", "OUTREACH_STYLE_PATH": "/nonexistent", "PYTHONNOUSERSITE": "1"}).stdout
    assert "twitter_2: 2 problem(s)" in out and "semicolon in prose" in out and "2 problem(s) to fix." in out
    (ws / "clean.json").write_text(json.dumps({"linkedin_1": "Clean."}))
    out = subprocess.run([sys.executable, "tools/lint_drafts.py", "clean.json"], cwd=ws, capture_output=True,
                         text=True).stdout
    assert "linkedin_1: clean" in out and "All drafts are clean." in out


def test_style_repair_is_left_to_the_gemini_pipeline(writing_repo, monkeypatch, cfg) -> None:
    monkeypatch.setenv("OUTREACH_LLM_PROVIDER", "agy")
    monkeypatch.setattr(generator, "_complete", lambda *a, **k: json.dumps({"twitter_2": "Flagged; text."}))
    assert generator.generate_posts("x", [cfg.accounts["twitter_2"]])[0].content == "Flagged; text."


def test_agy_provider_dispatch_and_label(monkeypatch) -> None:
    monkeypatch.setenv("OUTREACH_LLM_PROVIDER", "agy")
    monkeypatch.setenv("OUTREACH_LLM_EFFORT", "max")
    monkeypatch.setattr(generator, "_call_agy", lambda s, u, model, effort, sources=None: f"{model}|{effort}")
    assert generator._complete("s", "u") == "None|max"
    assert generator.text_model_label() == "Gemini 4 Hydrogen (max effort, via agy, not signed in)"
    monkeypatch.setenv("OUTREACH_LLM_MODEL", "gemini-3.8-flash-high")
    monkeypatch.setenv("GEMINI_API_KEY", "gk")
    assert generator.text_model_label() == "gemini-3.8-flash-high (max effort, via agy, Gemini API key)"
    monkeypatch.setenv("OUTREACH_LLM_PROVIDER", "claude-cli")
    monkeypatch.delenv("OUTREACH_LLM_MODEL")
    assert generator.text_model_label() == "Claude opus (claude CLI)"


def test_prompt_names_the_writing_skills(writing_repo, cfg) -> None:
    prompt = generator._build_system_prompt([cfg.accounts["twitter_2"]])
    assert "writing skills from his git/writing repository" in prompt


def test_style_repo_expands_tilde(monkeypatch) -> None:
    monkeypatch.setenv("OUTREACH_STYLE_PATH", "~/git/writing")
    assert style.style_repo() == Path.home() / "git" / "writing"


def test_agy_warns_when_the_pipeline_stops_before_the_style_editor(writing_repo, agy_env, monkeypatch) -> None:
    import subprocess

    subprocess.run(["git", "init", "-q", str(writing_repo)], check=True)
    subprocess.run(["git", "-C", str(writing_repo), "add", "SKILL.md", "papers"], check=True)
    saved = {"draft.json": '{"twitter_2": "First draft."}'}

    def behave(cmd, kw):
        for name, text in saved.items():
            (Path(kw["cwd"]) / "work" / name).write_text(text)
        return [_agy_sub("a", "writer"), _agy_sub("b", "critic"), _agy_result("done")], 0, ""

    _fake_agy(monkeypatch, behave)
    warnings = []
    with generator.progress_to(lambda stage: None, warn=warnings.append):
        assert generator._call_agy("S", "U", None) == '{"twitter_2": "First draft."}'
    assert warnings == [
        "Gemini stopped early (a step did not finish): these drafts skipped the critique and the style editing. "
        "Ask the AI in the chat to review them, or regenerate."
    ]
    saved["rewrite.json"] = '{"twitter_2": "Rewrite."}'
    monkeypatch.setattr(generator, "AGY_TIMEOUT_SECONDS", 0)  # every run "reaches the limit"
    warnings.clear()
    with generator.progress_to(lambda stage: None, warn=warnings.append):
        assert generator._call_agy("S", "U", None) == '{"twitter_2": "Rewrite."}'
    assert warnings[0].startswith("Gemini stopped early (it reached the 0-minute limit): these drafts skipped the style")
    saved["final.json"] = '{"twitter_2": "Final."}'
    warnings.clear()
    with generator.progress_to(lambda stage: None, warn=warnings.append):
        assert generator._call_agy("S", "U", None) == '{"twitter_2": "Final."}'
    assert warnings == []


def test_style_and_lint_drafts_for_galaxy_notification_and_hub_video_embed(writing_repo, tmp_path) -> None:
    import shutil
    import subprocess
    import sys

    from outreach_studio.publishers.galaxy_hub import apply_hub_video_embed

    # 1) Hub article with responsive YouTube nocookie embed (contains CSS semicolons inside style="...") stays clean
    hub = "---\ntitle: This Galactic Life\ntease: Sam and Bam explain agents\ntags: [ai]\n---\n\nWatch Episode 1."
    embedded = apply_hub_video_embed(
        hub,
        video_url="https://youtu.be/dQw4w9WgXcQ",
        title="Episode 1",
        series_url="/this-galactic-life/",
    )
    assert 'src="https://www.youtube-nocookie.com/embed/dQw4w9WgXcQ"' in embedded
    assert style.lint(embedded) == []

    # 2) Notification JSON prose extraction: catches banned words / semicolons inside subject/message, ignores JSON syntax
    bad_notif = json.dumps(
        {
            "source": "galaxy_outreach",
            "variant": "info",
            "expiration_hours": 48,
            "subject": "We delve into agents",
            "message": "Run workflows; inspect full provenance.",
            "action_links": [{"action_name": "Try Agents", "link": "https://galaxyproject.org/agents/"}],
        }
    )
    probs = style.lint(bad_notif)
    assert any("delve" in p for p in probs) and any("semicolon" in p for p in probs)

    clean_notif = json.dumps(
        {
            "source": "galaxy_outreach",
            "variant": "info",
            "expiration_hours": 48,
            "subject": "Verifiable Agentic Science on Public Galaxy",
            "message": "Run auditable AI workflows on UseGalaxy with full dataset provenance.",
            "action_links": [{"action_name": "Explore Galaxy Agents", "link": "https://galaxyproject.org/agents/"}],
        }
    )
    assert style.lint(clean_notif) == []

    # 3) agy lint_drafts.py checks notification length budgets and action_links alongside style rules
    ws = tmp_path / "ws"
    (ws / "tools").mkdir(parents=True)
    shutil.copyfile(generator.AGY_AGENTS_DIR / "lint_drafts.py", ws / "tools/lint_drafts.py")
    shutil.copyfile(style.__file__, ws / "tools/style.py")
    shutil.copytree(writing_repo, ws / "writing")

    over_notif = {
        "galaxy_notification": {
            "subject": "S" * 85,
            "message": "M" * 290,
            "action_links": [],
        }
    }
    (ws / "bad.json").write_text(json.dumps(over_notif))
    out = subprocess.run([sys.executable, "tools/lint_drafts.py", "bad.json"], cwd=ws, capture_output=True, text=True).stdout
    assert "max 80" in out and "max 280" in out and "1-2 action_links" in out

    (ws / "good.json").write_text(json.dumps({"galaxy_notification": clean_notif}))
    out = subprocess.run([sys.executable, "tools/lint_drafts.py", "good.json"], cwd=ws, capture_output=True, text=True).stdout
    assert "galaxy_notification: clean" in out and "All drafts are clean." in out
