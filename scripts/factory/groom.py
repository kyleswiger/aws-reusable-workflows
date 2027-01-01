"""Everything around the grooming model: its inputs, and all that its output may do.

    python3 -I groom.py prepare --dir DIR   # no model yet: may this run, and what will it read
    python3 -I groom.py check   --dir DIR   # in the model's job, before its files are uploaded
    python3 -I groom.py apply   --dir DIR   # clean runner, write token: the security boundary

Called by .github/workflows/claude-groom.yml; docs/claude-groom.md explains the design. The model
reads untrusted text, runs no commands and leaves files in DIR/out. `apply` treats those files as
hostile, refuses the whole result before touching GitHub, and then makes every change itself.

Settings come from the environment (see `Config`). Standard library only, one file, so that
`python3 -I` runs it with nothing installed. Logs can be public: a refusal names the rule and
never quotes the text.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import secrets
import shutil
import stat
import subprocess
import sys
import unicodedata
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

BRANCH = "docs/roadmap-triage"
PR_TITLE = "docs: roadmap update from feedback"
# The model cannot know the number of an issue that does not exist yet. It writes this.
SECOND = "SECOND_ISSUE"
BOT = "github-actions[bot]"

MAX_CHARS = 20_000  # per file the model writes
MAX_FILES = 10
MAX_ROADMAP_LINES = 12
MAX_TITLE = 200
MAX_QUESTION = 1_000
MAX_QUESTIONS = 10
MAX_SOURCE = 300
MAX_KNOWN_BODY = 600
MAX_ISSUES_LISTED = 500
MAX_BODY_IN = 40_000
MAX_COMMENTS_IN = 60_000
TIMEOUT_SECONDS = 120

# Every label this script can put on an issue: colour, description. A build label (agent:claude,
# agent:host) is a person's decision and must never be in here.
LABELS = {
    "needs-grooming": ("fbca04", "Raw; not buildable yet"),
    "groomed": ("0e8a16", "Meets the Definition of Ready"),
    "size:S": ("c5def5", "One obvious fix"),
    "size:M": ("c5def5", "One behavior, 1-2 files"),
    "size:L": ("c5def5", "3+ files, cross-stack, ambiguous or high risk"),
    "risk:high": ("b60205", "Touches a high-risk area; not for an unattended lane"),
    "feedback": ("d4c5f9", "Came from a user of the product"),
    "duplicate": ("cfd3d7", "This issue already exists"),
    "question": ("d876e3", "Needs an answer, not a change"),
}
SECTIONS = ["Problem", "Acceptance criteria", "Out of scope", "Verification"]

_TRUSTED = frozenset({"OWNER", "MEMBER", "COLLABORATOR"})
_SPEC_KEYS = frozenset({"title", "size", "risk", "body_file", "questions"})
_KEYS = _SPEC_KEYS | {"action", "duplicate_of", "comment_file", "second"}
# For each action: the keys it must have, and the other ones it may have.
_ACTIONS: dict[str, tuple[set[str], set[str]]] = {
    "groom": ({"title", "size", "risk", "body_file"}, {"comment_file", "questions", "second"}),
    "duplicate": ({"duplicate_of", "comment_file"}, {"title", "size", "risk"}),
    "question": ({"comment_file"}, {"title", "size", "risk"}),
    "unsure": ({"questions"}, {"comment_file", "title", "size", "risk"}),
}

_REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
_PATH = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._-]*(?:/[A-Za-z0-9_.][A-Za-z0-9._-]*)*")
_LOGIN = re.compile(r"[A-Za-z0-9_-]{1,100}")
# Who groomed, and which trusted comments it had read. Only believed in a comment by BOT.
_RECEIPT = re.compile(r"\A<!-- factory-groom: ([0-9a-f]{16}) -->")
# How an intake finds the issue it filed: the first lines of the body, each one whole.
_FEEDBACK = re.compile(r"<!-- feedback-id: [A-Za-z0-9_-]{1,64} -->")
_ALERT = re.compile(r"<!-- alert-to-issue: ?[0-9a-f]{8,64} -->")
_SOURCE = re.compile(r"^\*\*Source:\*\*.*$", re.MULTILINE)
_HIDDEN = re.compile(r"<!--.*?(?:-->|\Z)", re.DOTALL)  # GitHub hides all after an unclosed one
# GitHub decodes entities before it looks for mentions, so this is an "@" too. The numbered
# ones are refused altogether.
_AT = re.compile(r"@|&commat;?", re.IGNORECASE)
_SECOND = re.compile(rf"(?<![A-Za-z0-9_]){SECOND}(?![A-Za-z0-9_])")
# Spelled so that a secret scan of this file finds nothing.
_CREDENTIAL = re.compile(
    r"gh[oprsu]_[A-Za-z0-9]|github[_]pat_|A[KS]IA[A-Z0-9]{4}|sk[-]ant-|(?:xox[a-z]|xapp)[-.][A-Za-z0-9]"
    r"|eyJ[A-Za-z0-9_-]{8,}\.eyJ|-----BEGIN"
)
# A link definition renders as nothing, so it can carry text that no reader sees.
_LINK_DEFINITION = re.compile(r"^([ \t>*+-]*)(\[[^\]\n]*[^\]\s][^\]\n]*\]:)", re.MULTILINE)
_FENCE = re.compile(r" {0,3}(`{3,}|~{3,})(.*)")
# What renders as nothing and has no format category: fillers, line separators, variation selectors.
_BLANK = re.compile(
    "[\u034f\u115f\u1160\u17b4\u17b5\u180b-\u180f\u2028\u2029\u2065\u2800\u3164\ufe00-\ufe0f\uffa0"
    "\ufff0-\ufff8\U000e0000-\U000e0fff]"
)
_CHECKBOX = re.compile(r"^\s*[-*+] \[ \] +\S", re.MULTILINE)

# The kinds of line that may be added to the roadmap, and what none of them may contain.
_ROW = re.compile(r"\|.*\|")
_ITEM = re.compile(r"(?:[-*+]|[0-9]{1,3}[.)]) +\S.*")
_CONTINUATION = re.compile(r" {2,}\S.*")
_MARKUP = re.compile(r"[<>]|```|~~~")
_HEADING = re.compile(r"(?:\s|[-*+]\s|[0-9]{1,3}[.)]\s)*#{1,6}(?:\s|\Z)|\s*(?:=+|-+)\s*\Z")

_IDENTITY = [
    *("-c", "user.name=github-actions[bot]"),
    *("-c", "user.email=41898282+github-actions[bot]@users.noreply.github.com"),
]


class CommandError(Exception):
    """`gh` or `git` failed."""


class Refused(Exception):
    """A rule is broken. Nothing has been changed on GitHub."""


# --- commands --------------------------------------------------------------------------------

Runner = Callable[..., str]  # (arguments after `gh` or `git`, stdin="") -> stdout


@dataclass(frozen=True)
class Tools:
    """Injected, so tests need no GitHub. Tokens travel in the environment, never in argv."""

    gh: Runner  # issues, labels, comments: as github-actions[bot], which the receipts rely on
    gh_pr: Runner  # the roadmap pull request
    git: Runner  # local work, no token
    git_remote: Runner  # the push


def _run(program: list[str], args: Sequence[str], stdin: str, env: dict[str, str]) -> str:
    try:
        done = subprocess.run(
            [*program, *args],
            input=stdin.encode(),
            capture_output=True,
            timeout=TIMEOUT_SECONDS,
            check=False,
            env=env,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise CommandError(f"{program[0]}: {type(exc).__name__}") from None
    if done.returncode:
        message = " ".join(done.stderr.decode(errors="replace").split())[:300]
        raise CommandError(f"{program[0]} exit {done.returncode}: {message}")
    return done.stdout.decode(errors="replace")


def gh_runner(token: str) -> Runner:
    def run(args: Sequence[str], stdin: str = "") -> str:
        return _run(["gh"], args, stdin, {**_plain_env(), "GH_TOKEN": token})

    return run


def git_runner(cwd: Path, token: str = "") -> Runner:
    program = ["git", "-C", str(cwd)]
    program += ["-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false"]
    env = {**_plain_env(), "GIT_TERMINAL_PROMPT": "0"}
    if token:
        # git asks `gh`, which reads GH_TOKEN. The empty entry drops helpers configured earlier.
        helper = "credential.https://github.com.helper"
        program += ["-c", f"{helper}=", "-c", f"{helper}=!gh auth git-credential"]
        env["GH_TOKEN"] = token

    def run(args: Sequence[str], stdin: str = "") -> str:
        return _run(program, args, stdin, env)

    return run


def _plain_env() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if k not in ("GH_TOKEN", "FACTORY_PR_TOKEN")}


# --- settings --------------------------------------------------------------------------------


@dataclass(frozen=True)
class Config:
    repo: str
    issue: int
    base: str = "main"  # the default branch
    roadmap: str = ""
    context: str = ""
    starts_checks: bool = False  # the roadmap PR is opened with a token that starts workflows

    def __post_init__(self) -> None:
        if not _REPO.fullmatch(self.repo):
            raise Refused("REPO must be <owner>/<name>")
        if not _PATH.fullmatch(self.base) or ".." in self.base:
            raise Refused("the default branch has an unusual name")
        for path in (self.roadmap, self.context):
            if path and (not _PATH.fullmatch(path) or ".." in path):
                raise Refused("roadmap-path and product-context-path must be plain relative paths")

    @classmethod
    def from_env(cls) -> Config:
        env = os.environ
        if not re.fullmatch(r"[1-9][0-9]{0,8}", env.get("ISSUE", "")):
            raise Refused("issue-number must be a plain number")
        return cls(
            repo=env.get("REPO", ""),
            issue=int(env["ISSUE"]),
            base=env.get("BASE", "main"),
            roadmap=env.get("ROADMAP_PATH", ""),
            context=env.get("PRODUCT_CONTEXT_PATH", ""),
            starts_checks=bool(env.get("FACTORY_PR_TOKEN")),
        )


@dataclass(frozen=True)
class State:
    """What `prepare` saw. A job output, so the model's job cannot change it for `apply`."""

    seen: str  # digest of the trusted comments
    known: tuple[int, ...]  # issues that may be named as the original of a duplicate
    roadmap: str  # digest of the roadmap the model was given, "" without one

    def dump(self) -> str:
        return json.dumps({"seen": self.seen, "known": self.known, "roadmap": self.roadmap})

    @classmethod
    def load(cls, raw: str) -> State:
        try:
            value = json.loads(raw)
            return cls(str(value["seen"]), tuple(map(int, value["known"])), str(value["roadmap"]))
        except (ValueError, KeyError, TypeError):
            raise Refused("the state from the prepare job cannot be read") from None


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:16]


