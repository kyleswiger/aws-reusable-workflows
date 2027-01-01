"""What the model is given: the issue as trusted people wrote it, and the tools it may use.

Runs in the `implement` job before the model. Writes the step outputs `context`, `marker`, `tools`,
`allowed` and `denied`, and a script that lets the model try its change (implement_try.py).
"""

from __future__ import annotations

import json
import os
import re
import secrets
import shlex
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))  # `python3 -I` leaves it out
import implement_common as common
import implement_try as trial
from implement_common import Api

# An action input travels as one environment variable, which Linux limits to 131072 bytes, and the
# action passes all its inputs once more as JSON. So the limit is on the text as JSON.
MAX_CONTEXT = 100_000

# GitHub hides <!-- ... --> in rendered markdown (an unclosed one hides everything after it), so
# whoever added the label never saw that text.
_HTML_COMMENT = re.compile(r"<!--.*?(?:-->|\Z)", re.DOTALL)

TOOLS = ("Read", "Glob", "Grep", "Edit", "Write", "Bash")
# Besides these, the CLI allows shell commands that it knows only read, such as grep, find and sed -n.
COMMANDS = (
    *(f"git {c}:*" for c in ("status", "diff", "log", "show", "blame", "rev-parse")),
    *(f"{c}:*" for c in ("ls", "cat", "head", "tail", "wc", "mkdir")),
    *("pytest:*", "python -m pytest:*", "npm ci:*", "npm test:*", "npm run:*", "npx tsc:*", "mix:*"),
)


def permission_rules(root: Path) -> tuple[list[str], list[str]]:
    """What the model may do in the repository, and what it may not.

    Every path is absolute ("//" is the root of the file system). A relative rule such as
    Edit(./**) covers the folder that the model's shell is in, and that moves with `cd`.
    """
    top, out = f"/{root}", common.OUT_DIR
    scripts = [f"bash {folder}{out}/verify.sh{flag}" for folder in ("", f"{root}/") for flag in ("", " --base")]
    allowed = [f"Read({top}/**)", "Glob", "Grep", f"Edit({top}/**)"]  # Edit covers the Write tool too
    allowed += [f"Bash({command})" for command in (*COMMANDS, *scripts)]
    denied = ["Read(//proc/**)", *(f"Edit({top}/{path}/**)" for path in (".git", ".github", ".claude"))]
    denied += [f"Edit({top}/{out}/{name})" for name in ("verify.sh", "verify.json")]
    return allowed, denied


def strip_hidden(text: str | None) -> str:
    return common.visible(_HTML_COMMENT.sub("", text or ""))


def build_context(issue: dict[str, Any], comments: list[dict[str, Any]]) -> str:
    body = strip_hidden(issue.get("body")).strip() or "(no body)"
    parts = [
        f"# Issue #{issue['number']}: {strip_hidden(issue['title'])}\n\n"
        f"Opened by {issue['user']['login']} ({issue.get('author_association')}).\n\n{body}\n"
    ]
    parts += [
        f"\n---\n## Comment by {c['user']['login']} ({c['author_association']}), {c['created_at']}"
        f"\n\n{strip_hidden(c.get('body'))}\n"
        for c in comments
        if c.get("author_association") in common.TRUSTED and c.get("user")
    ]
    return cap("".join(parts))


def _size(text: str) -> int:
    return len(json.dumps(text))


def cap(text: str) -> str:
    if _size(text) <= MAX_CONTEXT:
        return text
    low, high = 0, min(len(text), MAX_CONTEXT)
    while low < high:  # the longest beginning that fits
        middle = (low + high + 1) // 2
        low, high = (middle, high) if _size(text[:middle]) <= MAX_CONTEXT else (low, middle - 1)
    print("::warning::The issue and its comments were too long and were cut")
    return text[:low] + "\n\n[TRUNCATED: the issue and its comments were too long; the rest was cut.]\n"


def split_tools(raw: str) -> list[str]:
    """The caller's comma-separated rules. A comma between parentheses belongs to its rule."""
    if re.search(r"[\"'`$\\\r\n]", raw.strip()):
        raise SystemExit("::error::extra-allowed-tools contains a quote, a backslash, $ or a newline")
    return [rule.strip() for rule in re.split(r",(?![^(]*\))", raw) if rule.strip()]


def main(api: Api | None = None) -> int:
    repo = common.env("REPO")
    number = common.issue_number(common.env("ISSUE"))
    api = api or common.github(common.env("GH_TOKEN"))
    if not re.fullmatch(r"[A-Za-z0-9._:/@\[\]-]+", common.env("MODEL")):
        raise SystemExit("::error::model is not a model name")
    common.positive(common.env("MAX_TURNS"), "max-turns")

    # The issue as it was when the label was added, so it cannot be changed after it was read.
    event = json.loads(Path(common.env("GITHUB_EVENT_PATH")).read_text(encoding="utf-8"))
    issue = event.get("issue") or {}
    if issue.get("number") != number:
        issue = api("GET", f"repos/{repo}/issues/{number}")
    comments = api("GET", f"repos/{repo}/issues/{number}/comments?per_page=100", list)
    context = build_context(issue, comments)

    root = Path.cwd().resolve()
    if not re.fullmatch(r"/[A-Za-z0-9._/-]+", str(root)):
        raise SystemExit("::error::the path of the workspace cannot be used in a permission rule")
    out = root / common.OUT_DIR
    out.mkdir()  # fails when the repository has one: it could not be told apart from the report
    settings = {
        "verify": os.environ.get("VERIFY", "").strip(),
        "base": common.env("BASE_SHA"),
        "denied": os.environ.get("DENIED_PATHS", ""),
        "max_lines": common.positive(common.env("MAX_DIFF_LINES"), "max-diff-lines"),
        # This step's, which has not seen claude-code-action. The model's shell has.
        "env": trial.kept(os.environ),
    }
    (out / "verify.json").write_text(json.dumps(settings, indent=2) + "\n", encoding="utf-8")
    script = shlex.quote(str(Path(__file__).resolve().parent / "implement_try.py"))
    (out / "verify.sh").write_text(
        f'exec /usr/bin/python3 -IB {script} try {shlex.quote(str(root))} "$@"\n', encoding="utf-8"
    )

    extra = split_tools(os.environ.get("EXTRA_TOOLS", ""))
    # A rule is no use for a tool the session does not have.
    names = [rule.split("(")[0] for rule in extra]
    tools = dict.fromkeys([*TOOLS, *(name for name in names if not name.startswith("mcp__"))])
    allowed, denied = permission_rules(root)
    common.write_output(
        marker=f"ISSUE-{secrets.token_hex(12)}",
        tools=",".join(tools),
        allowed=",".join([*allowed, *extra]),
        denied=",".join(denied),
    )
    end = f"EOF_{secrets.token_hex(16)}"
    with open(common.env("GITHUB_OUTPUT"), "a", encoding="utf-8") as output:
        output.write(f"context<<{end}\n{context}\n{end}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
