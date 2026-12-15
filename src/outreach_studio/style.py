"""The author's writing style, read live from the `writing` repo so that repo stays the single source of the rules.

`style_guide()` returns the parts of its SKILL.md that apply to outreach text, `lint()` runs its own style linter.
Both re-read the repo on each call, so a `git pull` there takes effect without restarting the dashboard.
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path
from types import ModuleType

import yaml

DEFAULT_STYLE_PATH = str(Path.home() / "git" / "writing")
LINTER_PATH = Path("papers") / "scripts" / "lint_manuscript_style.py"
# SKILL.md sections that apply to outreach. The rest is grant and manuscript production (PDFs, page limits).
_KEEP_SECTIONS = ("HARD RULES", "VOICE", "WORD AND PHRASE BANS", "CLAIM DISCIPLINE")
# Federal-proposal vocabulary sweep: written for text going to a funding agency, not for news and social posts
_DROP_SUBSECTIONS = ("contested terminology",)
# Linter checks sized for manuscripts (cadence over many sentences, opener heuristics): noise on a 3-line post
_SKIP_CHECKS = ("LOW_BURSTINESS_FLAT_CADENCE", "INSUFFICIENT_PUNCHY_SENTENCES", "FORMULAIC_OPENER")

_lock = threading.Lock()
_linter_cache: dict[Path, tuple[float, ModuleType]] = {}


def style_repo() -> Path:
    return Path(os.getenv("OUTREACH_STYLE_PATH") or DEFAULT_STYLE_PATH).expanduser()


def style_guide() -> str:
    """Outreach-relevant sections of the writing repo's SKILL.md, or "" when the repo is missing."""
    try:
        text = (style_repo() / "SKILL.md").read_text(encoding="utf-8")
    except OSError:
        return ""
    text = re.sub(r"\A---\n.*?\n---\n", "", text, flags=re.S)
    sections = [s for s in re.split(r"(?m)^(?=## )", text) if s.startswith("## ")]
    kept = [s for s in sections if any(k in s.splitlines()[0].upper() for k in _KEEP_SECTIONS)]
    if not kept:  # the file was restructured: better all of it than none
        return text.strip()
    out = []
    for section in kept:
        parts = re.split(r"(?m)^(?=### )", section)
        parts = [
            p for p in parts
            if not (p.startswith("### ") and any(d in p.splitlines()[0].lower() for d in _DROP_SUBSECTIONS))
        ]
        out.append(re.sub(r"\n-{3,}\s*\Z", "", "".join(parts).strip()))
    return "\n\n".join(out)


def _linter() -> ModuleType | None:
    path = style_repo() / LINTER_PATH
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return None
    with _lock:
        cached = _linter_cache.get(path)
        if cached and cached[0] == mtime:
            return cached[1]
        spec = importlib.util.spec_from_file_location("nekrut_style_linter", path)
        if spec is None or spec.loader is None:
            return None
        module = importlib.util.module_from_spec(spec)
        try:
            spec.loader.exec_module(module)
        except (Exception, SystemExit):  # someone else's script: a crash there must not take the dashboard down
            return None
        _linter_cache[path] = (mtime, module)
        return module