# --- reading GitHub --------------------------------------------------------------------------


def _view(repo: str, issue: int, gh: Runner) -> dict[str, Any]:
    return json.loads(gh(["api", f"repos/{repo}/issues/{issue}"]))


def _comments(repo: str, issue: int, gh: Runner) -> list[dict[str, Any]]:
    path = f"repos/{repo}/issues/{issue}/comments?per_page=100"
    return [c for page in json.loads(gh(["api", "--paginate", "--slurp", path])) for c in page]


def _labels(issue: dict[str, Any]) -> set[str]:
    return {label["name"] for label in issue["labels"]}


def _trusted(comments: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """Comments by people the repository trusts. Bots can be made to repeat what others wrote.

    A repeated alarm is posted with a person's token, but nobody wrote it and it answers nothing.
    """
    return [
        c
        for c in comments
        if c["author_association"] in _TRUSTED
        and (c["user"] or {}).get("type") == "User"
        and not _is_alert(c["body"])
    ]


def _seen(trusted: Iterable[dict[str, Any]]) -> str:
    return _digest(json.dumps([[c["id"], c["body"]] for c in trusted]))


def _last_receipt(comments: Iterable[dict[str, Any]]) -> tuple[str, str] | None:
    """The digest and text of the groomer's own latest comment."""
    for comment in reversed(list(comments)):
        found = _RECEIPT.match(comment["body"] or "")
        if found and (comment["user"] or {}).get("login") == BOT:
            return found[1], _visible(comment["body"])
    return None


def _nothing_to_do(issue: dict[str, Any]) -> str | None:
    if "pull_request" in issue:
        return "it is a pull request"
    return None if issue["state"] == "open" else "the issue is closed"


def _visible(text: str | None) -> str:
    """Without what GitHub hides from a reader."""
    shown = _HIDDEN.sub("", (text or "").replace("\r\n", "\n"))
    return "".join(c for i, c in enumerate(shown) if not _invisible(shown, i)).strip()


def _invisible(text: str, i: int) -> bool:
    """Whether a reader cannot see this character. Inside an emoji, two of them are normal."""
    char = text[i]
    if unicodedata.category(char) != "Cf" and not _BLANK.match(char):
        return False
    before, after = text[max(i - 1, 0) : i], text[i + 1 : i + 2]
    if char == "\ufe0f":
        return not _emoji(before)
    if char == "\u200d":
        return not (_emoji(before) or before == "\ufe0f") or not _emoji(after)
    return True


def _emoji(char: str) -> bool:
    """Roughly: symbols, skin tones, and the characters that keycaps are made of."""
    return bool(char) and (
        unicodedata.category(char) in ("So", "Sm")
        or "\U0001f3fb" <= char <= "\U0001f3ff"
        or char in "#*0123456789\u203c\u2049\u2139\u3030\u303d"
    )


def _markers(body: str | None) -> list[str]:
    """The intake markers that open a body, exactly as they were filed."""
    found: list[str] = []
    for line in (body or "").splitlines():
        if not (_FEEDBACK.fullmatch(line) or _ALERT.fullmatch(line)):
            break
        found.append(line)
    return list(dict.fromkeys(found))


def _is_alert(body: str | None) -> bool:
    return any(_ALERT.fullmatch(marker) for marker in _markers(body))


def may_start(repo: str, event: str, actor: str, gh: Runner) -> bool:
    # A schedule has no sender: it is the repository's own default branch that started it.
    # GITHUB_TOKEN events come from this same repository, and a workflow there is write access.
    if event == "schedule" or actor == BOT:
        return True
    if not _LOGIN.fullmatch(actor):
        return False
    try:
        found = json.loads(gh(["api", f"repos/{repo}/collaborators/{actor}/permission"]))
    except CommandError as exc:
        if "404" in str(exc):
            return False
        raise
    return found.get("permission") in ("admin", "maintain", "write")


# --- prepare ---------------------------------------------------------------------------------


def prepare(
    config: Config, work: Path, *, root: Path, event: str, actor: str, tools: Tools
) -> State | str:
    """Write the model's inputs into `work`, or say why there is nothing for it to do."""
    if not may_start(config.repo, event, actor, tools.gh):
        return "whoever started this has no write access"
    issue = _view(config.repo, config.issue, tools.gh)
    if reason := _nothing_to_do(issue):
        return reason
    comments = _comments(config.repo, config.issue, tools.gh)
    trusted, receipt = _trusted(comments), _last_receipt(comments)
    seen = _seen(trusted)
    # An issue can have been groomed by hand, or before there were receipts.
    groomed = receipt[0] == seen if receipt else not trusted and "groomed" in _labels(issue)
    if groomed:
        return "already groomed, and no trusted comment is new; to groom it again, comment first"
    if config.context and not _is_file(root, config.context):
        raise Refused("product-context-path is not a file in this repository")

    shutil.rmtree(work, ignore_errors=True)
    (work / "in").mkdir(parents=True)
    (work / "out").mkdir()
    roadmap = ""
    if config.roadmap:
        start_branch(config, tools)
        roadmap = _committed_roadmap(config, tools.git)
        # The model edits the one in `out`. Its own checkout never leaves the runner.
        for name in ("in", "out"):
            _write(work / name / "roadmap.md", roadmap)

    fence = f"ISSUE-{secrets.token_hex(12)}"
    _write(work / "in" / "issue.md", _issue_text(issue, trusted, receipt, fence))
    known = _known_issues(config, tools.gh)
    _write(work / "in" / "known-issues.json", json.dumps(known, ensure_ascii=False, indent=1))
    _write(work / "in" / "brief.md", _brief(config, issue, fence))
    return State(seen, tuple(k["number"] for k in known), _digest(roadmap) if roadmap else "")


def _is_file(root: Path, name: str) -> bool:
    path = root / name
    return path.is_file() and path.resolve().is_relative_to(root.resolve())


def _known_issues(config: Config, gh: Runner) -> list[dict[str, Any]]:
    args = ["issue", "list", "--repo", config.repo, "--label", "groomed", "--state", "open"]
    args += ["--limit", str(MAX_ISSUES_LISTED), "--json", "number,title,labels,body"]
    return [
        {
            "number": known["number"],
            "title": known["title"],
            "labels": sorted(_labels(known)),
            "body": _visible(known["body"])[:MAX_KNOWN_BODY],
        }
        for known in json.loads(gh(args))
        if known["number"] != config.issue
    ]


def _issue_text(
    issue: dict[str, Any],
    trusted: Sequence[dict[str, Any]],
    receipt: tuple[str, str] | None,
    fence: str,
) -> str:
    body = _visible(issue["body"]) or "(no body)"
    if len(body) > MAX_BODY_IN:
        body = f"{body[:MAX_BODY_IN]}\n\n[TRUNCATED: the body was longer]"
    # The newest are kept: that is where the answers are.
    kept: list[str] = []
    room = MAX_COMMENTS_IN
    for comment in reversed(trusted):
        text = _visible(comment["body"])
        if len(text) > room:
            break
        room -= len(text)
        kept.append(
            f"## Comment by {comment['user']['login']} ({comment['author_association']}),"
            f" {comment['created_at']}\n\n{text}"
        )
    left_out = len(trusted) - len(kept)
    parts = [f"BEGIN {fence}", f"# Issue #{issue['number']}: {issue['title']}", body]
    if receipt:
        parts.append(f"## Your own last comment\n\n{receipt[1]}")
    if left_out:
        parts.append(f"[TRUNCATED: {left_out} older comments were left out]")
    return "\n\n".join([*parts, *reversed(kept), f"END {fence}"]) + "\n"


def _brief(config: Config, issue: dict[str, Any], fence: str) -> str:
    text = Path(__file__).with_name("groom-prompt.md").read_text(encoding="utf-8")
    shown = {"roadmap": config.roadmap, "context": config.context}
    incident = _is_alert(issue["body"]) or "incident" in _labels(issue)
    shown["incident"] = "yes" if incident else ""
    for name, wanted in shown.items():
        block = re.compile(rf"^\[\[{name}\]\]\n(.*?)^\[\[/{name}\]\]\n", re.DOTALL | re.MULTILINE)
        text = block.sub(lambda m, keep=bool(wanted): m[1] if keep else "", text)
    values = {
        "REPO": config.repo,
        "ISSUE": str(config.issue),
        "FENCE": fence,
        "ROADMAP": config.roadmap,
        "CONTEXT": config.context,
        "FROM_A_USER": "yes" if any(map(_FEEDBACK.fullmatch, _markers(issue["body"]))) else "no",
    }
    return re.sub(r"\{\{([A-Z_]+)\}\}", lambda m: values[m[1]], text)


def _write(path: Path, text: str) -> None:
    path.write_bytes(text.encode("utf-8", errors="replace"))


# --- the model's result ----------------------------------------------------------------------


@dataclass(frozen=True)
class Spec:
    """One issue as it will read."""

    title: str
    size: str
    risk: str
    body: str
    questions: tuple[str, ...]


@dataclass(frozen=True)
class Result:
    """A result that has passed every check that needs no GitHub."""

    action: str
    spec: Spec | None
    second: Spec | None
    duplicate_of: int | None
    comment: str
    questions: tuple[str, ...]


def check(work: Path, *, has_roadmap: bool) -> None:
    """What can be known without GitHub. Artifacts can be public, so this runs before the upload."""
    read_result(work / "out", has_roadmap=has_roadmap)
    if has_roadmap:
        before, after = (_roadmap_file(work / name) for name in ("in", "out"))
        check_roadmap(before, after)


def _roadmap_file(folder: Path) -> str:
    try:
        return (folder / "roadmap.md").read_bytes().decode("utf-8")
    except (OSError, UnicodeDecodeError):
        raise Refused("roadmap.md is gone or not UTF-8") from None


def read_result(out: Path, *, has_roadmap: bool) -> Result:
    texts = _read_all(out)
    try:
        raw = json.loads(texts["result.json"])
    except KeyError:
        raise Refused("there is no result.json") from None
    except (ValueError, RecursionError):  # not only syntax: a number can be too long to read
        raise Refused("result.json is not JSON") from None
    if not isinstance(raw, dict) or "action" not in raw or not raw.keys() <= _KEYS:
        raise Refused("result.json has the wrong keys")
    action = raw["action"]
    if not isinstance(action, str) or action not in _ACTIONS:
        raise Refused("result.json: unknown action")
    if not has_roadmap and "roadmap.md" in texts:
        raise Refused("there is a roadmap.md, but this repository has no roadmap")

    must, may = _ACTIONS[action]
    given = {key for key, value in raw.items() if value not in (None, [])} - {"action"}
    if missing := must - given:
        raise Refused(f"result.json: {action} needs {', '.join(sorted(missing))}")
    if extra := given - must - may:
        raise Refused(f"result.json: {action} cannot have {', '.join(sorted(extra))}")

    duplicate_of = raw.get("duplicate_of")
    if duplicate_of is not None and type(duplicate_of) is not int:
        raise Refused("duplicate_of is not a number")
    second = raw.get("second")
    if second is not None and (
        not isinstance(second, dict)
        or not second.keys() <= _SPEC_KEYS
        or not second.keys() >= _SPEC_KEYS - {"questions"}
    ):
        raise Refused("result.json: second has the wrong keys")
    comment_file = raw.get("comment_file")
    result = Result(
        action=action,
        spec=_spec(raw, texts) if action == "groom" else None,
        second=_spec(second, texts) if second else None,
        duplicate_of=duplicate_of,
        comment="" if comment_file is None else _named(texts, comment_file),
        questions=_questions(raw.get("questions")),
    )
    if result.second and _uses_second(result.second):
        raise Refused(f"the second issue cannot use {SECOND}")
    if not result.second and (
        _SECOND.search(result.comment)
        or any(_SECOND.search(q) for q in result.questions)
        or (result.spec and _uses_second(result.spec))
    ):
        raise Refused(f"{SECOND} is used, but there is no second issue")
    return result


def _uses_second(spec: Spec) -> bool:
    return any(_SECOND.search(text) for text in (spec.title, spec.body, *spec.questions))


def _spec(raw: dict[str, Any], texts: dict[str, str]) -> Spec:
    size, risk = raw["size"], raw["risk"]
    if size not in ("S", "M", "L"):
        raise Refused("size is not S, M or L")
    if risk not in ("low", "high"):
        raise Refused("risk is not low or high")
    title = _line(raw["title"], "title", MAX_TITLE)
    body = check_sections(_named(texts, raw["body_file"]))
    return Spec(title, size, risk, body, _questions(raw.get("questions")))


def _questions(value: object) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, list) or len(value) > MAX_QUESTIONS:
        raise Refused(f"questions is not a list of at most {MAX_QUESTIONS}")
    return tuple(_line(question, "a question", MAX_QUESTION) for question in value)


