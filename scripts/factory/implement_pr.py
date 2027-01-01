"""The `open-pr` job of claude-implement.yml: a pull request, or a comment that says why not.

Holds the token that can push, so it runs nothing from the repository or from the patch: the patch
is checked again, turned into a commit without a work tree, and pushed to one new branch.
"""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))  # `python3 -I` leaves it out
import implement_common as common
import implement_patch as patches
from implement_common import Api, CommandError, Git
from implement_patch import Refused, Result

FOOTER = "🤖 Generated with [Claude Code](https://claude.com/claude-code)"
CO_AUTHOR = "Co-Authored-By: Claude <noreply@anthropic.com>"
_BOT = {
    "GIT_AUTHOR_NAME": "github-actions[bot]",
    "GIT_AUTHOR_EMAIL": "41898282+github-actions[bot]@users.noreply.github.com",
    "GIT_COMMITTER_NAME": "github-actions[bot]",
    "GIT_COMMITTER_EMAIL": "41898282+github-actions[bot]@users.noreply.github.com",
}
_TITLE = re.compile(r"(?:feat|fix|chore|docs|refactor|test|perf|build|ci|style)(?:\([\w ./-]{1,30}\))?!?: \S.*")
MAX_TITLE = 100


def make_title(raw: str, issue: int) -> str:
    """Becomes the commit subject too, where GitHub acts on "Closes #1", mentions and [skip ci]."""
    title, before = common.visible(raw), None
    while title != before:  # removing one thing can put the next one together
        before = title
        title = common.CREDENTIAL.sub("", title)
        title = re.sub(r"[@#\[\]<>&]|://|\bGH-(?=\d)", "", title, flags=re.IGNORECASE)
        title = " ".join(title.split())[:MAX_TITLE].rstrip()
    return title if _TITLE.fullmatch(title) else f"chore: implement issue {issue}"


def make_body(issue: int, result: Result, verify: str, run_url: str) -> str:
    rows = [
        f"| {common.cell(criterion, 300)} | {common.cell(proof, 300) or 'none'} | {'yes' if proven else '**no**'} |"
        for criterion, proof, proven in result.acceptance
    ]
    if verify:
        fence = "`" * max(3, 1 + max(map(len, re.findall(r"`+", verify)), default=0))
        checks = f"Passed on a clean runner with no secrets ([run]({run_url})):\n\n{fence}sh\n{verify}\n{fence}"
    else:
        checks = f"No verify command is configured, so nothing ran ([run]({run_url}))."
    unverified = [f"- {common.cell(c, 300)}" for c, _, proven in result.acceptance if not proven]
    unverified += [f"- {common.cell(item, 300)}" for item in result.unverified]
    if not rows:
        unverified.append("- The agent listed no acceptance criteria.")
    if not verify:
        unverified.append("- No command was run on a clean runner.")
    return "\n\n".join(
        [
            f"Closes #{issue}",
            "## Summary",
            "The agent's own words:",
            common.quoted(result.summary, 4000),
            "## Acceptance criteria",
            "As the agent reports them. Only the commands under Verification were run apart from the agent, so a test "
            "that they do not include has not been confirmed.\n\n"
            + "\n".join(["| Criterion | Proof | Verified, says the agent |", "|---|---|---|", *rows]),
            "## Verification",
            checks,
            "## Not verified",
            "\n".join(dict.fromkeys(unverified)) or "Nothing was reported.",
            FOOTER,
        ]
    )


def open_pull_request(
    *,
    api: Api,
    root: Path,
    remote: str,
    token: str,
    repo: str,
    issue: int,
    base: str,
    default_branch: str,
    branch: str,
    patch: bytes,
    result: Result,
    denied: patches.Denied,
    max_lines: int,
    verify: str,
    run_url: str,
) -> str:
    checked = patches.check(root, base, patch, denied, max_lines)
    title = make_title(result.title, issue)
    git = Git(root)
    commit = (
        git.raw(
            ["commit-tree", "-p", base, "-F", "-", checked.tree],
            stdin=f"{title}\n\nImplements issue {issue}.\n\n{CO_AUTHOR}\n".encode(),
            extra_env=_BOT,
        )
        .decode()
        .strip()
    )
    ref = f"refs/heads/{branch}"
    if git.raw(["ls-remote", "--heads", remote, ref], token=token).strip():
        raise CommandError(f"the branch {branch} already exists")
    # One branch, spelled out in full and never forced, so this cannot move another one.
    git.raw(["push", "--quiet", remote, f"{commit}:{ref}"], token=token)
    try:
        pull = api(
            "POST",
            f"repos/{repo}/pulls",
            {
                "title": title,
                "body": make_body(issue, result, verify, run_url),
                "head": branch,
                "base": default_branch,
            },
        )
    except CommandError:
        # Left behind, the branch would make the gate refuse the next attempt.
        git.raw(["push", "--quiet", remote, "--delete", ref], token=token)
        raise
    return pull["html_url"]


