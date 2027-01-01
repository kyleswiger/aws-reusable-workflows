"""The patch between the jobs of claude-implement.yml: made, checked and applied.

    pack    `implement` job, after the model: the work tree and the model's report -> patch, result
    apply   `verify` job: the checked patch -> the work tree

`check` is the boundary. It runs in all three jobs, each on its own machine, and looks at the git
tree that the patch produces rather than at the patch's text: the tree is what gets pushed. It
applies the patch to an index only, so nothing is written outside .git until it has passed.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import sys
import tempfile
from collections import Counter
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))  # `python3 -I` leaves it out
import implement_common as common
from implement_common import CommandError, Git

# On top of `denied-paths`, whatever the caller sets: what runs with the repository's secrets, and
# what makes GitHub or git treat other files differently from how they look in the diff.
ALWAYS_DENIED = (
    ".github/workflows/**",
    ".github/actions/**",
    "**/.gitattributes",
    "**/.gitmodules",
    f"{common.OUT_DIR}/**",
)
MAX_PATCH_BYTES = 1024 * 1024
MAX_FILES = 100
MAX_BLOB_BYTES = 5 * 1024 * 1024
MAX_RESULT_BYTES = 64 * 1024

PATCH = "change.patch"
RESULT = "result.json"
DELETIONS = "delete.txt"
LAST_MESSAGE = "last-message.txt"
MAX_EXECUTION_BYTES = 100 * 1024 * 1024
OUT = common.OUT_DIR.encode()

# Every way a patch or a report can be refused, as a reader of the issue sees it. The codes travel
# between jobs, so the text is looked up here and never taken from a job that ran the model.
REASONS = {
    "missing": "the agent left no usable patch",
    "does-not-apply": "the patch does not apply to the commit it was made for",
    "empty": "the agent changed nothing",
    "patch-size": f"the patch is larger than {MAX_PATCH_BYTES // 1024} KiB",
    "too-many-files": f"more than {MAX_FILES} files changed",
    "too-many-lines": "the diff is over the `max-diff-lines` limit. Split the issue",
    "denied-path": "it changes a file that agents may not change",
    "bad-path": "a file name has characters that are not plain text",
    "not-a-file": "it adds or changes a symlink or a submodule",
    "mode": "it makes a file executable, or changes a file's mode",
    "binary": "it contains a binary file or one that is not UTF-8 text",
    "hidden-text": "it adds characters that are invisible in a diff",
    "credential": "it adds something shaped like a credential",
    "no-report": "the agent ended without writing its report",
    "bad-result": "the agent's report is malformed",
}


class Refused(Exception):
    def __init__(self, *problems: tuple[str, str]) -> None:
        self.codes = list(dict.fromkeys(code for code, _ in problems))
        # For the log of the run, which is public in a public repository: file names, no contents.
        super().__init__("; ".join(f"{code} {detail}".strip() for code, detail in problems))


# --- paths -----------------------------------------------------------------------------------


def _glob(pattern: str) -> re.Pattern[str]:
    """`*` and `?` stay within one folder; `**/` is any number of folders, none included."""
    parts = {"**/": "(?:.*/)?", "**": ".*", "*": "[^/]*", "?": "[^/]"}
    tokens = re.split(r"(\*\*/|\*\*|\*|\?)", pattern)
    return re.compile("".join(parts.get(t, re.escape(t)) for t in tokens), re.DOTALL)


class Denied:
    """The globs, without regard to case: `.GitHub/` is `.github/` on some file systems."""

    def __init__(self, globs: str) -> None:
        given = [line.strip().removeprefix("/") for line in globs.splitlines()]
        self._globs = [_glob(g.casefold()) for g in (*ALWAYS_DENIED, *given) if g]

    def __contains__(self, path: str) -> bool:
        return any(g.fullmatch(path.casefold()) for g in self._globs)


# --- check -----------------------------------------------------------------------------------


@dataclass(frozen=True)
class Change:
    path: str
    old_mode: str
    new_mode: str
    old: str
    new: str


@dataclass
class Checked:
    tree: str
    lines: int
    files: list[str] = field(default_factory=list)


_DIFF = ("--no-renames", "--no-ext-diff", "--no-textconv", "--text")
_GONE = "000000"


def _changes(git: Git, base: str, tree: str) -> Iterator[Change]:
    raw = git.raw(["diff-tree", "-r", "--raw", "-z", "--no-abbrev", "--no-renames", base, tree])
    fields = raw.split(b"\0")
    for head, path in zip(fields[::2], fields[1::2], strict=False):
        old_mode, new_mode, old, new, _ = head.decode("ascii").removeprefix(":").split(" ")
        yield Change(path.decode("utf-8", "surrogateescape"), old_mode, new_mode, old, new)


def _blob(git: Git, sha: str) -> str:
    if int(git("cat-file", "-s", sha)) > MAX_BLOB_BYTES:
        raise ValueError("too large")
    data = git.raw(["cat-file", "blob", sha])
    if b"\0" in data:
        raise ValueError("binary")
    return data.decode("utf-8")  # a UnicodeDecodeError is a ValueError


def _file_problems(git: Git, change: Change) -> Iterator[str]:
    modes = {change.old_mode, change.new_mode} - {_GONE}
    if modes - {"100644", "100755"}:
        yield "not-a-file"
        return
    if change.new_mode == _GONE:
        return
    if change.new_mode != (change.old_mode if change.old_mode != _GONE else "100644"):
        yield "mode"
    try:
        after = _blob(git, change.new).split("\n")
    except ValueError:
        yield "binary"
        return
    try:
        before = [] if change.old_mode == _GONE else _blob(git, change.old).split("\n")
    except ValueError:
        before = []  # it was not text and now it is
    added = Counter(after) - Counter(before)
    if any(map(common.has_hidden, added)):
        yield "hidden-text"
    if any(common.CREDENTIAL.search(line) for line in added):
        yield "credential"


def _count_lines(diff: bytes) -> int:
    """Added plus removed, from the hunk headers. --numstat does not count what attributes call binary."""
    hunks = re.findall(rb"^@@ -\d+(?:,(\d+))? \+\d+(?:,(\d+))? @@", diff, re.MULTILINE)
    return sum(int(count or 1) for hunk in hunks for count in hunk)


def check(root: Path, base: str, patch: bytes, denied: Denied, max_lines: int) -> Checked:
    """The tree that `patch` makes of `base`, or `Refused` with everything that is wrong with it."""
    if len(patch) > MAX_PATCH_BYTES:
        raise Refused(("patch-size", ""))
    if not patch.strip():
        raise Refused(("empty", ""))
    # At the start of a line this cannot be a file's contents: those follow "+", "-" or " ".
    if re.search(rb"^(GIT binary patch|Binary files )", patch, re.MULTILINE):
        raise Refused(("binary", ""))

    with tempfile.TemporaryDirectory() as scratch:
        git = Git(root, index=Path(scratch) / "index")
        git("read-tree", base)
        try:
            git.raw(["apply", "--cached", "--whitespace=nowarn", "-"], stdin=patch)
            tree = git("write-tree")
        except CommandError:
            raise Refused(("does-not-apply", "")) from None

    changes = list(_changes(git, base, tree))
    if not changes:
        raise Refused(("empty", ""))
    if len(changes) > MAX_FILES:
        raise Refused(("too-many-files", str(len(changes))))

    problems: list[tuple[str, str]] = []
    for change in changes:
        name = json.dumps(change.path)  # quoted and ASCII: the model chose it
        if not change.path.isprintable() or "\\" in change.path:
            problems.append(("bad-path", name))
        if change.path in denied:
            problems.append(("denied-path", name))
        problems += [(code, name) for code in _file_problems(git, change)]

    lines = _count_lines(git.raw(["diff-tree", "-r", "-p", "--unified=0", "--no-color", *_DIFF, base, tree]))
    if lines > max_lines:
        problems.append(("too-many-lines", f"{lines} of {max_lines}"))
    if problems:
        raise Refused(*problems)
    return Checked(tree=tree, lines=lines, files=[change.path for change in changes])


# --- the model's report ----------------------------------------------------------------------


@dataclass
class Result:
    status: str  # "done" or "blocked"
    title: str = ""
    summary: str = ""
    reason: str = ""
    acceptance: list[tuple[str, str, bool]] = field(default_factory=list)
    unverified: list[str] = field(default_factory=list)


def read_file(path: Path, limit: int) -> bytes:
    """A regular file, not reached through a symlink, of at most `limit` bytes."""
    try:
        if path.parent.is_symlink():
            raise OSError
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as file:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise OSError
            data = file.read(limit + 1)
    except OSError:
        raise Refused(("missing", path.name)) from None
    if len(data) > limit:
        raise Refused(("patch-size" if path.name == PATCH else "bad-result", path.name))
    return data


def parse_result(data: bytes) -> Result:
    def text(value: Any, needed: bool = True) -> str:
        if not isinstance(value, str) or (needed and not value.strip()):
            raise ValueError
        return value

    def items(value: Any) -> list[Any]:
        if not isinstance(value, list) or len(value) > 30:
            raise ValueError
        return value

    try:
        raw = json.loads(data.decode("utf-8"))
        if not isinstance(raw, dict):
            raise ValueError
        if raw.get("status") == "blocked":
            return Result("blocked", reason=text(raw.get("reason")))
        if raw.get("status") != "done":
            raise ValueError
        acceptance = []
        for item in items(raw.get("acceptance")):
            if not isinstance(item, dict):
                raise ValueError
            proof = text(item.get("proof", ""), needed=False)
            # Only a literal true with something to show for it counts.
            proven = item.get("verified") is True and bool(proof.strip())
            acceptance.append((text(item.get("criterion")), proof, proven))
        return Result(
            "done",
            title=text(raw.get("title")),
            summary=text(raw.get("summary")),
            acceptance=acceptance,
            unverified=[text(item) for item in items(raw.get("unverified", []))],
        )
    except (ValueError, RecursionError):
        raise Refused(("bad-result", "")) from None


# --- the jobs --------------------------------------------------------------------------------


def read_deletions(root: Path) -> list[bytes]:
    """Files and folders the model wants gone. It lists them, because its shell cannot delete all of them."""
    path = root / common.OUT_DIR / DELETIONS
    if not os.path.lexists(path):
        return []
    lines = read_file(path, MAX_RESULT_BYTES).splitlines()
    return [line.strip().removeprefix(b"./").rstrip(b"/") for line in lines if line.strip()]


def _in_tree(root: Path, name: bytes) -> os.stat_result | None:
    """Of the thing itself, or None when it is not there or only through a symlink."""
    path = os.path.join(os.fsencode(root), name)
    parent = os.path.dirname(name)
    while parent:
        if os.path.islink(os.path.join(os.fsencode(root), parent)):
            return None
        parent = os.path.dirname(parent)
    try:
        return os.lstat(path)
    except OSError:
        return None


def make_patch(root: Path, base: str, deleted: Sequence[bytes] = ()) -> bytes:
    """Everything that differs from `base`, whatever HEAD and the index are by now.

    The model's job has what its sandbox leaves in the tree: empty files such as .npmrc, listed in
    .git/info/exclude, and inside the sandbox also devices. Those are not changes. A file of that
    name that the model filled is one.
    """
    with tempfile.TemporaryDirectory() as scratch:
        objects = Path(scratch) / "objects"
        objects.mkdir()
        git = Git(root, index=Path(scratch) / "index", objects=objects)
        git("read-tree", base)

        def listed(*args: str) -> list[bytes]:
            return [name.rstrip(b"/") for name in git.raw(["ls-files", "-z", *args]).split(b"\0") if name]

        tracked = {
            line.split(b"\t", 1)[1]: line[:6]
            for line in git.raw(["ls-files", "-z", "--stage"]).split(b"\0")
            if line
        }
        others = listed("--others", "--exclude-per-directory=.gitignore")
        exclude = root / ".git" / "info" / "exclude"
        stubs = set(listed("--others", "--ignored", f"--exclude-from={exclude}")) if exclude.is_file() else set()

        add, remove = [], []
        for name in [*tracked, *others]:
            if name == OUT or name.startswith(OUT + b"/"):
                continue
            found = _in_tree(root, name)
            gone = any(name == d or name.startswith(d + b"/") for d in deleted)
            if name in tracked:
                if gone or found is None or (stat.S_ISDIR(found.st_mode) and tracked[name] != b"160000"):
                    remove.append(name)
                elif not stat.S_ISDIR(found.st_mode):
                    add.append(name)
            elif found is not None and not gone and not (name in stubs and found.st_size == 0):
                if stat.S_ISREG(found.st_mode) or stat.S_ISLNK(found.st_mode) or stat.S_ISDIR(found.st_mode):
                    add.append(name)
        # Removed first: a file may have become a folder, or the other way round.
        git.raw(["update-index", "--force-remove", "-z", "--stdin"], stdin=b"\0".join(remove))
        git.raw(["update-index", "--add", "-z", "--stdin"], stdin=b"\0".join(add))
        # --text: a real binary file becomes text that `check` refuses, and a text file that
        # .gitattributes calls binary stays readable.
        return git.raw(
            ["diff", "--cached", "--no-color", "--full-index", "--src-prefix=a/", "--dst-prefix=b/", *_DIFF, base]
        )


def read_execution(path: str) -> tuple[str, list[str]]:
    """The model's last message and the tools it was refused, from the action's log of the session."""
    try:
        messages = json.loads(read_file(Path(path), MAX_EXECUTION_BYTES)) if path else []
        final = next(m for m in reversed(messages) if m.get("type") == "result")
        denials = [json.dumps(d.get("tool_input"))[:300] for d in final.get("permission_denials") or []]
        message = final.get("result")
        return message if isinstance(message, str) else "", denials
    except (Refused, ValueError, TypeError, AttributeError, StopIteration, RecursionError):
        return "", []


def pack(
    root: Path, base: str, out: Path, denied: Denied, max_lines: int, execution: str = ""
) -> tuple[str, list[str], str]:
    """Writes what the next jobs need. Returns the state, the reasons and the patch's digest.

    The patch is packed whatever the report says, so that work that stopped early is not lost.
    """
    out.mkdir(parents=True)
    message, denials = read_execution(execution)
    if message:
        (out / LAST_MESSAGE).write_text(message[:MAX_RESULT_BYTES // 4], encoding="utf-8", errors="replace")
    for denial in denials:
        print(f"Refused tool call: {denial}")

    codes: list[str] = []
    state, digest = "ready", ""
    try:
        report = read_file(root / common.OUT_DIR / RESULT, MAX_RESULT_BYTES)
        result = parse_result(report)
        (out / RESULT).write_bytes(report)
        state = "blocked" if result.status == "blocked" else "ready"
    except Refused as exc:
        print(f"::error::Refused: {exc}")
        codes = ["no-report" if "missing" in exc.codes else "bad-result"]

    try:
        patch = make_patch(root, base, read_deletions(root))
        if patch:
            (out / PATCH).write_bytes(patch)
        digest = hashlib.sha256(patch).hexdigest()
        checked = check(root, base, patch, denied, max_lines)
        print(f"{len(checked.files)} files, {checked.lines} changed lines")
    except Refused as exc:
        if state != "blocked":
            print(f"::error::Refused: {exc}")
            codes += exc.codes
    return ("refused" if codes else state), codes, digest


def read_patch(directory: Path, digest: str) -> bytes:
    """The patch as `pack` made it. Code that `verify` ran could have replaced the artifact."""
    patch = read_file(directory / PATCH, MAX_PATCH_BYTES)
    if hashlib.sha256(patch).hexdigest() != digest:
        raise Refused(("missing", "the patch is not the one that was packed"))
    return patch


def main(argv: list[str]) -> int:
    root = Path.cwd()
    base = common.env("BASE_SHA")
    directory = Path(common.env("FACTORY_DIR"))
    denied = Denied(os.environ.get("DENIED_PATHS", ""))
    max_lines = common.positive(common.env("MAX_DIFF_LINES"), "max-diff-lines")
    if argv == ["pack"]:
        state, codes, digest = pack(
            root, base, directory, denied, max_lines, os.environ.get("EXECUTION_FILE", "")
        )
        common.write_output(state=state, codes=",".join(codes), patch_sha256=digest)
        return 0
    if argv == ["apply"]:
        try:
            patch = read_patch(directory, common.env("PATCH_SHA256"))
            checked = check(root, base, patch, denied, max_lines)
        except Refused as exc:
            print(f"::error::Refused: {exc}")
            return 1
        Git(root)("read-tree", "-m", "-u", base, checked.tree)
        print(f"Applied: {len(checked.files)} files, {checked.lines} changed lines")
        return 0
    raise SystemExit("usage: implement_patch.py pack|apply")


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