def _line(value: object, field: str, limit: int) -> str:
    line = " ".join(clean(value, field).split()) if isinstance(value, str) else ""
    if not line or len(line) > limit:
        raise Refused(f"{field} is missing or longer than {limit} characters")
    return line


def _named(texts: dict[str, str], name: object) -> str:
    """The cleaned text of a file named in result.json."""
    if not isinstance(name, str):
        raise Refused("a file name is not a name")
    path = PurePosixPath(name)
    # Both "issue.md" and ".groom/out/issue.md" are natural ways to name the file.
    parts = path.parts[2:] if path.parts[:2] == (".groom", "out") else path.parts
    key = "/".join(parts)
    if path.is_absolute() or ".." in parts or key in ("", "result.json", "roadmap.md"):
        raise Refused("a file name points outside .groom/out or at the wrong file")
    if key not in texts:
        raise Refused("a named file does not exist")
    text = clean(texts[key], "a named file").strip()
    if not text:
        raise Refused("a named file is empty")
    return text


def _read_all(out: Path) -> dict[str, str]:
    """Every file under `out`. They are all looked at: all of them get uploaded."""
    found: dict[str, str] = {}
    if out.is_symlink() or not out.is_dir():
        raise Refused("there is no result directory")
    for folder, folders, files in os.walk(out):
        for name in [*folders, *files]:
            path = Path(folder, name)
            mode = path.lstat().st_mode
            if stat.S_ISDIR(mode):
                continue
            if not stat.S_ISREG(mode):
                raise Refused("the result has something that is not a regular file")
            if len(found) >= MAX_FILES:
                raise Refused(f"the result has more than {MAX_FILES} files")
            key = path.relative_to(out).as_posix()
            # The roadmap is mostly the repository's own; `check_roadmap` limits what is added.
            limit = 50 * MAX_CHARS if key == "roadmap.md" else MAX_CHARS
            found[key] = _read(path, limit)
    return found


