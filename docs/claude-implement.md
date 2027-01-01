# claude-implement: issue to pull request

Adding the build label to an issue starts [`claude-implement.yml`](../.github/workflows/claude-implement.yml).
The result is one pull request, or one comment that says why there is none. It never merges or deploys.

| Job | Runs | Token | What it does |
|---|---|---|---|
| `gate` | script | `issues: write`, rest read | Refuses an issue that must not be built now |
| `implement` | the model | read-only | Changes files and writes a report. A script packs both |
| `verify` | the model's code | `contents: read` | Applies the patch on a clean runner and runs `verify` |
| `open-pr` | script | write | Checks the patch again, pushes one branch, opens the PR, comments |

These job names appear in status checks. Renaming one is a breaking change.

## Set up a repository

1. Copy [`templates/callers/claude-implement.yml`](../templates/callers/claude-implement.yml) and replace the tokens.
   Copy [`templates/ISSUE_TEMPLATE/agent-task.yml`](../templates/ISSUE_TEMPLATE/agent-task.yml).
2. Create the labels `agent:claude`, `needs-grooming`, `size:L` and `risk:high`.
3. Set the secret `CLAUDE_CODE_OAUTH_TOKEN`. Runs bill the Claude subscription.
4. Turn on Settings > Actions > General > *Allow GitHub Actions to create and approve pull requests*.
   `github-actions[bot]` opens the PR, and its checks wait until you click "Approve workflows to run".

   To skip that click you can set `FACTORY_PR_TOKEN`: a fine-grained token for this one repository with *Contents*
   and *Pull requests* set to read and write. **Leave it unset** unless the repository's `pull_request` workflows
   hold no secret and no AWS role, because they then run the model's code unseen (see "CI on the pull request"). The
   PR belongs to the token's owner, who cannot approve it where a ruleset requires an approval.
5. Let the review workflow accept the bot: `allowed_bots: 'dependabot[bot],github-actions[bot]'`, as in
   [`templates/callers/claude-code-review.yml`](../templates/callers/claude-code-review.yml).

`verify` starts on a clean `ubuntu-24.04` runner, so it installs what it needs, for example
`pip install -e '.[dev]' && pytest -q`. Python comes from `.python-version` or is 3.13; Node comes from `.nvmrc` or
`.node-version`, or is the runner's own. Both are read from the repository root only.

The model runs the same command through `.factory-out/verify.sh`, in a copy of its change outside the working tree
([`implement_try.py`](../scripts/factory/implement_try.py)). There is no `sudo` and no Docker there, so a command that
needs either passes only in `verify`. In both places the command gets the environment of a fresh runner step and a home
folder of its own, without this workflow's variables and without empty ones. Set what it needs in the command itself.

Inputs and defaults are described in the workflow file.
In `extra-allowed-tools`, avoid rules with a relative path such as `Edit(./x/**)`: they follow the `cd` of the model's
shell.

### Before you add the label

**Read the issue's raw source if you did not write it**: `gh issue view <n>`. Your label vouches for that text, and the
model sees more than the rendered page shows. HTML comments and invisible characters are removed, but GitHub also
hides unknown tags, attributes and link targets, and those reach the model.

Some work cannot be done here; the agent reports it as blocked. Its sandbox does not let it write `.npmrc`,
`bunfig.toml` and similar tool settings in the repository root, or install packages there, so it cannot regenerate a
lock file in the root.

## When there is no pull request

Every such run removes the build label and leaves one comment. Fix the cause and add the label again. If the agent got
as far as changing something, the comment says how to download that change; it is kept for 14 days.

| The comment says | Run | Cause |
|---|---|---|
| Not building this issue | green | No write access, `needs-grooming`, `size:L`, `risk:high`, too many open agent PRs, a closed issue, or the agent's branch still exists |
| The agent stopped | green | The comment has the agent's question, or what it says must be fixed |
| The agent did not finish | red | Error, timeout, or `max-turns` reached |
| The result was refused | red | The patch broke a rule below, or the agent left no report. File names and refused tool calls are in the log of the step `Pack the patch and the report` |
| `verify` did not pass | red | The end of that job's log names the command that failed. The comment has what the agent had noted, such as a failure that is there without its change too |
| The pull request could not be opened | red | Token or setting; see step 4 |
| This run failed before it was finished | red | GitHub's API or a download failed. See the log |

