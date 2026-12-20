# aws-reusable-workflows

Reusable (`workflow_call`) GitHub Actions workflows shared across Kyle's
sites and paired projects. AWS access is OIDC-only
(`aws-actions/configure-aws-credentials`), never long-lived keys. Non-AWS
targets (fly.io) get the smallest scoped token that works, held in a GitHub
environment — see [`docs/fly-and-cloudflare.md`](docs/fly-and-cloudflare.md).

Pin by release tag (`@v1.1.0`) for workflows that take no secrets; pin by full
commit SHA for any workflow you hand a deploy token to.

## Preview environments

`preview-deploy.yml` + `preview-cleanup.yml` give every PR a **real preview
environment** — its own frontend URL *and* its own backend Lambda — on top of
the one-time
[`preview-substrate`](https://github.com/kyleswiger/aws-deployment-tooling/tree/main/terraform-modules/preview-substrate)
Terraform module. Per-PR deploys are only S3 objects and a Lambda function
(free while idle), so previews cost ~$0/month fixed and deploy in seconds to a
couple of minutes.

- Frontend: built with the PR's own API URL baked in, synced to
  `s3://<preview-bucket>/previews/pr-<N>/`, served at
  `https://pr-<N>.<preview-domain>` via the substrate's wildcard CloudFront
  distribution.
- Backend: Lambda `<name-prefix>-preview-pr-<N>` (zip or container image) with
  a public Function URL. `PREVIEW_ORIGIN` is injected into its environment so
  the app can allow the preview origin in CORS. Point its environment at a dev
  data tier and dev auth mode — never prod.
- E2E: optionally runs Playwright against the live preview URL after deploy.
- Cleanup: PR close deletes the Lambda, S3 prefix, and preview image tag; the
  substrate's S3 lifecycle rule is the backstop.
- Sweep: `preview-sweep.yml` is the janitor for previews whose close-time
  cleanup never ran (a cancelled cleanup job once leaked a preview Lambda for
  2.5 months). See [Caller example — sweep](#caller-example--sweep).

### Caller example — deploy

```yaml
# .github/workflows/preview.yml
name: PR Preview
on:
  pull_request:
    types: [opened, synchronize, reopened]

permissions:
  id-token: write
  contents: read
  pull-requests: write

concurrency:
  group: preview-${{ github.event.pull_request.number }}
  cancel-in-progress: true

jobs:
  preview:
    uses: kyleswiger/aws-reusable-workflows/.github/workflows/preview-deploy.yml@main
    secrets:
      AWS_GITHUB_ACTIONS_ROLE_ARN: ${{ secrets.AWS_GITHUB_ACTIONS_ROLE_ARN }}
    with:
      preview-domain: preview.example.com
      preview-bucket: myapp-previews-abc123
      distribution-id: E2ABCDEF123456
      name-prefix: myapp
      preview-exec-role-arn: arn:aws:iam::123456789012:role/myapp-preview-lambda-exec
      backend: zip
      backend-build-command: bash backend/scripts/build_lambda.sh
      backend-zip-path: backend/build/lambda.zip
      lambda-handler: app.handler.handler
      lambda-environment: |
        {"ENVIRONMENT": "preview", "AUTH_DEV_MODE": "true", "TABLE_NAME": "myapp-dev"}
      ui-dir: frontend
      playwright-spec: e2e/smoke.spec.ts
```

Container backends: set `backend: container`, `ecr-repository`,
`container-dockerfile`, `container-context` instead of the zip inputs (the CI
role needs ECR push on that repository — the substrate's `ci_policy_statements`
covers S3/CloudFront/Lambda/PassRole only).

Frontend-only sites: `backend: none` plus optional `static-api-url`.

### Caller example — cleanup

```yaml
# .github/workflows/preview-cleanup.yml
name: PR Preview Cleanup
on:
  pull_request:
    types: [closed]

permissions:
  id-token: write
  contents: read

jobs:
  cleanup:
    uses: kyleswiger/aws-reusable-workflows/.github/workflows/preview-cleanup.yml@main
    secrets:
      AWS_GITHUB_ACTIONS_ROLE_ARN: ${{ secrets.AWS_GITHUB_ACTIONS_ROLE_ARN }}
    with:
      preview-bucket: myapp-previews-abc123
      distribution-id: E2ABCDEF123456
      name-prefix: myapp
```

### Caller example — sweep

`preview-sweep.yml` lists this repo's preview resources, looks up each PR with
`gh pr view`, and deletes only those whose PR is `CLOSED` or `MERGED`, using
the same deletion code as `preview-cleanup.yml` (`scripts/preview-sweep.sh`).
It is safe by construction:

- A Lambda is a candidate only if it is named exactly
  `<name-prefix>-preview-pr-<N>` **and** tagged `preview=pr-<N>` and
  `repo=<owner/repo>` (preview-deploy.yml sets both at create time).
- Open PRs, PRs the lookup cannot resolve, and anything else are kept.
- `dry-run` defaults to `true`: it prints the plan (also to the job summary)
  and deletes nothing. Flip it once the plan looks right.
- S3 prefixes and ECR tags carry no tags, so they are swept only within the
  caller's own `preview-bucket` / `ecr-repository`. Set `sweep-s3: false` if
  the bucket is shared with another repository.

Extra CI-role permissions beyond the substrate's `ci_policy_statements`:
`lambda:ListFunctions` (resource `*`; it cannot be scoped), `lambda:ListTags`
on the preview Lambda ARNs, and, with `ecr-repository`, `ecr:ListImages` +
`ecr:BatchDeleteImage` on that repository.

```yaml
# .github/workflows/preview-sweep.yml
name: PR Preview Sweep
on:
  schedule:
    - cron: '17 6 * * 1'   # weekly
  workflow_dispatch:
    inputs:
      dry-run:
        type: boolean
        default: true

permissions:
  id-token: write
  contents: read
  pull-requests: read

jobs:
  sweep:
    uses: kyleswiger/aws-reusable-workflows/.github/workflows/preview-sweep.yml@v1
    secrets:
      AWS_GITHUB_ACTIONS_ROLE_ARN: ${{ secrets.AWS_GITHUB_ACTIONS_ROLE_ARN }}
    with:
      preview-bucket: myapp-previews-abc123
      distribution-id: E2ABCDEF123456
      name-prefix: myapp
      # Manual runs default to a dry run; scheduled runs delete. Hard-code
      # `true` here for the first few weeks if you want to watch it first.
      dry-run: ${{ github.event_name == 'workflow_dispatch' && inputs.dry-run }}
```

## Elixir / BEAM, fly.io and ECS

Language- and target-agnostic building blocks, added for Elixir projects that
deploy to fly.io or ECS Fargate. Details in [`docs/elixir-ci.md`](docs/elixir-ci.md),
[`docs/fly-and-cloudflare.md`](docs/fly-and-cloudflare.md) and
[`docs/ecs-fargate.md`](docs/ecs-fargate.md); copy-in callers under
[`templates/callers/`](templates/callers/).

| Workflow / action | Purpose | Secrets |
|---|---|---|
| `elixir-ci.yml` | format, compile -Werror, deps checks + audits, credo, sobelow, xref cycles, test (optional Postgres), dialyzer — one job each, so each can be a required check. | none |
| `oci-build-push.yml` | Build an image once → GHCR (or ECR via OIDC), BuildKit cache, SLSA provenance. Outputs the immutable `image-ref` for deploy jobs. | none for GHCR |
| `fly-deploy.yml` | `fly deploy --image` (or remote build) under a required GitHub `environment`; health probe; prints the running image for rollback. **Pin by full SHA.** | `FLY_API_TOKEN` (app-scoped deploy token, per environment) |
| `ecs-deploy.yml` | Register a new task-definition revision with only the image changed and `update-service` on an existing Fargate service (Terraform owns the shape); optional pre-deploy migration task; circuit-breaker-aware rollout wait; prints the rollback command. Requires a GitHub `environment`. | `AWS_GITHUB_ACTIONS_ROLE_ARN` (OIDC, per environment) |
| `otp-release.yml` | `mix release` per named release on a `v*` tag, boot check in a clean container, CycloneDX SBOM, provenance, attach to a **draft** GitHub Release. | none |
| `actions/setup-beam-cached` | erlef/setup-beam from `.tool-versions` + deps/_build cache + optional PLT restore. Used by the workflows above; usable from a consumer's own jobs. | — |

Templates: `templates/docker/phoenix.Dockerfile`, `templates/fly/fly.phoenix.toml`,
`templates/github/dependabot.mix.yml`. `scripts/ruleset-add-required-check.sh`
appends required checks to an **existing** ruleset by name instead of
replacing it (use this, not `apply-branch-ruleset.sh`, on a repo that already
has its own ruleset).

## Software factory: issue → PR

`claude-implement.yml` turns a labelled issue into a pull request with Claude
Code on the Max subscription (OAuth token). It never merges or deploys; the
repo's ruleset and your review remain the gate. Runs are capped by
`max-turns`. Pair it with `templates/ISSUE_TEMPLATE/agent-task.yml` so every
agent run starts from testable acceptance criteria.

Guardrails (safe to wire on a public repo):

- **Labeller must have write access.** The actor who applied the label
  (`github.event.sender`) is checked with
  `GET /repos/{repo}/collaborators/{user}/permission`; anything below
  write/maintain/admin ends the run green without starting the agent.
- **Only trusted comments reach the agent.** A prior step builds the agent's
  input from the issue title/body plus comments whose `author_association` is
  `OWNER`, `MEMBER` or `COLLABORATOR`; the agent is not allowed to run
  `gh issue view` or `gh api`, so a stranger's comment cannot steer it. On an
  `issues` event the body is the label-time snapshot from the event payload,
  so it cannot be swapped after you read it. Labelling an outsider's issue
  still vouches for its body: read it first.
- **git is allowlisted per subcommand.** `Bash(git:*)` is gone; the only push
  permitted is the exact `git push -u origin <branch-prefix><issue>` (no
  force, no other refs). A caller that widens this via `extra-allowed-tools`
  owns that risk.
- **Runs queue per issue, not per repo.** GitHub keeps only one *pending* run
  per concurrency group, so the old repo-wide group silently dropped the
  middle issue of a three-label burst. Different issues now run in parallel
  (each one bills the subscription). To serialise repo-wide anyway, add
  `concurrency: { group: claude-implement-${{ github.repository }}, cancel-in-progress: false }`
  to the calling job, accepting that a burst keeps only the newest pending
  run (re-apply the label to retry a dropped one).

### Caller example — implement

```yaml
# .github/workflows/claude-implement.yml
name: Claude implement
on:
  issues:
    types: [labeled]
permissions:
  contents: write
  pull-requests: write
  issues: write
  id-token: write
jobs:
  implement:
    if: github.event.label.name == 'agent:claude'
    uses: kyleswiger/aws-reusable-workflows/.github/workflows/claude-implement.yml@v1
    with:
      issue-number: ${{ github.event.issue.number }}
      verify: 'pytest -q && npx --prefix frontend tsc --noEmit'
    secrets: inherit
```

Requires the Claude GitHub App on the repo (so the PR it opens triggers CI)
and the `CLAUDE_CODE_OAUTH_TOKEN` secret.

## Other workflows

| Workflow | Purpose |
|---|---|
| `deploy-dev-api.yml` | Rebuild + `update-function-code` a shared dev backend Lambda (for sites that keep a persistent dev stack). |