def _read(path: Path, limit: int) -> str:
    try:
        if path.stat().st_size > 4 * limit:
            raise Refused(f"a file is longer than {limit} characters")
        text = path.read_bytes().decode("utf-8")
    except UnicodeDecodeError:
        raise Refused("a file is not UTF-8") from None
    except OSError:
        raise Refused("a file cannot be read") from None
    if len(text) > limit:
        raise Refused(f"a file is longer than {limit} characters")
    if limit == MAX_CHARS and _CREDENTIAL.search(text):
        raise Refused("a file contains something shaped like a credential")
    return text


def clean(text: str, field: str) -> str:
    """Text that mentions nobody and hides nothing, or `Refused`."""
    text = text.replace("\r\n", "\n")
    if any(unicodedata.category(c) in ("Cc", "Cs") and c not in "\n\t" for c in text) or any(
        _invisible(text, i) for i in range(len(text))
    ):
        raise Refused(f"{field} contains control or invisible characters")
    cleaned = text
    # Until nothing is left: removing one can put the next one together.
    while (shorter := _AT.sub("", cleaned)) != cleaned:
        cleaned = shorter
    # Invisible on GitHub, and a comment could also pass for a marker of ours.
    cleaned = cleaned.replace("<!--", "&lt;!--")
    cleaned = re.sub(r"<(?=/?(?:details|summary|picture)\b)", "&lt;", cleaned, flags=re.IGNORECASE)
    cleaned = _LINK_DEFINITION.sub(r"\1\\\2", cleaned)
    # "&#64;" is an "@", and "&#" in front of a number we fill in later could become one.
    if "&#" in text or "&#" in cleaned:
        raise Refused(f"{field} contains a numbered character reference")
    # Last, on what would be published: removing characters can put a credential together.
    if _CREDENTIAL.search(cleaned):
        raise Refused(f"{field} contains something shaped like a credential")
    return cleaned


