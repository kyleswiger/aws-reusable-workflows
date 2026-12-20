#!/usr/bin/env bash
# Preview environment teardown + janitor, shared by preview-cleanup.yml and
# preview-sweep.yml. Resource names mirror preview-deploy.yml:
#   Lambda  <NAME_PREFIX>-preview-pr-<N>  tagged preview=pr-<N>, repo=<owner/repo>
#   S3      s3://<PREVIEW_BUCKET>/previews/pr-<N>/
#   ECR     <ECR_REPOSITORY>:preview-pr-<N>
#
# Usage:
#   preview-sweep.sh teardown <N>   delete PR N's preview (PR-close path)
#   preview-sweep.sh sweep          delete previews whose PR is closed/merged
#
# Environment:
#   PREVIEW_BUCKET    required
#   DISTRIBUTION_ID   required
#   NAME_PREFIX       optional; empty skips Lambdas
#   ECR_REPOSITORY    optional; empty skips image tags
#   REPO              owner/repo (sweep: required; matched against the repo tag)
#   SWEEP_S3          sweep only: "true" (default) also sweeps S3 prefixes
#   DRY_RUN           deletes only when exactly "false"; any other value
#                     (unset, "true", "True", "1", "yes", "") is a dry run
#
# Sweep safety: every listing finishes before the first delete, and any
# listing failure aborts the run. A PR number is acted on only when
# `gh pr view` reports exactly CLOSED or MERGED; OPEN, unknown output or
# lookup errors keep everything.
# A Lambda is a candidate only if its name is exactly
# <NAME_PREFIX>-preview-pr-<digits> AND its tags say preview=pr-<same N> and
# repo=<REPO>. S3 prefixes and ECR tags carry no tags, so they are swept only
# inside the caller's own preview bucket / ECR repository.
set -euo pipefail
# A failing aws call inside $(...) must abort the run, not yield an empty list.
shopt -s inherit_errexit

# Fail safe: anything but the exact string "false" means dry run.
if [ "${DRY_RUN-}" = "false" ]; then DRY_RUN=false; else DRY_RUN=true; fi
NAME_PREFIX="${NAME_PREFIX:-}"
ECR_REPOSITORY="${ECR_REPOSITORY:-}"
SWEEP_S3="${SWEEP_S3:-true}"

log() { printf '%s\n' "$*"; }
die() { printf '::error::%s\n' "$*" >&2; exit 1; }

act() {
  # Run a mutating command, or print it in dry-run mode.
  if [ "$DRY_RUN" = "true" ]; then
    log "[dry-run] would run: $*"
  else
    "$@"
  fi
}

require_common() {
  [ -n "${PREVIEW_BUCKET:-}" ] || die "PREVIEW_BUCKET is required"
  [ -n "${DISTRIBUTION_ID:-}" ] || die "DISTRIBUTION_ID is required"
  if [ -n "$NAME_PREFIX" ] && ! [[ "$NAME_PREFIX" =~ ^[A-Za-z0-9_-]+$ ]]; then
    die "NAME_PREFIX must match [A-Za-z0-9_-]+ (got '$NAME_PREFIX')"
  fi
}

# --- deletion primitives (same calls preview-cleanup.yml always made) -------

delete_lambda() {
  local fn="$NAME_PREFIX-preview-pr-$1"
  if aws lambda get-function --function-name "$fn" >/dev/null 2>&1; then
    act aws lambda delete-function-url-config --function-name "$fn" 2>/dev/null || true
    act aws lambda delete-function --function-name "$fn"
    [ "$DRY_RUN" = "true" ] || log "Deleted $fn"
  else
    log "$fn not found; nothing to delete"
  fi
}

delete_image_tag() {
  act aws ecr batch-delete-image \
    --repository-name "$ECR_REPOSITORY" \
    --image-ids imageTag="preview-pr-$1" >/dev/null || true
}

delete_s3_prefix() {
  act aws s3 rm "s3://$PREVIEW_BUCKET/previews/pr-$1/" --recursive
}

invalidate() {
  act aws cloudfront create-invalidation \
    --distribution-id "$DISTRIBUTION_ID" \
    --paths "/previews/pr-$1/*" >/dev/null
}

