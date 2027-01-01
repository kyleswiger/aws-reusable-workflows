# claude-groom: from a raw issue to a spec

`claude-groom.yml` turns an issue labelled `needs-grooming` into one that meets the Definition of
Ready, or into the questions that stand in the way. It never builds anything and never sets a build
label (`agent:claude`, `agent:host`): that is a person's decision.

## What comes out

| Outcome | Body | Labels | Comment |
|---|---|---|---|
| ready | rewritten | `groomed`, `size:S/M/L`, `risk:high` if so; `needs-grooming` off | the verdict |
| ready, but for a decision | rewritten, questions under Owner decisions | `needs-grooming` stays | the questions, numbered |
| cannot tell what is wanted | untouched | `needs-grooming` stays | the questions, numbered |
| duplicate | untouched, issue closed | `duplicate`; `needs-grooming` off | which issue; that one gets a note |
| only needs an answer | untouched | `question`; `needs-grooming` off | the answer |

- The body has Problem, Acceptance criteria, Out of scope, Verification, then a line with size and
  risk, then Owner decisions. The marker of an intake on the
  first lines (`<!-- feedback-id: … -->`, `<!-- alert-to-issue:… -->`) and a `**Source:**` line stay on top.
- An incident (an `alert-to-issue` marker or the label `incident`) gets criteria for an investigation. With
  the marker it also keeps its title, and its repeated alerts do not count as comments by a person.
- High risk is always size L. Only a person takes `risk:high` off an issue.
- An issue that is really two is split. The second one is created with the same checks.
- Missing labels are created. Existing ones keep their color.
- With `roadmap-path`, rows are added to that file through one rolling pull request
  (`docs/roadmap-triage`). Without it, only the issue changes.

**Answering questions:** reply in a comment, by number. Then run the workflow with the issue's number,
or take `needs-grooming` off and put it back on. Comments count only from an `OWNER`, `MEMBER` or
`COLLABORATOR`.

**Grooming again:** each run leaves a comment with a hidden receipt of the trusted comments it had read.
If none is new, the next run ends green before any model call, even if the body was edited. To groom
again, say in a comment what should change.

## Adopting it

1. Copy `templates/callers/claude-groom.yml` to `.github/workflows/` and fill in `__PRODUCT_CONTEXT__`
   and `__ROADMAP__` (a path in the repo, or nothing).
2. Set the secret `CLAUDE_CODE_OAUTH_TOKEN`. `FACTORY_PR_TOKEN` is optional: a token with `contents` and
   `pull-requests` write, used only for the roadmap pull request. Without it that pull request starts no
   checks and has to be closed and reopened before it can merge. To open it without that token, allow
   "GitHub Actions to create pull requests" in the repository's settings.
3. Keep the caller's `concurrency` block. It makes runs wait for each other, so that two of them do not
   write to the roadmap branch. If they do anyway, the second is refused and can be run again.

A workflow that files issues itself calls `claude-groom.yml` as a later job, since labels set with
`GITHUB_TOKEN` start no workflows. With several issues, use a matrix with `max-parallel: 1`.
`issue-number` has to be a number: wrap a job output, a matrix value or a dispatch input in `fromJSON(…)`.

| Input | Default | |
|---|---|---|
| `issue-number` | required | |
| `product-context-path` | `''` | file that says what the product is and who uses it |
| `roadmap-path` | `''` | empty: the issue only |
| `model` | `sonnet` | |
| `max-turns` | `80` | |

The jobs need `contents`, `issues` and `pull-requests` write from the caller. Never add `id-token`.

## Why three jobs

Anyone can write an issue in a public repository, so the model reads text that may be meant to mislead it.

| Job | Model | Token | Does |
|---|---|---|---|
| `prepare` | no | read | checks who started the run, skips what is done, writes the input files |
| `groom` | yes | `contents: read` | reads the repo, writes files in `.groom/out` |
| `apply` | no | write | on a clean runner, checks the files and makes every change |

- **Who can start it:** the sender needs write access. `github-actions[bot]` and schedules are let through,
  because only the repository's own workflows can cause them.
- **What the model sees:** the title, the body and trusted comments, inside a fence that is random per run,
  without the text GitHub hides from readers, cut to a fixed size. Its tools are Read, Glob, Grep, Edit and
  Write; it can write only in `.groom/out`. No shell, no network, no MCP. The caller's `.claude` settings are
  not loaded, because an allow rule there would widen that.
- **What `apply` refuses:** unknown keys or actions, a file outside the directory or reached by a link,
  anything oversized, missing or extra sections, no checkbox, a size or risk outside the list, something
  shaped like a credential, invisible characters, any roadmap change other than up to 12 added rows or list
  items. One broken rule refuses the whole result before anything changes on GitHub.
- **What it defuses:** mentions, HTML comments, collapsed blocks, link definitions.

What is left for a fully misled model to do is write misleading text: an odd spec, one extra issue, a
wrong duplicate, strange roadmap rows. All of it is visible, and a person reads it before adding a build label.

If a run fails half-way, `needs-grooming` is still on: re-run the failed jobs, or groom again. A retry can
repeat the second issue of a split.

## Changing it

The rules are in `scripts/factory/groom.py`, the model's brief in `scripts/factory/groom-prompt.md`. Both are
fetched at the commit the caller pinned. Tests: `tests/factory_groom.test.sh` (offline, standard library only).