def check_sections(body: str) -> str:
    """The body if it has exactly the four sections, each with something in it."""
    # The model may have copied these; the originals are put back on top.
    own = [
        line
        for line in body.split("\n")
        if not line.startswith(("**Source:**", "&lt;!-- feedback-id:", "&lt;!-- alert-to-issue:"))
    ]
    found: dict[str, list[str]] = {"": []}
    current = fence = ""
    for line in own:
        mark = _FENCE.fullmatch(line)
        if fence:
            if mark and mark[1].startswith(fence) and not mark[2].strip():
                fence = ""
        elif mark and not (mark[1][0] == "`" and "`" in mark[2]):
            fence = mark[1]
        elif re.match(r" {0,3}#{1,2}(?:\s|\Z)", line):
            current = line.strip().removeprefix("## ").strip()
            if current in found:
                raise Refused("the body has a section twice")
            found[current] = []
            continue
        found[current].append(line)
    if fence:
        raise Refused("the body has a code fence that is not closed")
    text = {name: "\n".join(lines).strip() for name, lines in found.items()}
    if text.pop(""):
        raise Refused("the body has text before its first section")
    if list(text) != SECTIONS:
        raise Refused(f"the sections of the body are not: {', '.join(SECTIONS)}")
    if empty := [name for name in SECTIONS if not text[name]]:
        raise Refused(f"the body has an empty section: {', '.join(empty)}")
    if not _CHECKBOX.search(text["Acceptance criteria"]):
        raise Refused("the acceptance criteria have no checkbox")
    return "\n".join(own).strip()


# --- the roadmap -----------------------------------------------------------------------------


