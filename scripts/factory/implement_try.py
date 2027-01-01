"""`bash .factory-out/verify.sh`: what the next jobs will do with the change, for the model to see.

Makes the same patch as `pack`, puts it through the same check, applies it to a clone in a
temporary folder and runs the verify command there. Not in the working tree, for two reasons: the
sandbox of the model's shell keeps package.json, lock files, scripts/ and node_modules/.bin in it
read-only, so `npm ci` fails there; and files that are missing from the patch are missing here too.

Nothing relies on the outcome. The `verify` job does all of this again on a clean runner.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))  # `python3 -I` leaves it out
import implement_common as common
import implement_patch as patches
from implement_common import CommandError, Git

SETTINGS = "verify.json"
# The job's token can only read, but nothing under test needs it. The Claude token is not in the
# environment to begin with: CLAUDE_CODE_SUBPROCESS_ENV_SCRUB keeps it out of the model's shell.
_DROP = ("GH_TOKEN", "GITHUB_TOKEN", "ACTIONS_", "ANTHROPIC_", "CLAUDE", "GIT_", "INPUT_", "XDG_")


def environment(home: Path) -> dict[str, str]:
    """A home of its own: installs go there, and stay for the next try."""
    kept = {k: v for k, v in os.environ.items() if not k.startswith(_DROP)}
    return kept | {"HOME": str(home), "PATH": f"{home}/.local/bin:{kept.get('PATH', os.defpath)}"}


def main() -> int:
    root = Path.cwd()
    settings = json.loads((root / common.OUT_DIR / SETTINGS).read_text(encoding="utf-8"))
    base = settings["base"]
    work = Path(tempfile.gettempdir()) / "factory-verify"
    home, tree = work / "home", work / "tree"
    home.mkdir(parents=True, exist_ok=True)
    shutil.rmtree(tree, ignore_errors=True)
    try:
        patch = patches.make_patch(root, base, patches.read_deletions(root))
        Git(work)("clone", "--quiet", "--shared", "--no-checkout", str(root), str(tree))
        checked = patches.check(tree, base, patch, patches.Denied(settings["denied"]), settings["max_lines"])
        Git(tree)("read-tree", "--reset", "-u", checked.tree)
    except patches.Refused as exc:
        reasons = "\n".join(f"- {patches.REASONS[code]}" for code in exc.codes)
        print(f"The change would be refused:\n{reasons}\nDetails: {exc}")
        return 1
    except CommandError as exc:
        print(f"Could not prepare the copy: {exc}")
        return 1
    print(f"{len(checked.files)} changed files, {checked.lines} changed lines: {', '.join(checked.files)}", flush=True)
    if not settings["verify"]:
        print("No verify command is configured")
        return 0
    done = subprocess.run(
        ["bash", "-eo", "pipefail", "-c", settings["verify"]], cwd=tree, env=environment(home), check=False
    )
    print("The verify command passed" if done.returncode == 0 else f"The verify command failed: exit {done.returncode}")
    return done.returncode


if __name__ == "__main__":
    sys.exit(main())
