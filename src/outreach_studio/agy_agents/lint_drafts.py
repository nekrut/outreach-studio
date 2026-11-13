"""Run the author's style linter on a drafts file, for the agy style-editor agent.

Usage: python tools/lint_drafts.py work/rewrite.json
The file holds either {"account_id": "text", ...} or a chat answer {"reply": ..., "drafts": {...}}.
Lints with the copy of the writing repo next to this folder (../writing), never the real one, and with the
copy of outreach_studio/style.py beside this file, so the agent never has a reason to look outside its workspace.
"""

import json
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
os.environ["OUTREACH_STYLE_PATH"] = str(HERE.parent / "writing")
sys.path.insert(0, str(HERE))

import style  # noqa: E402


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
    for account_id, text in drafts.items():
        problems = style.lint(str(text))
        flagged += len(problems)
        print(f"{account_id}: " + ("clean" if not problems else f"{len(problems)} problem(s)"))
        for p in problems:
            print(f"  - {p}")
    print("All drafts are clean." if not flagged else f"{flagged} problem(s) to fix.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
