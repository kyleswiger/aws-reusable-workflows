"""Shared by the scripts of claude-implement.yml. Standard library only.

Everything the model produced (the patch, the PR title and text) is hostile input here:
docs/claude-implement.md has the security model.
"""

from __future__ import annotations

import base64
import json
import os
import re
import subprocess
import unicodedata
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any
from urllib.parse import quote

BUILD_LABEL = "agent:claude"
TRUSTED = frozenset({"OWNER", "MEMBER", "COLLABORATOR"})
# What the model writes its report to. Never part of a patch.
OUT_DIR = ".factory-out"

COMMAND_TIMEOUT_SECONDS = 180

# Api(method, path, payload) -> decoded JSON. Injected, so tests need no GitHub.
Api = Callable[..., Any]


class CommandError(Exception):
    """A git or gh command failed. The message names the command, never an argument's value."""


def env(name: str) -> str:
    value = os.environ.get(name, "")
    if not value:
        raise SystemExit(f"::error::{name} is not set")
    return value


def write_output(**values: object) -> None:
    """Single-line step outputs."""
    with open(env("GITHUB_OUTPUT"), "a", encoding="utf-8") as out:
        for key, value in values.items():
            text = str(value)
            if "\n" in text or "\r" in text:
                raise ValueError(f"output {key} has more than one line")
            out.write(f"{key}={text}\n")


# --- GitHub ----------------------------------------------------------------------------------


def github(token: str) -> Api:
    """`gh api` as a function. The token and the payload travel by environment and stdin."""

    def call(method: str, path: str, payload: object = None) -> Any:
        args = ["gh", "api", "--method", method, path]
        # A list comes back as one array per page.
        pages = method == "GET" and payload is list
        if pages:
            args += ["--paginate", "--slurp"]
        elif payload is not None:
            args += ["--input", "-"]
        try:
            done = subprocess.run(
                args,
                input=None if pages or payload is None else json.dumps(payload),
                stdin=subprocess.DEVNULL if pages or payload is None else None,
                capture_output=True,
                encoding="utf-8",
                timeout=COMMAND_TIMEOUT_SECONDS,
                check=False,
                env={**os.environ, "GH_TOKEN": token, "GH_PROMPT_DISABLED": "1"},
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise CommandError(f"gh {method}: {type(exc).__name__}") from None
        if done.returncode:
            status = re.search(r"HTTP (\d{3})", done.stderr)
            raise CommandError(f"gh {method} failed: HTTP {status[1] if status else 'unknown'}")
        try:
            found = json.loads(done.stdout) if done.stdout.strip() else None
        except ValueError:
            raise CommandError(f"gh {method}: the answer is not JSON") from None
        return [item for page in found for item in page] if pages else found

    return call


def remove_label(api: Api, repo: str, issue: int, label: str) -> None:
    try:
        api("DELETE", f"repos/{repo}/issues/{issue}/labels/{quote(label, safe='')}")
    except CommandError as exc:
        if "HTTP 404" not in str(exc):  # 404: somebody removed it already
            raise


def comment(api: Api, repo: str, issue: int, body: str) -> None:
    api("POST", f"repos/{repo}/issues/{issue}/comments", {"body": body})


def issue_number(raw: str) -> int:
    if not re.fullmatch(r"[1-9][0-9]{0,9}", raw):
        raise SystemExit("::error::issue-number is not a positive whole number")
    return int(raw)


def positive(raw: str, name: str) -> int:
    if not re.fullmatch(r"[1-9][0-9]{0,6}", raw):
        raise SystemExit(f"::error::{name} is not a positive whole number")
    return int(raw)


def branch_name(prefix: str, issue: int) -> str:
    branch = f"{prefix}{issue}"
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,99}", prefix) or re.search(
        r"\.\.|//|/\.|\.lock(/|$)|\./", branch
    ):
        raise SystemExit("::error::branch-prefix is not usable in a branch name")
    return branch


# --- git -------------------------------------------------------------------------------------