def to_prose(text: str) -> str:
    """Markdown post, Hub article, or Galaxy notification JSON -> plain sentences for the linter."""
    stripped = text.lstrip()
    if stripped.startswith("{"):
        try:
            obj = json.loads(stripped)
        except ValueError:
            obj = None
        if isinstance(obj, dict):
            nested = obj.get("content") if isinstance(obj.get("content"), dict) else {}
            subj = str(nested.get("subject") if "subject" in nested else obj.get("subject") or "").strip()
            msg = str(nested.get("message") if "message" in nested else obj.get("message") or "").strip()
            if subj or msg:
                parts_list = [f"{subj.rstrip('.')}." for subj in ([subj] if subj else [])]
                if msg:
                    parts_list.append(msg)
                text = "\n\n".join(parts_list)
    if text.startswith("---\n"):
        parts = text.split("---\n", 2)
        if len(parts) == 3:
            try:
                meta = yaml.safe_load(parts[1])
            except yaml.YAMLError:
                meta = None
            lead = [str(meta.get(k)).strip() for k in ("title", "tease") if isinstance(meta, dict) and meta.get(k)]
            text = "".join(f"{s.rstrip('.')}.\n\n" for s in lead) + parts[2]
    text = re.sub(r"```.*?```", " ", text, flags=re.S)
    text = re.sub(r"`[^`\n]*`", " ", text)
    text = re.sub(r"!\[[^\]]*\]\([^)]*\)", " ", text)  # images: alt text is not the author's prose
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", text)
    text = re.sub(r"https?://\S+|\bwww\.\S+", " ", text)
    text = re.sub(r"<[^>]+>|&[a-z]+;|&#\d+;", " ", text)
    text = re.sub(r"(?<!\w)[#@](?=\w)", "", text)
    lines = []
    for line in text.splitlines():
        if line.lstrip().startswith("|"):
            continue  # table rows are not prose (the linter skips LaTeX tables too)
        line = re.sub(r"^\s*(?:#{1,6}\s+|[-*+•]\s+|\d+[.)]\s+|>\s*)", "", line).replace("**", "").replace("__", "")
        line = line.strip()
        if line and not re.search(r"[.!?:]$", line):
            line += "."  # headings and bullets are sentences of their own
        lines.append(line)
    return "\n".join(lines).replace("%", r"\%")  # the linter treats % as a LaTeX comment


def lint(text: str) -> list[str]:
    """Style problems in one draft, per the author's linter. Empty when clean or when the linter is unavailable."""
    module = _linter()
    if module is None or not text.strip():
        return []
    try:
        result = module.lint_text(to_prose(text))
    except (Exception, SystemExit):
        return []
    problems = []
    for v in result.get("violations", []):
        if v.get("type") in _SKIP_CHECKS or (v.get("type") == "SENTENCE_TOO_LONG" and v.get("severity") != "ERROR"):
            continue
        rule = str(v.get("type", "STYLE")).replace("_", " ").lower()
        snippet = " ".join(str(v.get("snippet", "")).replace("\\%", "%").split())[:160]
        problems.append(f"{rule}: “{v.get('match', '')}” in {snippet}")
    return problems


_commit_cache: tuple[float, str, str | None] = (0.0, "", None)


def repo_commit() -> str | None:
    """Short commit of the writing repo (shown on the dashboard), cached for a minute."""
    global _commit_cache
    repo = str(style_repo())
    at, cached_repo, commit = _commit_cache
    if cached_repo == repo and time.time() - at < 60:
        return commit
    try:
        out = subprocess.run(
            ["git", "-C", repo, "rev-parse", "--short", "HEAD"], capture_output=True, text=True, timeout=10
        )
        commit = out.stdout.strip() or None if out.returncode == 0 else None
    except (OSError, subprocess.SubprocessError):
        commit = None
    _commit_cache = (time.time(), repo, commit)
    return commit


def snapshot(dest: Path) -> bool:
    """Copy the writing repo's tracked files to `dest` (for an AI that reads the skills itself). False if missing."""
    repo = style_repo()
    if not (repo / "SKILL.md").is_file():
        return False
    try:
        listed = subprocess.run(["git", "-C", str(repo), "ls-files", "-z"], capture_output=True, timeout=30)
        files = [f for f in listed.stdout.decode("utf-8", "replace").split("\0") if f] if listed.returncode == 0 else []
    except (OSError, subprocess.SubprocessError):
        files = []
    if not files:  # not a git checkout: everything except .git
        files = [str(p.relative_to(repo)) for p in repo.rglob("*") if p.is_file() and ".git" not in p.parts]
    for rel in files:
        src = repo / rel
        if src.is_file() and not src.is_symlink():
            (dest / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, dest / rel)
    return (dest / "SKILL.md").is_file()
