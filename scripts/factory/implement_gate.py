"""The `gate` job of claude-implement.yml: may this issue be built now?

No model runs here. A refusal removes the build label, says why on the issue, and is a green run.
Anything the gate cannot find out fails the run instead: it never lets an issue through by default.
"""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))  # `python3 -I` leaves it out
import implement_common as common
from implement_common import Api, CommandError

_WRITE = frozenset({"admin", "maintain", "write"})
_BLOCKING_LABELS = {
    "needs-grooming": "it is labelled `needs-grooming`, so its spec is not finished. Groom it first",
    "size:L": "it is labelled `size:L`. Work of that size is done in an interactive session, or split into smaller issues",
    "risk:high": "it is labelled `risk:high`. High-risk work is done in an interactive session",
}


def refusal(
    api: Api, repo: str, issue: int, actor: str, prefix: str, max_open: int
) -> str | None:
    """Why this issue must not be built now, in fixed text, or None."""
    try:
        permission = api("GET", f"repos/{repo}/collaborators/{common.quote(actor, safe='')}/permission")
        level = permission.get("permission")
    except CommandError as exc:
        if "HTTP 404" not in str(exc):
            raise
        level = None  # not a collaborator
    if level not in _WRITE:
        return "whoever added the build label does not have write access to this repository"

    # As they are now, not as they were when the label was added: a re-run sees a fixed label.
    found = api("GET", f"repos/{repo}/issues/{issue}")
    if found.get("pull_request"):
        return "it is a pull request"
    if found["state"] != "open":
        return "it is closed"
    labels = {label["name"] for label in found["labels"]}
    for label, reason in _BLOCKING_LABELS.items():
        if label in labels:
            return reason

    branch = common.branch_name(prefix, issue)
    refs = api("GET", f"repos/{repo}/git/matching-refs/heads/{branch}", list)
    if any(ref["ref"] == f"refs/heads/{branch}" for ref in refs):
        return (
            f"the branch `{branch}` already exists. Merge or close its pull request and delete the "
            "branch first"
        )

    # Only this repository's own branches: anybody can name a branch in a fork.
    agent_prs = [
        pr
        for pr in api("GET", f"repos/{repo}/pulls?state=open&per_page=100", list)
        if pr["head"]["ref"].startswith(prefix)
        and ((pr["head"]["repo"] or {}).get("full_name") or "").lower() == repo.lower()
    ]
    if len(agent_prs) >= max_open:
        return (
            f"{len(agent_prs)} agent pull requests are open here and the limit is {max_open}. "
            "Merge or close one first"
        )
    return None


def base_commit(api: Api, repo: str) -> tuple[str, str]:
    """The default branch and its head. Every later job builds on exactly this commit."""
    branch = api("GET", f"repos/{repo}")["default_branch"]
    sha = api("GET", f"repos/{repo}/commits/{common.quote(branch, safe='')}")["sha"]
    if not re.fullmatch(r"[0-9a-f]{40,64}", sha):
        raise CommandError("the default branch has no usable head commit")
    return branch, sha


def main(api: Api | None = None) -> int:
    repo = common.env("REPO")
    issue = common.issue_number(common.env("ISSUE"))
    prefix = common.env("BRANCH_PREFIX")
    branch = common.branch_name(prefix, issue)
    max_open = common.positive(common.env("MAX_OPEN_AGENT_PRS"), "max-open-agent-prs")
    api = api or common.github(common.env("GH_TOKEN"))

    event = json.loads(Path(common.env("GITHUB_EVENT_PATH")).read_text(encoding="utf-8"))
    actor = (event.get("sender") or {}).get("login") or common.env("TRIGGERING_ACTOR")

    if reason := refusal(api, repo, issue, actor, prefix, max_open):
        label = (event.get("label") or {}).get("name") or common.BUILD_LABEL
        common.remove_label(api, repo, issue, label)
        common.comment(
            api,
            repo,
            issue,
            f"Not building this issue: {reason}. To try again, add the build label again.\n\n"
            f"[Run]({os.environ.get('RUN_URL', '')})",
        )
        common.write_output(allowed="false")
        print(f"::notice::Issue {issue} refused: {reason}")
        return 0

    default_branch, sha = base_commit(api, repo)
    if branch == default_branch:
        raise SystemExit("::error::the agent's branch would be the default branch")
    common.write_output(allowed="true", base_sha=sha, default_branch=default_branch, branch=branch)
    print(f"Issue {issue}: building on {default_branch} at {sha}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
