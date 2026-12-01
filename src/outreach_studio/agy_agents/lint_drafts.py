"""Run the author's style linter on a drafts file, for the agy style-editor agent.

Usage: python tools/lint_drafts.py work/rewrite.json
The file holds either {"account_id": "text", ...} or a chat answer {"reply": ..., "drafts": {...}}.
Lints with the copy of the writing repo next to this folder (../writing), never the real one, and with the
copy of outreach_studio/style.py beside this file, so the agent never has a reason to look outside its workspace.
"""

import json
import os
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
os.environ["OUTREACH_STYLE_PATH"] = str(HERE.parent / "writing")
sys.path.insert(0, str(HERE))

import style  # noqa: E402

_LINK_RE = re.compile(r"^(?:https?://\S+|/\S*)$")


def _lint_notification(raw: object) -> list[str]:
    """Validate Galaxy broadcast notification structure & length budgets."""
    if isinstance(raw, dict):
        obj = raw
    else:
        text = str(raw or "").strip()
        if not text:
            return ["notification draft is empty"]
        try:
            obj = json.loads(text)
        except ValueError as exc:
            return [f"notification draft must be valid JSON: {exc}"]
        if not isinstance(obj, dict):
            return ["notification draft must be a JSON object"]

    nested = obj.get("content") if isinstance(obj.get("content"), dict) else {}
    subject = " ".join(str(nested.get("subject") if "subject" in nested else obj.get("subject") or "").split())
    message = str(nested.get("message") if "message" in nested else obj.get("message") or "").strip()
    links = nested.get("action_links") if "action_links" in nested else obj.get("action_links")

    problems: list[str] = []
    if not subject:
        problems.append("notification subject is empty")
    elif len(subject) > 80:
        problems.append(f"notification subject is {len(subject)} chars (max 80)")
    if not message:
        problems.append("notification message is empty")
    elif len(message) > 280:
        problems.append(f"notification message is {len(message)} chars (max 280)")
    if not isinstance(links, list) or not (1 <= len(links) <= 2):
        problems.append("notification must have 1-2 action_links objects")
    else:
        for idx, item in enumerate(links, 1):
            if not isinstance(item, dict):
                problems.append(f"action_links[{idx}] must be an object")
                continue
            label = str(item.get("action_name") or item.get("link_name") or item.get("label") or "").strip()
            url = str(item.get("link") or item.get("url") or "").strip()
            if not label:
                problems.append(f"action_links[{idx}] missing action_name label")
            if not url or not _LINK_RE.match(url):
                problems.append(f"action_links[{idx}] missing valid link URL")
    return problems


def _is_notification_draft(account_id: str, value: object) -> bool:
    if account_id == "galaxy_notification" or "notification" in account_id:
        return True
    if isinstance(value, dict) and ("subject" in value or "content" in value):
        return True
    if isinstance(value, str) and value.lstrip().startswith("{"):
        try:
            parsed = json.loads(value)
        except ValueError:
            return False
        return isinstance(parsed, dict) and ("subject" in parsed or "content" in parsed)
    return False


def main() -> int:
    if len(sys.argv) != 2:
        print(__doc__.strip())
        return 2
    try:
        data = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        print(f"Cannot read {sys.argv[1]} as JSON: {exc}")
        return 2
    drafts = data.get("drafts") if isinstance(data, dict) and isinstance(data.get("drafts"), dict) else data
    if not isinstance(drafts, dict):
        print("Expected a JSON object of account_id -> text")
        return 2
    flagged = 0
    for account_id, raw in drafts.items():
        text = json.dumps(raw, ensure_ascii=False) if isinstance(raw, dict) else str(raw)
        problems = style.lint(text)
        if _is_notification_draft(str(account_id), raw):
            problems = _lint_notification(raw) + problems
        flagged += len(problems)
        print(f"{account_id}: " + ("clean" if not problems else f"{len(problems)} problem(s)"))
        for p in problems:
            print(f"  - {p}")
    print("All drafts are clean." if not flagged else f"{flagged} problem(s) to fix.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
