"""Runs the verify command: for the model as it works, and in the `verify` job.

    implement_try.py try <workspace> [--base]   `bash .factory-out/verify.sh`, run by the model
    implement_try.py run                        the `verify` job, in the work tree with the patch applied

`try` makes the same patch as `pack`, puts it through the same check, applies it to a clone in a
temporary folder and runs the command there. Not in the working tree, for two reasons: the sandbox
of the model's shell keeps package.json, lock files, scripts/ and node_modules/.bin in it read-only,
so `npm ci` fails there; and files that are missing from the patch are missing here too. With
`--base` it leaves the patch out, which shows whether a failure was there before.

Nothing relies on the outcome of `try`. `run` does it again on a clean runner. Both give the command
the environment of a fresh runner step, so that they agree.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from collections import deque
from collections.abc import Mapping
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))  # `python3 -I` leaves it out
import implement_common as common
import implement_patch as patches
from implement_common import CommandError, Git

SETTINGS = "verify.json"
TAIL_LINES = 30
TAIL_CHARS = 4000

# What the command may see of the step that starts it. An allowlist: the model's shell also has what
# claude-code-action exports, such as an empty AWS_REGION, and tokens; the steps have inputs of ours.
_KEEP = re.compile(
    r"PATH|LANG|LANGUAGE|LC_[A-Z]+|TERM|TZ|USER|LOGNAME|SHELL|CI"
    r"|RUNNER_(?:ARCH|DEBUG|ENVIRONMENT|NAME|OS|TOOL_CACHE)|AGENT_TOOLSDIRECTORY|Image(?:OS|Version)"
    r"|GITHUB_(?:ACTIONS|ACTOR|API_URL|BASE_REF|EVENT_NAME|EVENT_PATH|GRAPHQL_URL|HEAD_REF|JOB|REF|REF_NAME"
    r"|REF_TYPE|REPOSITORY|REPOSITORY_OWNER|RUN_ATTEMPT|RUN_ID|RUN_NUMBER|SERVER_URL|SHA|WORKFLOW)"
    # setup-python, setup-node, and the tools on the runner image
    r"|pythonLocation|Python[23]?_ROOT_DIR|PKG_CONFIG_PATH|LD_LIBRARY_PATH|NODE_(?:HOME|PATH)|NVM_DIR"
    r"|(?:JAVA_HOME|GOROOT|ANDROID|DOTNET|GRADLE|ANT|CONDA|SWIFT|PIPX)(?:_[A-Za-z0-9_]+)?"
    r"|CHROME_BIN|(?:CHROME|EDGE|GECKO)WEBDRIVER|SELENIUM_JAR_PATH"
)
_FILE_COMMANDS = ("GITHUB_OUTPUT", "GITHUB_ENV", "GITHUB_PATH", "GITHUB_STATE", "GITHUB_STEP_SUMMARY")


def kept(source: Mapping[str, str]) -> dict[str, str]:
    """Of a fresh step. A variable that is empty would hide a default, so it is left out."""
    return {name: value for name, value in source.items() if value and _KEEP.fullmatch(name)}


def environment(source: Mapping[str, str], work: Path, tree: Path) -> dict[str, str]:
    """`work` holds everything the command may write outside the tree. Its home stays for the next try."""
    home, scratch = work / "home", work / "tmp"
    shutil.rmtree(scratch, ignore_errors=True)
    for folder in (home, scratch):
        folder.mkdir(parents=True, exist_ok=True)
    found = kept(source)
    found |= {
        "HOME": str(home),
        "PATH": f"{home}/.local/bin:{found.get('PATH', os.defpath)}",
        "TMPDIR": str(scratch),
        "RUNNER_TEMP": str(scratch),
        "GITHUB_WORKSPACE": str(tree),
    }
    for name in _FILE_COMMANDS:
        path = scratch / name.lower()
        path.touch()
        found[name] = str(path)
    return found


def start(command: str, environ: dict[str, str], tree: Path, step: Path, output: int | None) -> int:
    """Runs the command in `tree`. `step` then holds the last simple command that was started."""
    # functrace: in functions and (subshells) too. Not in scripts that it calls.
    watch = f"set -T; trap 'printf %s \"$BASH_COMMAND\" > \"{step}\"' DEBUG\n"
    return subprocess.run(
        ["bash", "-eo", "pipefail", "-c", watch + command],
        cwd=tree, env=environ, stdin=subprocess.DEVNULL, stdout=output, stderr=output, check=False,
    ).returncode  # fmt: skip


def last_step(step: Path) -> str:
    try:
        return step.read_text(encoding="utf-8", errors="replace")[:300]
    except OSError:
        return "unknown"


def tail(log: Path) -> str:
    with open(log, encoding="utf-8", errors="replace") as lines:
        text = "".join(deque(lines, TAIL_LINES))
    return re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", text)[-TAIL_CHARS:].rstrip()


def try_change(root: Path, with_patch: bool) -> int:
    out = root / common.OUT_DIR
    settings = json.loads((out / SETTINGS).read_text(encoding="utf-8"))
    base = settings["base"]
    work = Path(tempfile.gettempdir()) / "factory-verify"
    tree = work / "tree"
    work.mkdir(parents=True, exist_ok=True)
    shutil.rmtree(tree, ignore_errors=True)
    try:
        Git(work)("clone", "--quiet", "--shared", "--no-checkout", str(root), str(tree))
        if with_patch:
            patch = patches.make_patch(root, base, patches.read_deletions(root))
            checked = patches.check(tree, base, patch, patches.Denied(settings["denied"]), settings["max_lines"])
            Git(tree)("read-tree", "--reset", "-u", checked.tree)
            print(f"{len(checked.files)} changed files, {checked.lines} changed lines: {', '.join(checked.files)}")
        else:
            Git(tree)("read-tree", "--reset", "-u", base)
            print("Without your change:")
    except patches.Refused as exc:
        reasons = "\n".join(f"- {patches.REASONS[code]}" for code in exc.codes)
        print(f"The change would be refused:\n{reasons}\nDetails: {exc}")
        return 1
    except CommandError as exc:
        print(f"Could not prepare the copy: {exc}")
        return 1
    if not settings["verify"]:
        print("No verify command is configured")
        return 0

    name = f"{common.OUT_DIR}/verify{'' if with_patch else '-base'}.log"  # the model can read it there
    step = work / "step"
    step.unlink(missing_ok=True)
    began = time.monotonic()
    with open(root / name, "wb") as log:
        code = start(settings["verify"], environment(settings["env"], work, tree), tree, step, log.fileno())
    took = f"{time.monotonic() - began:.0f} s"
    if code == 0:
        print(f"PASSED in {took}. Full log: {name}")
        return 0
    print(f"FAILED in {took}, exit {code}, at: {last_step(step)}")
    print(f"Full log: {name} (search it with grep -n). It ends with:\n\n{tail(root / name)}")
    return code


def run() -> int:
    tree = Path.cwd()
    work = Path(tempfile.mkdtemp(prefix="factory-verify-"))
    step = work / "step"
    code = start(common.env("VERIFY"), environment(os.environ, work, tree), tree, step, None)
    if code:
        print(f"::error::The verify command failed with exit {code} at: {json.dumps(last_step(step))}")
    return code


def main(argv: list[str]) -> int:
    if argv == ["run"]:
        return run()
    if len(argv) in (2, 3) and argv[0] == "try" and argv[2:] in ([], ["--base"]):
        return try_change(Path(argv[1]), with_patch=len(argv) == 2)
    print("usage: bash .factory-out/verify.sh [--base]")
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