def explain(codes: list[str]) -> str:
    """Fixed text for known codes. Anything else came from a job that ran the model."""
    known = [patches.REASONS[code] for code in codes if code in patches.REASONS]
    return "\n".join(f"- {reason}" for reason in known) or "- the result was refused"


def last_words(directory: Path) -> str:
    """The agent's closing message, for when there is no report to quote."""
    try:
        text = patches.read_file(directory / patches.LAST_MESSAGE, patches.MAX_RESULT_BYTES).decode("utf-8", "replace")
    except Refused:
        return ""
    return f"\n\nIts last message:\n\n{common.quoted(text, 3000)}" if text.strip() else ""


def main(api: Api | None = None, pr_api: Api | None = None) -> int:
    repo, run_url = common.env("REPO"), common.env("RUN_URL")
    issue = common.issue_number(common.env("ISSUE"))
    branch = common.branch_name(common.env("BRANCH_PREFIX"), issue)
    verify = os.environ.get("VERIFY", "").strip()
    implemented, verified = common.env("IMPLEMENT_RESULT"), os.environ.get("VERIFY_RESULT", "")
    state = os.environ.get("STATE", "")
    directory = Path(common.env("FACTORY_DIR"))
    token = common.env("GH_TOKEN")
    pr_token = os.environ.get("FACTORY_PR_TOKEN") or token
    api = api or common.github(token)
    pr_api = pr_api or common.github(pr_token)
    run_id = re.sub(r"[^0-9]", "", common.env("RUN_ID"))
    label = os.environ.get("BUILD_LABEL") or common.BUILD_LABEL

    def stop(why: str, code: int = 1) -> int:
        """No pull request. Without the label, adding it again is what starts the next attempt."""
        common.remove_label(api, repo, issue, label)
        if os.path.lexists(directory / patches.PATCH):
            why += (
                "\n\nThe agent's change is kept for 14 days. It was not accepted, so read it before you use it: "
                f"`gh run download {run_id} -R {repo} -n factory-result`, then `git apply {patches.PATCH}`."
            )
        common.comment(
            api, repo, issue, f"No pull request was opened. {why}\n\n[Run]({run_url}). To try again, add the build label again."
        )
        return code

    try:
        if implemented != "success":
            return stop(
                "The agent did not finish: it failed, ran out of turns or time, or was cancelled. If it ran out "
                "of turns, split the issue or raise `max-turns`." + last_words(directory)
            )
        if state == "blocked":
            result = patches.parse_result(patches.read_file(directory / patches.RESULT, patches.MAX_RESULT_BYTES))
            return stop(
                "The agent stopped and needs something. Answer it in the issue text, or fix what it names. In its own "
                "words:\n\n" + common.quoted(result.reason, 3000),
                code=0,
            )
        if state != "ready":
            codes = os.environ.get("CODES", "").split(",")
            words = last_words(directory) if {"no-report", "bad-result"} & set(codes) else ""
            return stop(
                f"The result was refused:\n\n{explain(codes)}\n\nFile names and refused tool calls are in the log of "
                f"the step `Pack the patch and the report`.{words}"
            )
        result = patches.parse_result(patches.read_file(directory / patches.RESULT, patches.MAX_RESULT_BYTES))
        if result.status != "done":
            raise Refused(("bad-result", ""))
        if verified != "success":
            notes = "\n".join(f"- {item}" for item in result.unverified)
            return stop(
                "The change was written, but the `verify` job did not pass. The end of its log names the command that "
                "failed." + (f" The agent had noted:\n\n{common.quoted(notes, 3000)}" if notes else "")
            )

        server = os.environ.get("GITHUB_SERVER_URL") or "https://github.com"
        url = open_pull_request(
            api=pr_api,
            root=Path.cwd(),
            remote=f"{server}/{repo}.git",
            token=pr_token,
            repo=repo,
            issue=issue,
            base=common.env("BASE_SHA"),
            default_branch=common.env("DEFAULT_BRANCH"),
            branch=branch,
            patch=patches.read_patch(directory, common.env("PATCH_SHA256")),
            result=result,
            denied=patches.Denied(os.environ.get("DENIED_PATHS", "")),
            max_lines=common.positive(common.env("MAX_DIFF_LINES"), "max-diff-lines"),
            verify=verify,
            run_url=run_url,
        )
    except Refused as exc:
        print(f"::error::Refused: {exc}")
        return stop(f"The result was refused:\n\n{explain(exc.codes)}")
    except CommandError as exc:
        print(f"::error::{exc}")
        return stop(
            "The change passed, but the branch could not be pushed or the pull request not opened. Check that "
            "`FACTORY_PR_TOKEN` is still valid; without that secret, that the repository allows GitHub Actions to "
            "create pull requests; and that the agent's branch does not exist yet."
        )
    print(f"Opened {url}")
    common.comment(api, repo, issue, f"Opened {url}. It needs a review and a merge by a person.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