# A hook or a monitor planted in .git must not run.
_GIT = ["git", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false"]


class Git:
    """git in one repository, with nobody's configuration and no token unless one is passed."""

    def __init__(self, root: Path, index: Path | None = None, objects: Path | None = None) -> None:
        self.root = root
        self.index = index
        self.objects = objects  # where new objects go; the repository is only read then

    def _env(self, token: str | None, extra: dict[str, str] | None) -> dict[str, str]:
        drop = {"GH_TOKEN", "GITHUB_TOKEN", "FACTORY_PR_TOKEN"}
        kept = {k: v for k, v in os.environ.items() if k not in drop and not k.startswith("GIT_")}
        kept |= {
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_ATTR_NOSYSTEM": "1",
        }
        if self.index:
            kept["GIT_INDEX_FILE"] = str(self.index)
        if self.objects:
            kept["GIT_OBJECT_DIRECTORY"] = str(self.objects)
            kept["GIT_ALTERNATE_OBJECT_DIRECTORIES"] = str(self.root.resolve() / ".git" / "objects")
        if token:
            # For this one command, and not in its arguments or in .git/config.
            server = os.environ.get("GITHUB_SERVER_URL") or "https://github.com"
            basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
            kept |= {
                "GIT_CONFIG_COUNT": "1",
                "GIT_CONFIG_KEY_0": f"http.{server}/.extraheader",
                "GIT_CONFIG_VALUE_0": f"AUTHORIZATION: basic {basic}",
            }
        return kept | (extra or {})

    def raw(
        self,
        args: Sequence[str],
        *,
        stdin: bytes = b"",
        token: str | None = None,
        extra_env: dict[str, str] | None = None,
    ) -> bytes:
        try:
            done = subprocess.run(
                [*_GIT, *args],
                input=stdin,
                capture_output=True,
                timeout=COMMAND_TIMEOUT_SECONDS,
                check=False,
                cwd=self.root,
                env=self._env(token, extra_env),
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise CommandError(f"git {args[0]}: {type(exc).__name__}") from None
        if done.returncode:
            # git repeats file names in its errors, and those come from the model.
            raise CommandError(f"git {args[0]} failed: exit {done.returncode}")
        return done.stdout

    def __call__(self, *args: str) -> str:
        return self.raw(args).decode("utf-8", "strict").strip()


# --- text ------------------------------------------------------------------------------------

# Written so that a secret scan of this file finds nothing. A GitHub token may hold a whole JWT.
CREDENTIAL = re.compile(
    r"gh[oprsu]_[A-Za-z0-9_.-]{20,}|github_p" + r"at_[A-Za-z0-9_]{20,}|(?:AK|AS)" + r"IA[A-Z0-9]{16,}"
    r"|sk-a" + r"nt-[A-Za-z0-9_-]{16,}|(?:xox[a-z]|xapp)-[A-Za-z0-9-]{10,}|-----BEGIN [A-Z ]*PRIVATE KEY"
)

# Shown as nothing or as blank, but not in one of the categories below: Unicode's "default ignorable"
# characters, variation selectors among them, and the empty braille cell.
_IGNORABLE = re.compile(
    "[\u034f\u115f\u1160\u17b4\u17b5\u180b-\u180f\u2800\u3164\ufe00-\ufe0f\uffa0\U000e0000-\U000e0fff]"
)
_EMOJI = "\u2190-\u21ff\u2300-\u23ff\u2600-\u27bf\u2b00-\u2bff\U0001f000-\U0001faff"
# In their place in an emoji these hide nothing: the joiner between two, and one selector after a
# character that has an emoji form.
_IN_EMOJI = re.compile(
    f"(?<=[{_EMOJI}])\u200d(?=[{_EMOJI}])|(?<=[{_EMOJI}]\ufe0f)\u200d(?=[{_EMOJI}])"
    f"|(?<=[{_EMOJI}0-9#*\u00a9\u00ae\u203c\u2049\u2122\u2139\u3030\u303d\u3297\u3299])[\ufe0e\ufe0f]"
)


def is_hidden(char: str) -> bool:
    """Characters that a reader of a diff cannot see, or that reorder what they do see."""
    if char in "\n\t":
        return False
    return unicodedata.category(char) in ("Cc", "Cf", "Cs", "Zl", "Zp") or bool(_IGNORABLE.match(char))


def has_hidden(line: str) -> bool:
    """For one line without its newline. A carriage return may only end it."""
    return any(map(is_hidden, _IN_EMOJI.sub("", line.removesuffix("\r"))))


def visible(text: str) -> str:
    """The text without its hidden characters."""
    text = text.replace("\r\n", "\n")
    fine = {match.start() for match in _IN_EMOJI.finditer(text)}
    return "".join(c for i, c in enumerate(text) if i in fine or not is_hidden(c))


# A zero-width space after any of these stops GitHub from reading what follows as a mention, an
# issue reference (so no second "Closes #12"), an entity that decodes to one, HTML, or a link.
_ACTIVE = re.compile(
    r"@|#(?=\d)|&(?=[#A-Za-z])|<(?=\S)|\](?=[(\[:])|:(?=//)|\bGH(?=-\d)|\bwww(?=\.)", re.IGNORECASE
)


def inert(text: str, limit: int) -> str:
    """Model-written text that GitHub will show and do nothing else with."""
    text = CREDENTIAL.sub("[redacted]", visible(text)).strip()
    if len(text) > limit:
        text = text[:limit].rstrip() + " [cut]"
    return _ACTIVE.sub("\\g<0>\u200b", text)


def quoted(text: str, limit: int) -> str:
    """As a block quote: whatever headings are in it, it reads as the model's words."""
    return "\n".join(f"> {line}".rstrip() for line in inert(text, limit).split("\n"))


def cell(text: str, limit: int) -> str:
    return re.sub(r"\\*\|", r"\\|", " ".join(inert(text, limit).split()))