def start_branch(config: Config, tools: Tools) -> tuple[bool, int | None]:
    """Check out the rolling branch, up to date with the default branch.

    Returns whether a leftover branch is in the way, and the open pull request. Without an open
    pull request the branch is a leftover: its rows were turned down, or the pull request was
    never opened. Then the work starts over, so rows a person rejected do not come back.
    """
    git = tools.git
    base, remote = f"refs/remotes/origin/{config.base}", f"refs/remotes/origin/{BRANCH}"
    exists = bool(git(["for-each-ref", "--format=%(refname)", remote]).strip())
    pr = _open_pr(config, tools.gh_pr)
    if exists and pr is not None:
        git(["switch", "-q", "--no-track", "-C", BRANCH, remote])
        try:
            git([*_IDENTITY, "merge", "-q", "--no-edit", base])
        except CommandError:
            raise Refused(
                f"{BRANCH} does not merge cleanly with {config.base}. Merge or close the roadmap"
                " pull request (and delete its branch), then groom this issue again"
            ) from None
    else:
        git(["switch", "-q", "--no-track", "-C", BRANCH, base])
    if _ahead(config, git) - {config.roadmap}:
        raise Refused(f"{BRANCH} changes files other than the roadmap")
    return exists and pr is None, pr


def _ahead(config: Config, git: Runner) -> set[str]:
    """The files in which the branch differs from the default branch."""
    base = f"refs/remotes/origin/{config.base}"
    return set(git(["diff", "--no-ext-diff", "--name-only", "-z", base, "HEAD"]).split("\0")) - {""}


def _committed_roadmap(config: Config, git: Runner) -> str:
    if not git(["ls-tree", "HEAD", "--", config.roadmap]).startswith(("100644 ", "100755 ")):
        raise Refused(f"roadmap-path is not a file on {config.base}")
    text = git(["show", f"HEAD:{config.roadmap}"])
    if "\ufffd" in text:
        raise Refused("the roadmap is not UTF-8")
    return text


def check_roadmap(before: str, after: str) -> str:
    """`after` with its added lines cleaned, or `Refused`.

    Every line of `before` must still be there, in order. What is added must be a table row or
    a list item, in a place where it does not change how the lines around it are rendered.
    """
    kept = before.split("\n")
    lines: list[str] = []
    added: list[int] = []
    for line in after.split("\n"):
        position = len(lines) - len(added)
        if position < len(kept) and line == kept[position]:
            lines.append(line)
            continue
        if _MARKUP.search(line):
            raise Refused("roadmap: an added line contains HTML or a code fence")
        added.append(len(lines))
        lines.append(clean(line, "roadmap"))
    if len(lines) - len(added) < len(kept):
        raise Refused("roadmap: an existing line was removed, changed or moved")
    if len(added) > MAX_ROADMAP_LINES:
        raise Refused(f"roadmap: more than {MAX_ROADMAP_LINES} lines were added")
    if sum(len(lines[i]) for i in added) > MAX_CHARS:
        raise Refused(f"roadmap: it grew by more than {MAX_CHARS} characters")
    for i in added:
        _check_added_line(lines, i, added)
    return "\n".join(lines)


def _check_added_line(lines: list[str], i: int, added: list[int]) -> None:
    line = lines[i]
    above = lines[i - 1] if i else ""
    below = lines[i + 1] if i + 1 < len(lines) else ""
    if _MARKUP.search(line) or _HEADING.match(line):  # again: `clean` removes characters
        raise Refused("roadmap: an added line contains a heading or a code fence")
    if _ROW.fullmatch(line):
        # Below a header and its separator, which are the first two lines of any table.
        if i < 2 or not (above.startswith("|") and lines[i - 2].startswith("|")):
            raise Refused("roadmap: a row was added outside the body of a table")
        return
    item, more = _ITEM.fullmatch(line), _CONTINUATION.fullmatch(line)
    if not item and not more:
        raise Refused("roadmap: an added line is not a table row or a list item")
    in_list = _ITEM.fullmatch(above) or _CONTINUATION.fullmatch(above)
    if not in_list and (more or above):
        raise Refused("roadmap: a list line was added outside a list")
    if below and not _ITEM.fullmatch(below) and i + 1 not in added:
        raise Refused("roadmap: a list line was added in the middle of something else")


def _open_pr(config: Config, gh: Runner) -> int | None:
    args = ["pr", "list", "--repo", config.repo, "--head", BRANCH, "--base", config.base]
    args += ["--state", "open", "--json", "number,isCrossRepository"]
    # --head also matches a branch of that name in anybody's fork.
    ours = [pr["number"] for pr in json.loads(gh(args)) if not pr["isCrossRepository"]]
    return ours[0] if ours else None


def _push_roadmap(config: Config, issues: str, *, leftover: bool, tools: Tools) -> None:
    message = f"docs: roadmap update for {issues}"
    tools.git(["add", "--", config.roadmap])
    tools.git([*_IDENTITY, "commit", "-q", "-m", message, "--", config.roadmap])
    # The address comes from the event, not from the checkout's config. Never forced.
    url, ref = f"https://github.com/{config.repo}.git", f"refs/heads/{BRANCH}"
    if leftover and tools.git_remote(["ls-remote", "--heads", url, ref]).strip():
        tools.git_remote(["push", "-q", url, "--delete", ref])
    tools.git_remote(["push", "-q", url, f"HEAD:{ref}"])


def _open_roadmap_pr(config: Config, issues: str, gh: Runner) -> None:
    body = (
        f"Adds groomed issues to `{config.roadmap}`, starting with {issues}. Later issues are"
        " added while this pull request is open; each one leaves a comment."
    )
    if not config.starts_checks:
        body += (
            "\n\nGitHub starts no checks for a pull request opened with the workflow's own token."
            " Close and reopen this one when you are ready to merge it."
        )
    args = ["pr", "create", "--repo", config.repo, "--base", config.base, "--head", BRANCH]
    gh([*args, "--title", PR_TITLE, "--body-file", "-"], stdin=body)


