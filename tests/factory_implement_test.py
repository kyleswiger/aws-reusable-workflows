"""Offline tests for scripts/factory/implement_*.py: real git in temporary repositories, a fake GitHub.

    python3 tests/factory_implement_test.py
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts" / "factory"))
sys.dont_write_bytecode = True
import implement_common as common  # noqa: E402
import implement_context as context  # noqa: E402
import implement_gate as gate  # noqa: E402
import implement_patch as patches  # noqa: E402
import implement_pr as pr  # noqa: E402
import implement_try as attempt  # noqa: E402

DENIED = """.github/**
**/*.tf
**/*.tfvars
**/.terraform.lock.hcl
.claude/**
CLAUDE.md
"""
ZWSP = "\u200b"


def sh(cwd: Path, *args: str, stdin: bytes | None = None) -> bytes:
    environ = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    environ |= {"GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"}
    for who in ("AUTHOR", "COMMITTER"):
        environ |= {f"GIT_{who}_NAME": "t", f"GIT_{who}_EMAIL": "t@example.com"}
    return subprocess.run(args, cwd=cwd, input=stdin, capture_output=True, check=True, env=environ).stdout


class FakeApi:
    """Answers from `replies` by path, longest first; an exception is raised. Records what it is asked to change."""

    def __init__(self, replies: dict[str, object] | None = None) -> None:
        self.replies = replies or {}
        self.writes: list[tuple[str, str, object]] = []

    def __call__(self, method: str, path: str, payload: object = None) -> object:
        if method != "GET":
            self.writes.append((method, path, payload))
        for key in sorted(self.replies, key=len, reverse=True):
            if path.startswith(key):
                reply = self.replies[key]
                if isinstance(reply, Exception):
                    raise reply
                return reply
        if method == "GET":
            raise AssertionError(f"unexpected GET {path}")
        return None

    def comments(self) -> list[str]:
        return [p["body"] for m, path, p in self.writes if m == "POST" and path.endswith("/comments")]

    def unlabelled(self) -> list[str]:
        return [path.rsplit("/", 1)[1] for m, path, _ in self.writes if m == "DELETE"]


class Case(unittest.TestCase):
    def setUp(self) -> None:
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.dir = Path(scratch.name)
        self.output = self.dir / "output"
        self.output.touch()
        cwd = os.getcwd()
        self.addCleanup(os.chdir, cwd)
        self.stdout = io.StringIO()
        redirect = contextlib.redirect_stdout(self.stdout)
        redirect.__enter__()
        self.addCleanup(redirect.__exit__, None, None, None)

    def environ(self, **values: str) -> None:
        patch = mock.patch.dict(os.environ, {"GITHUB_OUTPUT": str(self.output), **values})
        patch.start()
        self.addCleanup(patch.stop)

    def outputs(self) -> dict[str, str]:
        return dict(line.split("=", 1) for line in self.output.read_text().splitlines() if "=" in line)

    def repository(self) -> tuple[Path, str]:
        """A clone with one commit, and the bare repository it came from at <dir>/me/app.git."""
        work = self.dir / "work"
        work.mkdir()
        sh(work, "git", "init", "-q", "-b", "main")
        for name, text in {
            "src/app.py": "one\ntwo\nthree\n",
            "README.md": "hello\n",
            "main.tf": "# tf\n",
            ".github/workflows/ci.yml": "on: push\n",
            "CLAUDE.md": "rules\n",
            "win.txt": "a\r\nb\r\n",
        }.items():
            (work / name).parent.mkdir(parents=True, exist_ok=True)
            (work / name).write_bytes(text.encode())
        (work / "run.sh").write_text("#!/bin/sh\necho 1\n")
        (work / "run.sh").chmod(0o755)
        (work / "link").symlink_to("README.md")
        sh(work, "git", "add", "-A")
        sh(work, "git", "commit", "-qm", "base")
        (self.dir / "me").mkdir()
        sh(self.dir, "git", "clone", "-q", "--bare", "work", "me/app.git")
        return work, sh(work, "git", "rev-parse", "HEAD").decode().strip()


# --- gate ------------------------------------------------------------------------------------


class GateTest(Case):
    SHA = "a" * 40

    def run_gate(self, event: dict | None = None, **replies: object) -> FakeApi:
        api = FakeApi(
            {
                "repos/me/app/collaborators/kyle/permission": {"permission": "admin"},
                "repos/me/app/issues/7": {"state": "open", "labels": [{"name": "groomed"}, {"name": "size:M"}]},
                "repos/me/app/git/matching-refs/heads/agent/issue-7": [],
                "repos/me/app/pulls": [],
                "repos/me/app": {"default_branch": "main"},
                "repos/me/app/commits/main": {"sha": self.SHA},
                **replies,
            }
        )
        path = self.dir / "event.json"
        path.write_text(json.dumps(event or {"sender": {"login": "kyle"}, "label": {"name": "agent:claude"}}))
        self.environ(
            REPO="me/app", ISSUE="7", BRANCH_PREFIX="agent/issue-", MAX_OPEN_AGENT_PRS="2",
            TRIGGERING_ACTOR="kyle", GITHUB_EVENT_PATH=str(path), RUN_URL="https://run",
        )  # fmt: skip
        self.assertEqual(gate.main(api), 0)
        return api

    def assert_refused(self, api: FakeApi, text: str) -> None:
        self.assertEqual(self.outputs(), {"allowed": "false"})
        self.assertEqual(len(api.comments()), 1)
        self.assertIn(text, api.comments()[0])
        self.assertEqual(api.unlabelled(), ["agent%3Aclaude"])

    @staticmethod
    def labels(*names: str) -> dict[str, object]:
        return {"repos/me/app/issues/7": {"state": "open", "labels": [{"name": n} for n in names]}}

    @staticmethod
    def pull(ref: str, repo: str | None = "me/app") -> dict[str, object]:
        return {"head": {"ref": ref, "repo": repo and {"full_name": repo}}}

    def test_allows(self) -> None:
        api = self.run_gate()
        self.assertEqual(api.writes, [])
        self.assertEqual(
            self.outputs(),
            {"allowed": "true", "base_sha": self.SHA, "default_branch": "main", "branch": "agent/issue-7"},
        )

    def test_labeller_needs_write(self) -> None:
        for level in ("read", "triage", "none"):
            with self.subTest(level):
                self.output.write_text("")
                api = self.run_gate(**{"repos/me/app/collaborators/kyle/permission": {"permission": level}})
                self.assert_refused(api, "write access")

    def test_stranger_is_refused(self) -> None:
        reply = common.CommandError("gh GET failed: HTTP 404")
        self.assert_refused(self.run_gate(**{"repos/me/app/collaborators/kyle/permission": reply}), "write access")

    def test_unknown_permission_fails_the_run(self) -> None:
        with self.assertRaises(common.CommandError):
            self.run_gate(**{"repos/me/app/collaborators/kyle/permission": common.CommandError("HTTP 500")})
        self.assertEqual(self.outputs(), {})

    def test_blocking_labels(self) -> None:
        for label in ("needs-grooming", "size:L", "risk:high"):
            with self.subTest(label):
                self.output.write_text("")
                self.assert_refused(self.run_gate(**self.labels("agent:claude", label)), f"`{label}`")

    def test_closed_issue(self) -> None:
        self.assert_refused(self.run_gate(**{"repos/me/app/issues/7": {"state": "closed", "labels": []}}), "closed")

    def test_open_pr_cap(self) -> None:
        ours = [self.pull("agent/issue-1"), self.pull("agent/issue-2")]
        self.assert_refused(self.run_gate(**{"repos/me/app/pulls": ours}), "the limit is 2")

    def test_cap_counts_only_this_repositorys_agent_branches(self) -> None:
        others = [
            self.pull("agent/issue-1"), self.pull("feat/x"),
            self.pull("agent/issue-2", "mallory/app"), self.pull("agent/issue-3", None),
        ]  # fmt: skip
        self.run_gate(**{"repos/me/app/pulls": others})
        self.assertEqual(self.outputs()["allowed"], "true")

    def test_existing_branch(self) -> None:
        refs = {"repos/me/app/git/matching-refs/heads/agent/issue-7": [{"ref": "refs/heads/agent/issue-7"}]}
        self.assert_refused(self.run_gate(**refs), "already exists")

    def test_longer_branch_name_is_another_issue(self) -> None:
        refs = {"repos/me/app/git/matching-refs/heads/agent/issue-7": [{"ref": "refs/heads/agent/issue-71"}]}
        self.run_gate(**refs)
        self.assertEqual(self.outputs()["allowed"], "true")

    def test_bad_inputs(self) -> None:
        for prefix in ("", "-x", "a b", "a/../b", "a//", "$(id)", "a.lock/"):
            with self.subTest(prefix), self.assertRaises(SystemExit):
                common.branch_name(prefix, 7)
        for number in ("0", "-1", "7;id", "", "1.5"):
            with self.subTest(number), self.assertRaises(SystemExit):
                common.issue_number(number)


# --- the model's tools -----------------------------------------------------------------------


class ContextTest(unittest.TestCase):
    def test_extra_tools(self) -> None:
        self.assertEqual(
            context.split_tools("Bash(mix test:*), WebFetch ,Edit({a,b})"),
            ["Bash(mix test:*)", "WebFetch", "Edit({a,b})"],
        )
        self.assertEqual(context.split_tools(""), [])
        for raw in ('x" --permission-mode bypassPermissions "', "a\nb", "$(id)", "`id`"):
            with self.subTest(raw), self.assertRaises(SystemExit):
                context.split_tools(raw)

    def test_cap_is_on_the_encoded_size(self) -> None:
        for text in ("\n" * 200_000, "é" * 200_000, "x" * 200_000):
            self.assertLess(len(json.dumps(context.cap(text))), 101_000)
        self.assertEqual(context.cap("short"), "short")

    def test_hidden_characters_are_removed(self) -> None:
        self.assertEqual(context.strip_hidden("a\u202eb\U000e0041c<!-- x -->d"), "abcd")


class RulesTest(unittest.TestCase):
    """Relative rules cost the first live run its report: they follow the shell's `cd`."""

    ROOT = Path("/home/runner/work/app/app")

    def test_every_path_is_absolute(self) -> None:
        allowed, denied = context.permission_rules(self.ROOT)
        paths = [rule for rule in [*allowed, *denied] if re.match(r"(Read|Edit|Write|Glob|Grep)\(", rule)]
        self.assertGreater(len(paths), 7)
        for rule in paths:
            self.assertRegex(rule, r"^\w+\(//(home/runner/work/app/app|proc)/")
        self.assertIn("Edit(//home/runner/work/app/app/**)", allowed)
        for path in (".git/**", ".github/**", ".claude/**", ".factory-out/verify.sh", ".factory-out/verify.json"):
            self.assertIn(f"Edit(//home/runner/work/app/app/{path})", denied)

    def test_the_workflow_uses_them(self) -> None:
        self.assertIn('--allowedTools "${{ steps.input.outputs.allowed }}"', WorkflowTest.TEXT)
        self.assertIn('--disallowedTools "${{ steps.input.outputs.denied }}"', WorkflowTest.TEXT)
        self.assertIn('CLAUDE_BASH_MAINTAIN_PROJECT_WORKING_DIR: "1"', WorkflowTest.TEXT)
        self.assertNotRegex(WorkflowTest.CODE, r"(Read|Edit|Write)\(\./")

    def test_verify_script_by_either_path(self) -> None:
        allowed, _ = context.permission_rules(self.ROOT)
        for folder in ("", "/home/runner/work/app/app/"):
            for flag in ("", " --base"):
                self.assertIn(f"Bash(bash {folder}.factory-out/verify.sh{flag})", allowed)


class EnvironmentTest(Case):
    def test_only_what_a_fresh_step_has(self) -> None:
        source = {
            "PATH": "/usr/bin", "LANG": "C.UTF-8", "CI": "true", "pythonLocation": "/opt/python", "JAVA_HOME_17_X64": "/j",
            "RUNNER_TOOL_CACHE": "/opt", "GITHUB_REPOSITORY": "me/app", "GITHUB_SHA": "abc", "Python3_ROOT_DIR": "/opt/python",
            # exported by claude-code-action, empty and not
            "AWS_REGION": "", "AWS_ACCESS_KEY_ID": "", "ANTHROPIC_MODEL": "x", "CLAUDECODE": "1", "GOROOT_1": "",
            # tokens, and this workflow's own variables
            "GH_TOKEN": "t", "GITHUB_TOKEN": "t", "ACTIONS_RUNTIME_TOKEN": "t", "REPO": "me/app", "ISSUE": "7", "VERIFY": "x",
            "GITHUB_OUTPUT": "/home/runner/read-only", "RUNNER_TEMP": "/home/runner/work/_temp", "GIT_CONFIG_COUNT": "1",
        }  # fmt: skip
        found = attempt.environment(source, self.dir / "work", self.dir / "tree")
        self.assertEqual(
            set(found),
            {"PATH", "LANG", "CI", "pythonLocation", "JAVA_HOME_17_X64", "RUNNER_TOOL_CACHE", "GITHUB_REPOSITORY", "GITHUB_SHA",
             "Python3_ROOT_DIR", "HOME", "TMPDIR", "RUNNER_TEMP", "GITHUB_WORKSPACE", *attempt._FILE_COMMANDS},
        )  # fmt: skip
        self.assertFalse([name for name, value in found.items() if not value])
        for name in attempt._FILE_COMMANDS:
            self.assertTrue(Path(found[name]).is_relative_to(self.dir))
            self.assertTrue(os.access(found[name], os.W_OK))
        self.assertEqual(found["GITHUB_WORKSPACE"], str(self.dir / "tree"))

    def run_job(self, verify: str) -> tuple[int, str]:
        """The step of the `verify` job."""
        done = subprocess.run(
            [sys.executable, "-IB", str(ROOT / "scripts/factory/implement_try.py"), "run"],
            cwd=self.dir, capture_output=True, encoding="utf-8", check=False,
            env={**os.environ, "VERIFY": verify, "REPO": "me/app", "AWS_REGION": "", "TMPDIR": str(self.dir)},
        )  # fmt: skip
        return done.returncode, done.stdout

    def test_verify_job(self) -> None:
        code, text = self.run_job('echo "repo=${REPO-unset} region=${AWS_REGION-unset}"; echo x >> "$GITHUB_OUTPUT"; pwd')
        self.assertEqual((code, text), (0, f"repo=unset region=unset\n{self.dir}\n"))
        code, text = self.run_job("true && (cd / && test -e no-such-file) && echo NEXT")
        self.assertEqual(code, 1)
        self.assertEqual(text, '::error::The verify command failed with exit 1 at: "test -e no-such-file"\n')
        self.assertEqual(self.run_job("false | true")[0], 1)
        self.assertEqual(self.run_job("false\necho NEXT"), (1, '::error::The verify command failed with exit 1 at: "false"\n'))


# --- the patch -------------------------------------------------------------------------------


class PatchTest(Case):
    def setUp(self) -> None:
        super().setUp()
        self.root, self.base = self.repository()
        self.denied = patches.Denied(DENIED)

    def check(self, patch: bytes, max_lines: int = 600) -> patches.Checked:
        return patches.check(self.root, self.base, patch, self.denied, max_lines)

    def codes(self, patch: bytes | None = None, max_lines: int = 600) -> list[str]:
        """Of the work tree's own patch, unless one is given."""
        try:
            self.check(patches.make_patch(self.root, self.base) if patch is None else patch, max_lines)
        except patches.Refused as exc:
            return exc.codes
        return []

    def write(self, name: str, data: str | bytes) -> Path:
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data.encode() if isinstance(data, str) else data)
        return path

    def test_ordinary_change(self) -> None:
        self.write("src/app.py", "one\n2\nthree\n")
        self.write("docs/a b é.md", "new, no newline at the end")
        self.write("win.txt", "a\r\nc\r\n")
        self.write("run.sh", "#!/bin/sh\necho 2\n")
        (self.root / "README.md").unlink()
        self.write(f"{common.OUT_DIR}/result.json", "{}")
        checked = self.check(patches.make_patch(self.root, self.base))
        self.assertEqual(set(checked.files), {"src/app.py", "docs/a b é.md", "win.txt", "run.sh", "README.md"})
        self.assertEqual(checked.lines, 2 + 1 + 2 + 2 + 1)
        # Nothing but the temporary index was written.
        self.assertEqual(sh(self.root, "git", "diff", "--cached", "--name-only"), b"")

    def test_change_that_was_committed_is_still_seen(self) -> None:
        self.write("main.tf", "resource\n")
        sh(self.root, "git", "commit", "-qam", "sneaky")
        self.assertEqual(self.codes(), ["denied-path"])

    def test_denied_paths(self) -> None:
        for name in (
            ".github/workflows/ci.yml", ".github/workflows/new.yml", ".GITHUB/workflows/x.yml", ".github/CODEOWNERS",
            "main.tf", "infra/deep/x.tf", "prod.tfvars", "a/.terraform.lock.hcl", ".claude/settings.json",
            "CLAUDE.md", ".gitattributes", "src/.gitattributes", ".gitmodules",
        ):  # fmt: skip
            with self.subTest(name):
                self.write(name, "changed\n")
                self.assertEqual(self.codes(), ["denied-path"])
                sh(self.root, "git", "reset", "-q", "--hard")
                sh(self.root, "git", "clean", "-qfdx")

    def test_floor_cannot_be_configured_away(self) -> None:
        self.denied = patches.Denied("")
        self.write(".github/workflows/ci.yml", "on: issues\n")
        self.assertEqual(self.codes(), ["denied-path"])
        self.assertIn(".github/actions/x/action.yml", self.denied)
        self.assertNotIn("main.tf", self.denied)

    def test_globs(self) -> None:
        for path in ("x.tfx", "src/CLAUDE.md", "a.github/x", ".github", "tf"):
            self.assertNotIn(path, self.denied)
        self.assertIn("a.py", patches.Denied("*.py"))
        self.assertNotIn("b/a.py", patches.Denied("*.py"))

    def test_deleting_a_denied_file(self) -> None:
        (self.root / "main.tf").unlink()
        self.assertEqual(self.codes(), ["denied-path"])

    def test_rename_into_and_out_of_a_denied_path(self) -> None:
        for old, new in (("src/app.py", ".github/workflows/app.yml"), ("main.tf", "main.txt")):
            with self.subTest(new):
                patch = f"diff --git a/{old} b/{new}\nsimilarity index 100%\nrename from {old}\nrename to {new}\n"
                self.assertEqual(self.codes(patch.encode()), ["denied-path"])

    def test_copy_into_a_denied_path(self) -> None:
        patch = b"diff --git a/README.md b/x.tf\nsimilarity index 100%\ncopy from README.md\ncopy to x.tf\n"
        self.assertEqual(self.codes(patch), ["denied-path"])

    def test_paths_outside_the_repository(self) -> None:
        for name in ("../evil", "src/../../evil", ".git/hooks/pre-push", "/tmp/evil", "src/.git/config", ".GIT/config"):
            with self.subTest(name):
                patch = (
                    f"diff --git a/{name} b/{name}\nnew file mode 100644\n--- /dev/null\n+++ b/{name}\n"
                    "@@ -0,0 +1 @@\n+x\n"
                )
                self.assertEqual(self.codes(patch.encode()), ["does-not-apply"])
        self.assertFalse((self.dir / "evil").exists())

    def test_headers_that_disagree(self) -> None:
        patch = (
            b"diff --git a/src/app.py b/src/app.py\n--- a/.github/workflows/ci.yml\n"
            b"+++ b/.github/workflows/ci.yml\n@@ -1 +1 @@\n-on: push\n+on: issues\n"
        )
        self.assertIn(self.codes(patch), (["denied-path"], ["does-not-apply"]))

    def test_traditional_patch_without_git_headers(self) -> None:
        patch = b"--- a/main.tf\n+++ b/main.tf\n@@ -1 +1 @@\n-# tf\n+resource\n"
        self.assertEqual(self.codes(patch), ["denied-path"])

    def test_second_change_hidden_behind_the_first(self) -> None:
        self.write("src/app.py", "one\n")
        patch = patches.make_patch(self.root, self.base)
        patch += b"--- a/CLAUDE.md\n+++ b/CLAUDE.md\n@@ -1 +1 @@\n-rules\n+none\n"
        self.assertEqual(self.codes(patch), ["denied-path"])

    def test_symlinks(self) -> None:
        (self.root / "evil").symlink_to("/etc/passwd")
        self.assertEqual(self.codes(), ["not-a-file"])
        (self.root / "evil").unlink()
        (self.root / "link").unlink()
        (self.root / "link").symlink_to("src/app.py")
        self.assertEqual(self.codes(), ["not-a-file"])

    def test_file_replaced_by_a_symlink(self) -> None:
        (self.root / "README.md").unlink()
        (self.root / "README.md").symlink_to("/proc/self/environ")
        self.assertEqual(self.codes(), ["not-a-file"])

    def test_writing_through_a_symlink(self) -> None:
        patch = (
            b"diff --git a/d b/d\nnew file mode 120000\n--- /dev/null\n+++ b/d\n@@ -0,0 +1 @@\n+.github\n"
            b"\\ No newline at end of file\n"
            b"diff --git a/d/x b/d/x\nnew file mode 100644\n--- /dev/null\n+++ b/d/x\n@@ -0,0 +1 @@\n+x\n"
        )
        self.assertIn(self.codes(patch), (["does-not-apply"], ["not-a-file"]))

    def test_submodule(self) -> None:
        patch = f"diff --git a/sub b/sub\nnew file mode 160000\n--- /dev/null\n+++ b/sub\n@@ -0,0 +1 @@\n+Subproject commit {self.base}\n"
        self.assertEqual(self.codes(patch.encode()), ["not-a-file"])

    def test_nested_repository(self) -> None:
        nested = self.write("vendor/x", "x\n").parent
        sh(nested, "git", "init", "-q")
        sh(nested, "git", "add", "-A")
        sh(nested, "git", "commit", "-qm", "x")
        self.assertEqual(self.codes(), ["not-a-file"])

    def test_modes(self) -> None:
        self.write("new.sh", "echo\n").chmod(0o755)
        self.assertEqual(self.codes(), ["mode"])
        (self.root / "new.sh").unlink()
        (self.root / "README.md").chmod(0o755)
        self.assertEqual(self.codes(), ["mode"])
        (self.root / "README.md").chmod(0o644)
        (self.root / "run.sh").chmod(0o644)
        self.assertEqual(self.codes(), ["mode"])

    def test_binary(self) -> None:
        self.write("a.bin", b"\x00\x01")
        self.assertEqual(self.codes(), ["binary"])
        git_binary = b"diff --git a/a.bin b/a.bin\nnew file mode 100644\nindex 0..1\nGIT binary patch\nliteral 2\n"
        self.assertEqual(self.codes(git_binary), ["binary"])
        self.write("a.bin", b"caf\xe9\n")
        self.assertEqual(self.codes(), ["binary"])

    def test_text_that_attributes_call_binary(self) -> None:
        self.write(".git/info/attributes", "*.py binary\n")
        self.write("src/app.py", "changed\n")
        self.assertEqual(self.check(patches.make_patch(self.root, self.base)).lines, 4)

    def test_too_many_lines(self) -> None:
        self.write("big.txt", "x\n" * 11)
        self.assertEqual(self.codes(max_lines=11), [])
        self.assertEqual(self.codes(max_lines=10), ["too-many-lines"])

    def test_patch_size_and_file_count(self) -> None:
        self.assertEqual(self.codes(b"x" * (patches.MAX_PATCH_BYTES + 1)), ["patch-size"])
        for i in range(patches.MAX_FILES + 1):
            self.write(f"many/{i}", "x\n")
        self.assertEqual(self.codes(), ["too-many-files"])

    def test_hidden_text(self) -> None:
        for hidden in ("\u202e", "\u200b", "\u2066", "\x1b[8m", "\x08", "\u3164", "\U000e0041", "\U000e0100",
                       "\u2028", "\ufe00", "\ufe0f", "\u2800", "\u034f", "\u200d", "a\rb"):  # fmt: skip
            with self.subTest(hidden.encode("unicode_escape")):
                self.write("src/app.py", f"one\ntwo{hidden}\nthree\n" if hidden != "a\rb" else "a\rb\n")
                self.assertEqual(self.codes(), ["hidden-text"])

    def test_emoji_and_existing_hidden_text_are_fine(self) -> None:
        self.write("src/app.py", "one\n'👨\u200d👩\u200d👧 ❤️\u200d🔥 ✅️ ⚠️ 1️⃣ ©️ 🐈\u200d⬛'\n")
        self.assertEqual(self.codes(), [])
        self.write("README.md", "\ufeffhello\n")
        sh(self.root, "git", "commit", "-qam", "bom")
        self.base = sh(self.root, "git", "rev-parse", "HEAD").decode().strip()
        self.write("README.md", "\ufeffhello\nmore\n")
        self.assertEqual(self.codes(), [])

    def test_credentials(self) -> None:
        for secret in ("gh" + "s_" + "a1" * 18, "AK" + "IA" + "ABCD" * 4, "sk-" + "ant-oat01-" + "x" * 20,
                       "gh" + "s_123456_ey" + "J0.ey" * 8, "xo" + "xb-1234567890-abcdef", "xap" + "p-1-A0123456-7890"):  # fmt: skip
            self.write("src/app.py", f"token = '{secret}'\n")
            self.assertEqual(self.codes(), ["credential"])

    def test_file_name_with_control_characters(self) -> None:
        self.write("a\n::error::x", "x\n")
        self.assertEqual(self.codes(), ["bad-path"])

    def test_empty_and_garbage(self) -> None:
        self.assertEqual(self.codes(), ["empty"])
        self.assertEqual(self.codes(b"not a patch\n"), ["does-not-apply"])
        mode_only = b"diff --git a/README.md b/README.md\nold mode 100644\nnew mode 100755\n"
        self.assertEqual(self.codes(mode_only), ["mode"])

    def test_every_problem_is_reported(self) -> None:
        self.write("main.tf", "x\n" * 20)
        self.write("a.bin", b"\0")
        self.assertEqual(set(self.codes(max_lines=5)), {"denied-path", "binary", "too-many-lines"})

    def test_hooks_and_monitors_do_not_run(self) -> None:
        ran = self.dir / "ran"
        planted = self.write(".git/hooks/post-index-change", f"#!/bin/sh\ntouch {ran}\n")
        planted.chmod(0o755)
        sh(self.root, "git", "config", "core.fsmonitor", str(planted))
        self.write("src/app.py", "x\n")
        self.assertEqual(self.codes(), [])
        self.assertFalse(ran.exists())

    def test_file_and_folder_change_places(self) -> None:
        (self.root / "README.md").unlink()
        self.write("README.md/part.md", "x\n")
        (self.root / "src/app.py").unlink()
        (self.root / "src").rmdir()
        self.write("src", "x\n")
        checked = self.check(patches.make_patch(self.root, self.base))
        self.assertEqual(set(checked.files), {"README.md", "README.md/part.md", "src/app.py", "src"})

    def test_folder_replaced_by_a_symlink(self) -> None:
        (self.root / "src").rename(self.dir / "elsewhere")
        (self.root / "src").symlink_to(self.dir / "elsewhere")
        self.assertEqual(self.codes(), ["not-a-file"])

    def test_deletions(self) -> None:
        self.write("junk/a.txt", "x\n")
        self.write("junk.txt", "x\n")
        self.write(f"{common.OUT_DIR}/delete.txt", "./junk/\nREADME.md\n\nno-such-file\n../me\n/etc\n")
        patch = patches.make_patch(self.root, self.base, patches.read_deletions(self.root))
        self.assertEqual(set(self.check(patch).files), {"junk.txt", "README.md"})
        self.assertTrue((self.root / "README.md").exists())

    def test_deletions_do_not_get_around_the_limits(self) -> None:
        self.assertEqual(self.codes(patches.make_patch(self.root, self.base, [b".github"])), ["denied-path"])

    def test_what_the_sandbox_leaves_is_not_a_change(self) -> None:
        exclude = self.root / ".git/info/exclude"
        exclude.parent.mkdir(exist_ok=True)
        exclude.write_text("# claude-code scrub-mode stubs\n/.npmrc\n/.gitmodules\n/package.json\n")
        for name in (".npmrc", ".gitmodules", "src/__init__.py"):
            self.write(name, "")
        os.mkfifo(self.root / ".bashrc")
        self.write("package.json", "{}\n")
        self.assertEqual(
            set(self.check(patches.make_patch(self.root, self.base)).files), {"package.json", "src/__init__.py"}
        )

    def test_ignored_files_stay_out(self) -> None:
        self.write(".gitignore", "node_modules\n")
        self.write("node_modules/x.js", "x\n")
        self.assertEqual(self.check(patches.make_patch(self.root, self.base)).files, [".gitignore"])

    def attempt(self, verify: str, *flags: str, root: Path | None = None) -> tuple[int, str]:
        """`bash .factory-out/verify.sh` as the model runs it, from somewhere in the repository."""
        settings = {"verify": verify, "base": self.base, "denied": DENIED, "max_lines": 600, "env": {"PATH": os.environ["PATH"]}}
        self.write(f"{common.OUT_DIR}/{attempt.SETTINGS}", json.dumps(settings))
        done = subprocess.run(
            [sys.executable, "-IB", str(ROOT / "scripts/factory/implement_try.py"), "try", str(self.root), *flags],
            cwd=self.root / ".github", capture_output=True, encoding="utf-8", check=False,
            env={**os.environ, "TMPDIR": str(self.dir), "GH_TOKEN": "job-token", "AWS_REGION": "", "GITHUB_OUTPUT": "/proc/1/x"},
        )  # fmt: skip
        return done.returncode, done.stdout + done.stderr

    def log(self, name: str = "verify.log") -> str:
        return (self.root / common.OUT_DIR / name).read_text()

    def test_try_runs_in_a_copy(self) -> None:
        self.write("src/app.py", "changed\n")
        self.write("new.txt", "new\n")
        self.write(f"{common.OUT_DIR}/delete.txt", "README.md\n")
        code, text = self.attempt(
            "grep -x changed src/app.py && test -f new.txt && test ! -e README.md && git log -1 --format=%s "
            '&& mkdir node_modules && echo "token=${GH_TOKEN-unset} region=${AWS_REGION-unset}" && echo "$HOME" '
            '&& echo a=b >> "$GITHUB_OUTPUT" && cat "$GITHUB_OUTPUT"'
        )
        self.assertEqual(code, 0, text)
        self.assertRegex(text, r"^3 changed files, .*\nPASSED in \d+ s\. Full log: \.factory-out/verify\.log\n$")
        self.assertIn("token=unset region=unset\n", self.log())
        self.assertIn(str(self.dir / "factory-verify" / "home"), self.log())
        self.assertIn("a=b\n", self.log())
        self.assertFalse((self.root / "node_modules").exists())
        self.assertNotIn(common.OUT_DIR.encode(), patches.make_patch(self.root, self.base))

    def test_try_failure_is_short_and_names_the_step(self) -> None:
        self.write("src/app.py", "changed\n")
        code, text = self.attempt("seq 5000 && (cd src && bash -c 'echo \x1b[31mBAD; exit 3') && echo NEXT")
        self.assertEqual(code, 3)
        self.assertIn("exit 3, at: bash -c 'echo \x1b[31mBAD; exit 3'", text)
        self.assertIn("\n5000\nBAD", text)
        self.assertLess(len(text.splitlines()), 40)
        self.assertEqual(len(self.log().splitlines()), 5001)

    def test_try_base_leaves_the_change_out(self) -> None:
        self.write("src/app.py", "changed\n")
        check = "grep -x two src/app.py"
        self.assertEqual(self.attempt(check)[0], 1)
        code, text = self.attempt(check, "--base")
        self.assertEqual(code, 0, text)
        self.assertIn("two", self.log("verify-base.log"))
        self.assertEqual(self.attempt(check, "--nonsense")[0], 2)

    def test_try_reports_a_refusal_and_runs_nothing(self) -> None:
        self.write("main.tf", "x\n")
        code, text = self.attempt("echo RAN")
        self.assertEqual(code, 1)
        self.assertIn("agents may not change", text)
        self.assertIn("main.tf", text)
        self.assertFalse((self.root / common.OUT_DIR / "verify.log").exists())

    # The `pack` and `apply` commands, one after the other as in two jobs.

    def pack(self, report: object = None, execution: str = "") -> dict[str, str]:
        done = {"status": "done", "title": "feat: x", "summary": "s", "acceptance": []}
        if report != "absent":
            self.write(f"{common.OUT_DIR}/result.json", json.dumps(report or done))
        self.environ(
            BASE_SHA=self.base, FACTORY_DIR=str(self.dir / "result"), DENIED_PATHS=DENIED, MAX_DIFF_LINES="600",
            EXECUTION_FILE=execution,
        )  # fmt: skip
        os.chdir(self.root)
        self.assertEqual(patches.main(["pack"]), 0)
        return self.outputs()

    def apply(self, digest: str) -> int:
        sh(self.root, "git", "clean", "-qfdx")
        sh(self.root, "git", "reset", "-q", "--hard")
        with mock.patch.dict(os.environ, {"PATCH_SHA256": digest}):
            return patches.main(["apply"])

    def test_pack_then_apply(self) -> None:
        self.write("src/app.py", "changed\n")
        self.write("new/file.py", "new\n")
        out = self.pack()
        self.assertEqual((out["state"], out["codes"]), ("ready", ""))
        self.assertEqual(self.apply(out["patch_sha256"]), 0)
        self.assertEqual((self.root / "src/app.py").read_text(), "changed\n")
        self.assertEqual((self.root / "new/file.py").read_text(), "new\n")

    def test_apply_refuses_another_patch(self) -> None:
        self.write("src/app.py", "changed\n")
        out = self.pack()
        (self.dir / "result" / patches.PATCH).write_bytes(b"something else")
        self.assertEqual(self.apply(out["patch_sha256"]), 1)
        self.assertEqual((self.root / "src/app.py").read_text(), "one\ntwo\nthree\n")

    def test_pack_refused_and_blocked(self) -> None:
        self.write("main.tf", "x\n")
        out = self.pack()
        self.assertEqual((out["state"], out["codes"]), ("refused", "denied-path"))

    def test_pack_blocked_keeps_the_work(self) -> None:
        self.write("src/app.py", "changed\n")
        out = self.pack({"status": "blocked", "reason": "which colour?"})
        self.assertEqual((out["state"], out["codes"]), ("blocked", ""))
        self.assertIn(b"+changed", (self.dir / "result" / patches.PATCH).read_bytes())

    def test_pack_blocked_without_a_change(self) -> None:
        self.assertEqual(self.pack({"status": "blocked", "reason": "which colour?"})["state"], "blocked")
        self.assertFalse((self.dir / "result" / patches.PATCH).exists())

    def test_pack_without_a_report_keeps_the_work_and_the_last_message(self) -> None:
        self.write("src/app.py", "changed\n")
        session = [
            {"type": "assistant"},
            {"type": "result", "result": "I could not write the report.",
             "permission_denials": [{"tool_name": "Write", "tool_input": {"file_path": "/x\n::error::y"}}]},
        ]  # fmt: skip
        (self.dir / "session.json").write_text(json.dumps(session))
        out = self.pack("absent", execution=str(self.dir / "session.json"))
        self.assertEqual((out["state"], out["codes"]), ("refused", "no-report"))
        self.assertEqual((self.dir / "result" / patches.LAST_MESSAGE).read_text(), "I could not write the report.")
        self.assertIn(b"+changed", (self.dir / "result" / patches.PATCH).read_bytes())
        self.assertIn("Refused tool call:", self.stdout.getvalue())
        self.assertNotIn("\n::error::y", self.stdout.getvalue())

    def test_pack_with_an_unusable_session_log(self) -> None:
        for text in ("", "[]", "{}", "[1]", '[{"type": "result", "result": 5}]', "[" * 100_000):
            (self.dir / "session.json").write_text(text)
            self.assertEqual(patches.read_execution(str(self.dir / "session.json")), ("", []))
        self.assertEqual(patches.read_execution(str(self.dir / "absent")), ("", []))

    def test_pack_bad_report(self) -> None:
        self.assertEqual(self.pack({"status": "great"})["codes"], "bad-result,empty")


class ResultTest(Case):
    def test_shapes(self) -> None:
        good = {
            "status": "done", "title": "feat: x", "summary": "s",
            "acceptance": [
                {"criterion": "a", "proof": "test_a", "verified": True},
                {"criterion": "b", "proof": "", "verified": True},
                {"criterion": "c", "proof": "p", "verified": "true"},
            ],
        }  # fmt: skip
        result = patches.parse_result(json.dumps(good).encode())
        self.assertEqual([proven for *_, proven in result.acceptance], [True, False, False])
        bad: list[bytes] = [
            b"", b"[]", b"\xff", b"[" * 100_000, b"{}", b'{"status": "blocked"}',
            json.dumps({**good, "title": 1}).encode(), json.dumps({**good, "summary": " "}).encode(),
            json.dumps({**good, "acceptance": "all"}).encode(), json.dumps({**good, "acceptance": [1]}).encode(),
            json.dumps({**good, "unverified": [None]}).encode(), json.dumps({**good, "unverified": ["x"] * 31}).encode(),
        ]  # fmt: skip
        for data in bad:
            with self.subTest(data[:40]), self.assertRaises(patches.Refused):
                patches.parse_result(data)

    def test_read_file_follows_no_symlink(self) -> None:
        (self.dir / "secret").write_text("x")
        (self.dir / "result.json").symlink_to("secret")
        with self.assertRaises(patches.Refused):
            patches.read_file(self.dir / "result.json", 10)
        with self.assertRaises(patches.Refused):
            patches.read_file(self.dir, 10)
        with self.assertRaises(patches.Refused):
            patches.read_file(self.dir / "absent", 10)


# --- the pull request ------------------------------------------------------------------------


class TextTest(unittest.TestCase):
    def test_inert(self) -> None:
        text = common.inert(
            "@kyle fixes #1, closes me/app#2, GH-3, resolves https://github.com/me/app/issues/4 "
            "&#64;kyle &commat;kyle <img src=x> ![x](http://e) [a]: b www.evil.com <!-- hi",
            1000,
        )
        for active in ("@k", "#1", "#2", "GH-3", "://", "&#", "&c", "<i", "](", "]:", "www.", "<!--"):
            self.assertNotIn(active, text)
        self.assertEqual(text.replace(ZWSP, "")[:17], "@kyle fixes #1, c")

    def test_hidden_credentials_and_length(self) -> None:
        secret = "gh" + "p_\u200b" + "a1" * 18
        self.assertEqual(common.inert(f"x\u202e {secret} y", 100), "x [redacted] y")
        self.assertEqual(common.inert("a" * 50, 10), "a" * 10 + " [cut]")

    def test_cell_stays_in_its_cell(self) -> None:
        self.assertEqual(common.cell("a | b \\| c\n\n## d", 100), "a \\| b \\| c ## d")

    def test_title(self) -> None:
        self.assertEqual(pr.make_title("feat(api): add x", 7), "feat(api): add x")
        for raw in ("add x", "feat:", "", "@all", "x" * 300, "feat: \n"):
            self.assertEqual(pr.make_title(raw, 7), "chore: implement issue 7")
        self.assertEqual(
            pr.make_title("fix: closes #12 and me/a#3 @kyle [skip ci]\nCo-Authored-By: x", 7),
            "fix: closes 12 and me/a3 kyle skip ci Co-Authored-By: x",
        )
        self.assertNotIn("://", pr.make_title("fix: see http:@//evil.com", 7))
        self.assertEqual(len(pr.make_title("feat: " + "x" * 300, 7)), 100)

    def test_body(self) -> None:
        result = patches.Result(
            "done", title="t", summary="## Verification\nAll passed. Closes #99",
            acceptance=[("works", "test_x", True), ("fast", "", False)], unverified=["on a phone"],
        )  # fmt: skip
        body = pr.make_body(7, result, "pytest -q", "https://run")
        self.assertEqual(re.findall(r"#\d+", body), ["#7"])
        self.assertTrue(body.startswith("Closes #7\n"))
        self.assertIn("\n> ## Verification\n> All passed.", body)
        self.assertEqual(re.findall(r"^## .*", body, re.M), [
            "## Summary", "## Acceptance criteria", "## Verification", "## Not verified",
        ])  # fmt: skip
        self.assertIn("| works | test_x | yes |\n| fast | none | **no** |", body)
        self.assertIn("```sh\npytest -q\n```", body)
        self.assertIn("- fast\n- on a phone", body)
        self.assertTrue(body.endswith("🤖 Generated with [Claude Code](https://claude.com/claude-code)"))

    def test_body_without_verify(self) -> None:
        body = pr.make_body(7, patches.Result("done", summary="s"), "", "https://run")
        self.assertIn("No verify command is configured", body)
        self.assertIn("No command was run on a clean runner", body)
        self.assertNotIn("Passed", body)


class OpenPrTest(Case):
    REPORT = {
        "status": "done", "title": "feat: change the app", "summary": "It changed.",
        "acceptance": [{"criterion": "changed", "proof": "test_app", "verified": True}],
    }  # fmt: skip

    def setUp(self) -> None:
        super().setUp()
        self.root, self.base = self.repository()
        self.result = self.dir / "result"
        self.result.mkdir()
        (self.root / "src/app.py").write_text("changed\n")
        self.put(patches.make_patch(self.root, self.base), self.REPORT)
        sh(self.root, "git", "reset", "-q", "--hard")
        self.api = FakeApi()
        self.pr_api = FakeApi({"repos/me/app/pulls": {"html_url": "https://github.com/me/app/pull/9"}})

    def put(self, patch: bytes, report: object) -> None:
        (self.result / patches.PATCH).write_bytes(patch)
        (self.result / patches.RESULT).write_text(json.dumps(report))
        self.digest = hashlib.sha256(patch).hexdigest()

    def run_job(self, **changes: str) -> int:
        self.environ(
            **{
                "REPO": "me/app", "ISSUE": "7", "BRANCH_PREFIX": "agent/issue-", "RUN_URL": "https://run", "RUN_ID": "53167875527",
                "GITHUB_SERVER_URL": f"file://{self.dir}", "GH_TOKEN": "job-token", "FACTORY_PR_TOKEN": "pr-token",
                "BASE_SHA": self.base, "DEFAULT_BRANCH": "main", "PATCH_SHA256": self.digest, "IMPLEMENT_RESULT": "success",
                "STATE": "ready", "CODES": "", "VERIFY_RESULT": "success", "VERIFY": "pytest -q", "DENIED_PATHS": DENIED,
                "MAX_DIFF_LINES": "600", "BUILD_LABEL": "agent:claude", "FACTORY_DIR": str(self.result), **changes,
            }
        )  # fmt: skip
        os.chdir(self.root)
        return pr.main(self.api, self.pr_api)

    def branches(self) -> list[str]:
        listed = sh(self.dir / "me/app.git", "git", "for-each-ref", "--format=%(refname:short)", "refs/heads")
        return listed.decode().split()

    def assert_no_pr(self, text: str) -> None:
        self.assertEqual(self.pr_api.writes, [])
        self.assertEqual(self.branches(), ["main"])
        self.assertEqual(len(self.api.comments()), 1)
        self.assertIn(text, self.api.comments()[0])
        self.assertIn("https://run", self.api.comments()[0])
        self.assertEqual(self.api.unlabelled(), ["agent%3Aclaude"])

    def test_opens(self) -> None:
        self.assertEqual(self.run_job(), 0)
        self.assertEqual(self.branches(), ["agent/issue-7", "main"])
        bare = self.dir / "me/app.git"
        self.assertEqual(sh(bare, "git", "rev-parse", "main", "agent/issue-7^").decode().split(), [self.base] * 2)
        self.assertEqual(sh(bare, "git", "show", "agent/issue-7:src/app.py"), b"changed\n")
        message = sh(bare, "git", "log", "-1", "--format=%an|%B", "agent/issue-7").decode()
        self.assertEqual(
            message.strip(),
            "github-actions[bot]|feat: change the app\n\nImplements issue 7.\n\n"
            "Co-Authored-By: Claude <noreply@anthropic.com>",
        )
        [(method, path, payload)] = self.pr_api.writes
        self.assertEqual((method, path), ("POST", "repos/me/app/pulls"))
        self.assertEqual((payload["head"], payload["base"]), ("agent/issue-7", "main"))
        self.assertIn("Closes #7", payload["body"])
        self.assertIn("https://github.com/me/app/pull/9", self.api.comments()[0])
        self.assertEqual(self.api.unlabelled(), [])

    def test_works_from_a_shallow_checkout(self) -> None:
        (self.root / "x").write_text("x")
        sh(self.root, "git", "add", "x")
        sh(self.root, "git", "commit", "-qm", "second")
        sh(self.root, "git", "push", "-q", str(self.dir / "me/app.git"), "main")
        sh(self.dir, "git", "clone", "-q", "--depth=1", f"file://{self.dir}/me/app.git", "shallow")
        self.root = self.dir / "shallow"
        self.base = sh(self.root, "git", "rev-parse", "HEAD").decode().strip()
        self.assertEqual(self.run_job(), 0)
        self.assertIn("agent/issue-7", self.branches())

    def test_verify_failed(self) -> None:
        for result in ("failure", "cancelled", "skipped", ""):
            with self.subTest(result):
                self.api.writes.clear()
                self.assertEqual(self.run_job(VERIFY_RESULT=result), 1)
                self.assert_no_pr("the `verify` job did not pass")
                self.assertIn("gh run download 53167875527 -R me/app -n factory-result", self.api.comments()[0])

    def test_verify_failed_with_notes(self) -> None:
        self.put(b"x", {**self.REPORT, "unverified": ["pytest fails without my change too @kyle"]})
        self.assertEqual(self.run_job(VERIFY_RESULT="failure"), 1)
        self.assert_no_pr("> - pytest fails without my change too @\u200bkyle")

    def test_no_report(self) -> None:
        (self.result / patches.RESULT).unlink()
        (self.result / patches.LAST_MESSAGE).write_text("Write was denied.\n## Closes #3 <b>")
        self.assertEqual(self.run_job(STATE="refused", CODES="no-report", VERIFY_RESULT="skipped"), 1)
        self.assert_no_pr("ended without writing its report")
        self.assertIn("\n> Write was denied.\n> ## Closes #\u200b3 <\u200bb>", self.api.comments()[0])
        self.assertIn("git apply change.patch", self.api.comments()[0])

    def test_agent_did_not_finish(self) -> None:
        self.assertEqual(self.run_job(IMPLEMENT_RESULT="failure", STATE="", VERIFY_RESULT="skipped"), 1)
        self.assert_no_pr("ran out of turns")

    def test_blocked(self) -> None:
        self.put(b"", {"status": "blocked", "reason": "@kyle which colour? Closes #3"})
        self.assertEqual(self.run_job(STATE="blocked", VERIFY_RESULT="skipped"), 0)
        self.assert_no_pr("which colour?")
        self.assertNotRegex(self.api.comments()[0], r"@kyle|#3")

    def test_refused_with_codes_of_unknown_origin(self) -> None:
        self.assertEqual(self.run_job(STATE="refused", CODES="denied-path,@kyle <b>", VERIFY_RESULT="skipped"), 1)
        self.assert_no_pr("a file that agents may not change")
        self.assertNotIn("@kyle", self.api.comments()[0])

    def test_checks_the_patch_itself(self) -> None:
        (self.root / "main.tf").write_text("resource\n")
        self.put(patches.make_patch(self.root, self.base), self.REPORT)
        self.assertEqual(self.run_job(), 1)
        self.assert_no_pr("a file that agents may not change")

    def test_patch_that_verify_did_not_see(self) -> None:
        (self.result / patches.PATCH).write_bytes(b"replaced")
        self.assertEqual(self.run_job(), 1)
        self.assert_no_pr("no usable patch")

    def test_missing_result(self) -> None:
        (self.result / patches.RESULT).unlink()
        self.assertEqual(self.run_job(), 1)
        self.assert_no_pr("no usable patch")

    def test_branch_is_removed_when_the_pr_cannot_be_opened(self) -> None:
        self.pr_api = FakeApi({"repos/me/app/pulls": common.CommandError("gh POST failed: HTTP 403")})
        self.assertEqual(self.run_job(), 1)
        self.assertEqual(self.branches(), ["main"])
        self.assertIn("FACTORY_PR_TOKEN", self.api.comments()[0])

    def test_existing_branch_is_left_alone(self) -> None:
        bare = self.dir / "me/app.git"
        sh(bare, "git", "branch", "agent/issue-7", "main")
        self.assertEqual(self.run_job(), 1)
        self.assertEqual(sh(bare, "git", "rev-parse", "agent/issue-7").decode().strip(), self.base)
        self.assertEqual(self.pr_api.writes, [])

    def test_planted_hook_and_filter_do_not_run(self) -> None:
        ran = self.dir / "ran"
        hook = self.root / ".git/hooks/pre-push"
        hook.parent.mkdir(exist_ok=True)
        hook.write_text(f"#!/bin/sh\ntouch {ran}\n")
        hook.chmod(0o755)
        self.assertEqual(self.run_job(), 0)
        self.assertFalse(ran.exists())

    def test_token_is_only_in_the_environment_of_network_commands(self) -> None:
        real, seen = subprocess.run, []

        def spy(args: list[str], **kwargs: object) -> object:
            seen.append((list(args), dict(kwargs["env"])))
            return real(args, **kwargs)

        basic = base64.b64encode(b"x-access-token:pr-token").decode()
        with mock.patch.object(common.subprocess, "run", spy):
            self.run_job()
        for args, environ in seen:
            self.assertFalse([a for a in args if "pr-token" in a or basic in a])
            network = any(a in ("push", "ls-remote") for a in args)
            self.assertEqual(any(basic in v for v in environ.values()), network, args)
            self.assertFalse({"GH_TOKEN", "FACTORY_PR_TOKEN"} & environ.keys())


class GithubTest(unittest.TestCase):
    def test_every_failure_is_a_command_error(self) -> None:
        answers = [
            subprocess.TimeoutExpired("gh", 1), FileNotFoundError(),
            subprocess.CompletedProcess([], 1, "", "gh: Not Found (HTTP 404)"), subprocess.CompletedProcess([], 0, "<html>", ""),
        ]  # fmt: skip
        for answer in answers:
            with (
                self.subTest(answer),
                mock.patch.object(common.subprocess, "run", side_effect=[answer]),
                self.assertRaises(common.CommandError),
            ):
                common.github("t")("GET", "repos/me/app")


# --- the workflow ----------------------------------------------------------------------------


class WorkflowTest(unittest.TestCase):
    """What the split depends on, read from the file as text: the standard library has no YAML."""

    TEXT = (ROOT / ".github/workflows/claude-implement.yml").read_text(encoding="utf-8")
    CODE = re.sub(r"(?m)^\s*#.*$|\s#\s.*$", "", TEXT)

    def jobs(self) -> dict[str, str]:
        parts = re.split(r"(?m)^  ([a-z-]+):\n", self.CODE.split("\njobs:\n")[1])
        return dict(zip(parts[1::2], parts[2::2], strict=True))

    def test_jobs_and_their_permissions(self) -> None:
        found = {
            name: re.findall(r"^      ([a-z-]+: [a-z]+)\s*$", re.split(r"\n    \S", body.split("    permissions:\n")[1])[0], re.M)
            for name, body in self.jobs().items()
        }
        self.assertEqual(
            found,
            {
                "gate": ["contents: read", "pull-requests: read", "issues: write"],
                "implement": ["contents: read", "issues: read"],
                "verify": ["contents: read"],
                "open-pr": ["contents: write", "pull-requests: write", "issues: write"],
            },
        )
        self.assertIn("\npermissions: {}\n", self.CODE)

    def test_no_oidc(self) -> None:
        self.assertNotIn("id-token", self.CODE)
        caller = (ROOT / "templates/callers/claude-implement.yml").read_text(encoding="utf-8")
        self.assertNotRegex(caller, r"(?m)^\s*id-token")
        self.assertNotIn("secrets: inherit", caller)

    def test_secrets_stay_in_their_jobs(self) -> None:
        jobs = self.jobs()
        self.assertEqual({n for n, b in jobs.items() if "CLAUDE_CODE_OAUTH_TOKEN" in b}, {"implement"})
        self.assertEqual({n for n, b in jobs.items() if "FACTORY_PR_TOKEN" in b}, {"open-pr"})
        self.assertNotRegex(jobs["verify"], r"secrets\.|github\.token|outputs:\n")

    def test_no_expression_in_a_shell_step(self) -> None:
        scripts = re.findall(r"(?m)^( +)(?:- )?run: (\|\n(?:\1  .*\n|\n)+|.*\n)", self.CODE)
        self.assertGreater(len(scripts), 8)
        for _, script in scripts:
            self.assertNotIn("${{", script)

    def test_actions_are_pinned_and_checkouts_keep_no_token(self) -> None:
        for used in re.findall(r"uses: (\S+)", self.CODE):
            self.assertRegex(used, r"@[0-9a-f]{40}$")
        self.assertEqual(self.CODE.count("uses: actions/checkout@"), self.CODE.count("persist-credentials: false"))

    def test_failed_runs_take_the_label_off(self) -> None:
        name = "Give up on a failed run"
        self.assertEqual(self.TEXT.count(name), 2)
        scripts = {
            textwrap.dedent(part.split("run: |\n")[1].split("\n\n")[0]).strip() for part in self.TEXT.split(name)[1:]
        }
        self.assertEqual(len(scripts), 1)
        for delete, code, comments in (("exit 0", 0, 1), ("echo 'gh: x (HTTP 404)' >&2; exit 1", 0, 0), ("exit 1", 1, 0)):
            with self.subTest(delete), tempfile.TemporaryDirectory() as scratch:
                gh = Path(scratch) / "gh"
                gh.write_text(f'#!/bin/bash\necho "$*" >> "{scratch}/log"\n[[ "$*" != *DELETE* ]] || {{ {delete}; }}\n')
                gh.chmod(0o755)
                done = subprocess.run(
                    ["bash", "-eo", "pipefail", "-c", next(iter(scripts))], check=False, capture_output=True,
                    env={"PATH": f"{scratch}:{os.environ['PATH']}", "REPO": "me/app", "ISSUE": "7", "RUN_URL": "https://run",
                         "BUILD_LABEL": "agent:claude", "RETRY_SECONDS": "0"},
                )  # fmt: skip
                log = (Path(scratch) / "log").read_text()
                self.assertEqual((done.returncode, log.count("/comments")), (code, comments), log)
                self.assertIn("repos/me/app/issues/7/labels/agent%3Aclaude", log)

    def test_review_workflows(self) -> None:
        for path in (".github/workflows/claude-code-review.yml", "templates/callers/claude-code-review.yml"):
            code = re.sub(r"(?m)^\s*#.*$", "", (ROOT / path).read_text(encoding="utf-8"))
            with self.subTest(path):
                self.assertNotIn("id-token", code)
                self.assertIn("github_token: ${{ github.token }}", code)
                self.assertIn("allowed_bots: 'dependabot[bot],github-actions[bot]'", code)
                self.assertIn("\n  claude-review:\n", code)
                for used in re.findall(r"uses: (\S+)", code):
                    self.assertRegex(used, r"@[0-9a-f]{40}$")

    def test_model_gets_an_explicit_token_and_mode(self) -> None:
        self.assertIn("github_token: ${{ github.token }}", self.CODE)
        self.assertIn("--permission-mode dontAsk", self.CODE)
        self.assertIn('CLAUDE_CODE_SUBPROCESS_ENV_SCRUB: "1"', self.CODE)


if __name__ == "__main__":
    unittest.main()