The limit on open agent PRs counts PRs, not runs. Issues labelled while another run is still working can go over it.
To rule that out, run one at a time by adding this to the calling job (the group name must differ from the
workflow's own, and actionlint 1.7.12 does not know `queue` yet):

```yaml
    concurrency: { group: factory, queue: max }
```

## Security model

The issue text may be hostile, so the model may be steered. The model can run code, so its whole job counts as
compromised. What keeps that harmless is what each job holds, not what the prompt says.

**Nothing to steal where the model runs.** No job has `id-token`, so none can get the OIDC token that AWS deploy roles
trust. `implement` gets an explicit read-only `github_token`; without one the action asks for an OIDC token to
exchange for a token that can write. The one secret there is the Claude token. The model's shell commands run in a
bubblewrap sandbox without it in their environment and without a view of the process that holds it, and the job gives
up `sudo` and Docker first. The job's own token stays in that environment; it can only read.

**The patch is checked as a git tree.** The check applies the patch to a temporary index, never to files, and looks
at the tree that results. It refuses:

- any path in `denied-paths`, deleted and renamed files included, and always `.github/workflows/`, `.github/actions/`,
  `.gitattributes` and `.gitmodules`;
- symlinks, submodules, new executables and mode changes; binary files and text that is not UTF-8;
- added invisible or reordering characters, and added text shaped like a credential;
- more than `max-diff-lines` lines, 100 files or 1 MiB.

**`verify` is trusted for one bit.** It runs the model's code, with no secrets and a read-only token, and has no
outputs. The code could replace the artifact, so `open-pr` compares the patch's digest with the one `implement`
reported, and then runs the whole check again.

**`open-pr` runs nothing from the repository.** It builds the commit without a work tree, with hooks off, and pushes it,
unforced, to `<branch-prefix><issue>`. The token is never in an argument or in git's configuration. The model's text is
quoted, and mentions, issue references, links and HTML in it are broken, so the only `Closes` is the workflow's own.

**The issue the model sees is the one you approved.** Its text is the snapshot from the moment the label was added,
without HTML comments and invisible characters, between markers that are random per run. Only comments by owners,
members and collaborators are included.

### What this does not stop

- **CI on the pull request.** The PR's branch is in your repository, so its `pull_request` workflows run the model's
  code with whatever they hold: secrets, or an AWS preview role through OIDC. Read the diff before you approve the
  run. With `FACTORY_PR_TOKEN` there is no such click.
- **A passing `verify` proves little against a hostile model**, which could write a test that always passes. It catches
  mistakes. Your review is what catches intent.
- **The network is open.** A steered model can send out anything it can read, which in a private repository is the code.
- **The sandbox is a second line.** The Claude token is in the same machine as the model's code. Revoke it if a run
  looks wrong.
- **The transcript is in the log**, which is public in a public repository.
- **Collaborators can be read-only users**, and their comments reach the model.
- **The Actions cache.** For `issues` events GitHub should give these jobs a read-only cache
  ([changelog](https://github.blog/changelog/2026-06-26-read-only-actions-cache-for-untrusted-triggers/)). Called from
  `workflow_dispatch` or `push` they could write one that a deploy job later restores. Call the workflow from
  `issues` only.

## From v1 to v2

v1 was never run in any repository. In each caller:

1. `@v1` becomes `@v2`. Remove `id-token: write`, and pass the two secrets by name in place of `secrets: inherit`.
2. Make `verify` install its own dependencies, and keep its tools in `extra-allowed-tools`. It was prompt text; now it
   runs, and no PR is opened unless it passes. There are no draft PRs for failing work.
3. Copy the review workflow again. It now accepts `github-actions[bot]`, has no `id-token`, and posts as
   `github-actions[bot]` instead of `claude[bot]`.
4. A required check named after the `implement` job now has the siblings `gate`, `verify` and `open-pr`.

Changed defaults: `max-turns` 30 to 100, because the action fails a run that reaches it; `max-diff-lines` 400 to 600,
because it is now a hard limit that counts lock files. New inputs: `max-open-agent-prs`, `denied-paths`. Terraform
files are denied by default, and the agent no longer has `terraform`, `git commit`, `git push` or `gh`.