# --- apply -----------------------------------------------------------------------------------


def apply(config: Config, state: State, work: Path, *, root: Path, tools: Tools) -> str:
    """Check everything, then change GitHub. Returns what happened, for the log."""
    gh = tools.gh
    # Read again rather than taken from `prepare`: it is what the edit below replaces.
    original = _view(config.repo, config.issue, gh)
    if reason := _nothing_to_do(original):
        return f"nothing to do: {reason}"
    receipt = _last_receipt(_comments(config.repo, config.issue, gh))
    if receipt and receipt[0] == state.seen:
        return "nothing to do: this result has been applied"

    result = read_result(work / "out", has_roadmap=bool(config.roadmap))
    _check_duplicate(config, state, result, gh)
    leftover, pr, roadmap = False, None, None
    if config.roadmap:
        leftover, pr = start_branch(config, tools)
        roadmap = _new_roadmap(config, state, result, work, tools.git)

    # From here on GitHub changes. The issue's labels come almost last, so that a failure on the
    # way leaves `needs-grooming` on and the job red instead of a half-done "groomed". The
    # receipt is the very last thing: without it, the same run can simply be tried again.
    have, top = _labels(original), _top(original["body"] or "")
    _ensure_labels(config.repo, _wanted_labels(result, have), gh)
    second = _create_second(config, result.second, original, gh)

    def final(text: str) -> str:
        return _SECOND.sub(str(second), text) if second else text

    issues = " and ".join(f"#{n}" for n in (config.issue, second) if n)
    if roadmap is not None:
        (root / config.roadmap).write_bytes(final(roadmap).encode())
        _push_roadmap(config, issues, leftover=leftover, tools=tools)
    elif config.roadmap:
        print("::notice::the model did not change the roadmap")
    # Not only after a push: rows on the branch without a pull request would never be seen.
    if config.roadmap and pr is None and _ahead(config, tools.git):
        _open_roadmap_pr(config, issues, tools.gh_pr)
    elif pr is not None and roadmap is not None:
        args = ["pr", "comment", str(pr), "--repo", config.repo, "--body-file", "-"]
        tools.gh_pr(args, stdin=f"Added {issues}.")

    parts = [final(result.comment)]
    if result.spec:
        spec = _effective(result.spec, have)
        body = _body(top, final(spec.body), spec, [final(q) for q in spec.questions])
        # An alarm finds its open issue by the marker or, failing that, by the title.
        title = "" if _is_alert(original["body"]) else final(spec.title)
        _edit(config, have, spec_labels(spec), gh, title=title, body=body)
        parts.append(_verdict(spec))
        if second:
            parts.insert(0, f"Split in two. The other part is #{second}.")
    elif result.action != "unsure":
        _edit(config, have, {result.action}, gh)
    if result.duplicate_of is not None:
        args = ["issue", "close", str(config.issue), "--repo", config.repo]
        gh([*args, "--reason", "not planned"])
        _comment(config.repo, result.duplicate_of, f"#{config.issue} asks for this too.", gh)
        parts.insert(0, f"Already covered by #{result.duplicate_of}.")
    if result.questions:
        parts.append(_ask([final(q) for q in result.questions]))
    _comment(config.repo, config.issue, _with_receipt(state.seen, parts), gh)
    if result.questions:
        return f"{result.action}: waiting for {len(result.questions)} answers"
    return result.action


def _check_duplicate(config: Config, state: State, result: Result, gh: Runner) -> None:
    number = result.duplicate_of
    if number is None:
        return
    if number == config.issue or number not in state.known:
        raise Refused("duplicate_of is not in known-issues.json")
    other = _view(config.repo, number, gh)
    if _nothing_to_do(other) or "groomed" not in _labels(other):
        raise Refused("duplicate_of is no longer an open, groomed issue")


def _new_roadmap(
    config: Config, state: State, result: Result, work: Path, git: Runner
) -> str | None:
    """The roadmap as it should be committed, or None if the model left it alone."""
    before = _committed_roadmap(config, git)
    if _digest(before) != state.roadmap:
        raise Refused("the roadmap changed while the model was working; groom again")
    after = check_roadmap(before, _roadmap_file(work / "out"))
    if after == before:
        return None
    if result.action == "unsure":
        raise Refused("unsure must leave the roadmap alone")
    if result.second is None and _SECOND.search(after):
        raise Refused(f"{SECOND} is used, but there is no second issue")
    return after


def _effective(spec: Spec, have: set[str]) -> Spec:
    """High risk is size L by definition, and only a person takes `risk:high` off an issue."""
    if spec.risk == "high" or "risk:high" in have:
        return Spec(spec.title, "L", "high", spec.body, spec.questions)
    return spec


def spec_labels(spec: Spec) -> set[str]:
    if spec.questions:
        return {"needs-grooming"}
    spec = _effective(spec, set())
    return {"groomed", f"size:{spec.size}"} | ({"risk:high"} if spec.risk == "high" else set())


def _wanted_labels(result: Result, have: set[str]) -> set[str]:
    wanted: set[str] = set()
    for spec in (result.spec and _effective(result.spec, have), result.second):
        wanted |= spec_labels(spec) if spec else set()
    if result.action in ("duplicate", "question"):
        wanted.add(result.action)
    return wanted


def _ensure_labels(repo: str, wanted: set[str], gh: Runner) -> None:
    """Create what is missing. A label that exists keeps its colour and description."""
    if not wanted:
        return
    listed = gh(["label", "list", "--repo", repo, "--limit", "1000", "--json", "name"])
    have = {label["name"].lower() for label in json.loads(listed)}
    for name in sorted(wanted):
        if name.lower() in have:
            continue
        color, description = LABELS[name]
        args = ["label", "create", name, "--repo", repo, "--color", color]
        try:
            gh([*args, "--description", description])
        except CommandError as exc:
            if "already exists" not in str(exc):  # another run was faster
                raise