teardown() {
  local pr="$1"
  [[ "$pr" =~ ^[0-9]+$ ]] || die "PR number must be numeric (got '$pr')"
  require_common
  [ -z "$NAME_PREFIX" ] || delete_lambda "$pr"
  [ -z "$ECR_REPOSITORY" ] || delete_image_tag "$pr"
  delete_s3_prefix "$pr"
  invalidate "$pr"
}

# --- discovery ---------------------------------------------------------------

# Prints "<N>" for each Lambda that is provably this repo's preview of PR N.
list_lambda_prs() {
  [ -n "$NAME_PREFIX" ] || return 0
  local name arn n tags
  aws lambda list-functions \
    --query "Functions[?starts_with(FunctionName, '$NAME_PREFIX-preview-pr-')].[FunctionName,FunctionArn]" \
    --output text |
  while IFS=$'\t' read -r name arn; do
    [ -n "$name" ] && [ "$name" != "None" ] || continue
    if ! [[ "$name" =~ ^${NAME_PREFIX}-preview-pr-([0-9]+)$ ]]; then
      log "skip lambda $name: name is not <prefix>-preview-pr-<N>" >&2
      continue
    fi
    n="${BASH_REMATCH[1]}"
    tags=$(aws lambda list-tags --resource "$arn" --output json)
    if [ "$(jq -r '.Tags.preview // ""' <<<"$tags")" != "pr-$n" ] ||
       [ "$(jq -r '.Tags.repo // ""' <<<"$tags")" != "$REPO" ]; then
      log "skip lambda $name: tags are not preview=pr-$n, repo=$REPO" >&2
      continue
    fi
    printf '%s\n' "$n"
  done
}

list_s3_prs() {
  [ "$SWEEP_S3" = "true" ] || return 0
  local p
  aws s3api list-objects-v2 --bucket "$PREVIEW_BUCKET" --prefix previews/ --delimiter / \
    --query 'CommonPrefixes[].Prefix' --output text |
  tr '\t' '\n' |
  while IFS= read -r p; do
    if [[ "$p" =~ ^previews/pr-([0-9]+)/$ ]]; then
      printf '%s\n' "${BASH_REMATCH[1]}"
    fi
  done
}

list_ecr_prs() {
  [ -n "$ECR_REPOSITORY" ] || return 0
  local t
  aws ecr list-images --repository-name "$ECR_REPOSITORY" --filter tagStatus=TAGGED \
    --query 'imageIds[].imageTag' --output text |
  tr '\t' '\n' |
  while IFS= read -r t; do
    if [[ "$t" =~ ^preview-pr-([0-9]+)$ ]]; then
      printf '%s\n' "${BASH_REMATCH[1]}"
    fi
  done
}

# Echoes OPEN / CLOSED / MERGED, or UNKNOWN on any lookup failure.
pr_state() {
  local s
  s=$(gh pr view "$1" --repo "$REPO" --json state --jq .state 2>/dev/null) || s=""
  printf '%s\n' "${s:-UNKNOWN}"
}

sweep() {
  require_common
  [ -n "${REPO:-}" ] || die "REPO (owner/repo) is required"
  local lambdas s3 ecr all n state swept=0 kept=0
  lambdas=$(list_lambda_prs)
  s3=$(list_s3_prs)
  ecr=$(list_ecr_prs)
  all=$(printf '%s\n%s\n%s\n' "$lambdas" "$s3" "$ecr" | grep -E '^[0-9]+$' | sort -un || true)
  if [ -z "$all" ]; then
    log "No preview resources found."
    return 0
  fi
  for n in $all; do
    state=$(pr_state "$n")
    case "$state" in
      CLOSED|MERGED) ;;
      *) log "PR #$n is $state; keeping its preview"; kept=$((kept + 1)); continue ;;
    esac
    log "PR #$n is $state; removing its preview"
    if grep -qx "$n" <<<"$lambdas"; then delete_lambda "$n"; fi
    if grep -qx "$n" <<<"$ecr"; then delete_image_tag "$n"; fi
    if grep -qx "$n" <<<"$s3"; then delete_s3_prefix "$n"; invalidate "$n"; fi
    swept=$((swept + 1))
  done
  log "Swept $swept closed PR preview(s), kept $kept (dry-run=$DRY_RUN)."
}

case "${1:-}" in
  teardown) shift; [ $# -eq 1 ] || die "usage: $0 teardown <pr-number>"; teardown "$1" ;;
  sweep)    sweep ;;
  *)        die "usage: $0 teardown <pr-number> | sweep" ;;
esac