def _edit(
    config: Config, have: set[str], labels: set[str], gh: Runner, *, title: str = "", body: str = ""
) -> None:
    """Replace the labels this script owns, and the title and body of a spec."""
    _only_ours(labels)
    stale = {"needs-grooming", "groomed", "size:S", "size:M", "size:L"} & have - labels
    args = ["issue", "edit", str(config.issue), "--repo", config.repo]
    if title:
        args += ["--title", title]
    if body:
        args += ["--body-file", "-"]
    args += _each("--add-label", labels - have) + _each("--remove-label", stale)
    gh(args, stdin=body)


def _create_second(
    config: Config, spec: Spec | None, original: dict[str, Any], gh: Runner
) -> int | None:
    if spec is None:
        return None
    spec = _effective(spec, set())
    labels = spec_labels(spec) | ({"feedback"} & _labels(original))
    # An alarm belongs to one issue: the one it opened.
    top = "" if _is_alert(original["body"]) else _top(original["body"] or "")
    _only_ours(labels)
    args = ["issue", "create", "--repo", config.repo, "--title", spec.title, "--body-file", "-"]
    printed = gh(
        [*args, *_each("--label", labels)], stdin=_body(top, spec.body, spec, spec.questions)
    )
    match = re.search(r"/issues/([0-9]+)\s*\Z", printed)
    if match is None:
        raise CommandError("gh did not print an issue URL")
    number = int(match[1])
    if spec.questions:
        _comment(config.repo, number, _with_receipt(_seen([]), [_ask(spec.questions)]), gh)
    return number


def _only_ours(labels: set[str]) -> None:
    if not labels <= LABELS.keys():
        raise Refused("a label outside the fixed list")


def _each(flag: str, values: Iterable[str]) -> list[str]:
    return [arg for value in sorted(values) for arg in (flag, value)]


def _comment(repo: str, issue: int, text: str, gh: Runner) -> None:
    gh(["issue", "comment", str(issue), "--repo", repo, "--body-file", "-"], stdin=text)


def _top(original: str) -> str:
    """The intake markers and Source line of the issue as it was filed, if it has them."""
    lines = _markers(original)
    if source := _SOURCE.search(original):
        lines.append(_AT.sub("", source[0].strip()[:MAX_SOURCE]).replace("<!--", ""))
    return "\n".join(lines)


def _body(top: str, sections: str, spec: Spec, questions: Sequence[str]) -> str:
    decisions = _numbered(questions) if questions else "None"
    tail = f"**Size:** {spec.size}   **Risk:** {spec.risk}\n\n## Owner decisions\n{decisions}"
    return f"{top}\n\n{sections}\n\n{tail}".strip()


def _numbered(questions: Sequence[str]) -> str:
    return "\n".join(f"{n}. {question}" for n, question in enumerate(questions, 1))


def _ask(questions: Sequence[str]) -> str:
    return (
        "This needs an answer before it can be built:\n\n"
        f"{_numbered(questions)}\n\n"
        "Reply in one comment, by number. Then groom it again: run the workflow with this issue's"
        " number, or take `needs-grooming` off and put it back on."
    )


def _verdict(spec: Spec) -> str:
    if spec.questions:
        return ""  # the questions say it
    verdict = f"Groomed: size {spec.size}, risk {spec.risk}."
    if spec.size == "L":
        return f"{verdict} That is work for an interactive session, not for an unattended lane."
    return f"{verdict} Nothing is built until a person adds a build label."


def _with_receipt(seen: str, parts: Iterable[str]) -> str:
    return "\n\n".join([f"<!-- factory-groom: {seen} -->", *(part for part in parts if part)])


# --- the command line ------------------------------------------------------------------------


def default_tools(root: Path) -> Tools:
    token = os.environ.get("GH_TOKEN", "")
    pr_token = os.environ.get("FACTORY_PR_TOKEN") or token
    return Tools(
        gh=gh_runner(token),
        gh_pr=gh_runner(pr_token),
        git=git_runner(root),
        git_remote=git_runner(root, pr_token),
    )


def main(argv: list[str] | None = None, *, tools: Tools | None = None) -> int:
    parser = argparse.ArgumentParser(prog="groom.py")
    parser.add_argument("command", choices=["prepare", "check", "apply"])
    parser.add_argument("--dir", required=True, type=Path)
    args = parser.parse_args(argv)
    root = Path.cwd()
    tools = tools or default_tools(root)
    try:
        if args.command == "check":
            check(args.dir, has_roadmap=bool(os.environ.get("ROADMAP_PATH")))
            print("the result has the right shape")
            return 0
        config = Config.from_env()
        if args.command == "apply":
            state = State.load(os.environ.get("STATE", ""))
            print(apply(config, state, args.dir, root=root, tools=tools))
            return 0
        actor, event = os.environ.get("ACTOR", ""), os.environ.get("EVENT", "")
        prepared = prepare(config, args.dir, root=root, event=event, actor=actor, tools=tools)
    except Refused as exc:
        print(f"::error::refused: {exc}")
        return 1
    except CommandError as exc:
        print(f"::error::{exc}")
        return 1
    except Exception as exc:  # noqa: BLE001
        # Whatever else the files can provoke is a failure too. Its message could quote them.
        print(f"::error::unexpected {type(exc).__name__}")
        return 1
    skip = isinstance(prepared, str)
    print(f"::notice::skipped: {prepared}" if skip else "prepared")
    if output := os.environ.get("GITHUB_OUTPUT"):
        with Path(output).open("a", encoding="utf-8") as out:
            out.write(f"skip={'true' if skip else 'false'}\n")
            if isinstance(prepared, State):
                out.write(f"state={prepared.dump()}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
