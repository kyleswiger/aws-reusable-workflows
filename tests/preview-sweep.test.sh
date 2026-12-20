#!/usr/bin/env bash
# Offline test for scripts/preview-sweep.sh: fake `aws` and `gh` on PATH
# record every call; assertions check which PR numbers get deleted.
#   bash tests/preview-sweep.test.sh
set -euo pipefail

ROOT=$(cd "$(dirname "$0")/.." && pwd)
SCRIPT="$ROOT/scripts/preview-sweep.sh"
WORK=$(mktemp -d)
trap 'rm -rf "$WORK"' EXIT
mkdir -p "$WORK/bin"
CALLS="$WORK/calls.log"
export CALLS

# Fixture world:
#   myapp-preview-pr-1   closed PR, correct tags        -> delete
#   myapp-preview-pr-2   OPEN PR, correct tags          -> keep
#   myapp-preview-pr-3   merged PR, repo tag = other    -> keep (not ours)
#   myapp-preview-pr-4   merged PR, preview tag = pr-9  -> keep (tag mismatch)
#   myapp-preview-pr-5x  name not <prefix>-preview-pr-N -> keep
#   other-preview-pr-6   closed PR, other prefix        -> never listed by prefix query; keep
#   myapp-preview-pr-7   PR lookup fails                -> keep
#   S3 previews/pr-1/ (closed), pr-2/ (open), pr-8/ (merged, no lambda), junk/,
#      pr-9/ (gh exits 0 but prints junk -> keep)
#   ECR preview-pr-1, preview-pr-2, latest
cat > "$WORK/bin/aws" <<'EOF'
#!/usr/bin/env bash
echo "aws $*" >> "$CALLS"
# FAIL_ON="<service> <op>" makes that call fail like an AccessDenied would.
if [ -n "${FAIL_ON:-}" ] && [ "$1 $2" = "$FAIL_ON" ]; then
  echo "An error occurred (AccessDeniedException)" >&2; exit 254
fi
case "$1 $2" in
  "lambda list-functions")
    # Honour the starts_with() prefix in --query like the real CLI would.
    q="$*"
    for fn in myapp-preview-pr-1 myapp-preview-pr-2 myapp-preview-pr-3 \
              myapp-preview-pr-4 myapp-preview-pr-5x other-preview-pr-6 myapp-preview-pr-7; do
      prefix=$(sed -n "s/.*starts_with(FunctionName, '\([^']*\)').*/\1/p" <<<"$q")
      case "$fn" in "$prefix"*) printf '%s\tarn:aws:lambda:us-east-1:1:function:%s\n' "$fn" "$fn" ;; esac
    done ;;
  "lambda list-tags")
    fn="${4##*:}"
    case "$fn" in
      myapp-preview-pr-1) echo '{"Tags":{"preview":"pr-1","repo":"me/app"}}' ;;
      myapp-preview-pr-2) echo '{"Tags":{"preview":"pr-2","repo":"me/app"}}' ;;
      myapp-preview-pr-3) echo '{"Tags":{"preview":"pr-3","repo":"me/other"}}' ;;
      myapp-preview-pr-4) echo '{"Tags":{"preview":"pr-9","repo":"me/app"}}' ;;
      myapp-preview-pr-7) echo '{"Tags":{"preview":"pr-7","repo":"me/app"}}' ;;
      *) echo '{"Tags":{}}' ;;
    esac ;;
  "lambda get-function") exit 0 ;;
  "s3api list-objects-v2") printf 'previews/pr-1/\tpreviews/pr-2/\tpreviews/junk/\tpreviews/pr-8/\tpreviews/pr-9/\n' ;;
  "ecr list-images") printf 'preview-pr-1\tpreview-pr-2\tlatest\n' ;;
  *) exit 0 ;;
esac
EOF
cat > "$WORK/bin/gh" <<'EOF'
#!/usr/bin/env bash
echo "gh $*" >> "$CALLS"
case "$3" in
  1) echo CLOSED ;; 2) echo OPEN ;; 3|4|8) echo MERGED ;; 6) echo CLOSED ;;
  9) echo "<html>rate limited, CLOSED soon</html>" ;;   # exit 0, junk output
  *) echo "GraphQL: Could not resolve to a PullRequest" >&2; exit 1 ;;
esac
EOF
chmod +x "$WORK/bin/aws" "$WORK/bin/gh"
export PATH="$WORK/bin:$PATH"
export PREVIEW_BUCKET=bkt DISTRIBUTION_ID=DIST NAME_PREFIX=myapp ECR_REPOSITORY=myrepo REPO=me/app

fail=0
check() { # check <desc> <cmd...>
  if "${@:2}"; then echo "ok   - $1"; else echo "FAIL - $1"; fail=1; fi
}
# Invoked indirectly through check(); shellcheck cannot see that.
# shellcheck disable=SC2329
absent() { ! grep -qE "$1" <<<"$2"; }   # absent <ere> <text>
# shellcheck disable=SC2329
fails() { ! "$@" >/dev/null 2>&1; }      # fails <cmd...>
mutations() { grep -E 'delete-function|batch-delete-image|s3 rm|create-invalidation' "$CALLS" || true; }

# 1. dry-run (default) mutates nothing and reports the plan
: > "$CALLS"
out=$(bash "$SCRIPT" sweep)
check "dry-run makes no mutating calls" test -z "$(mutations)"
check "dry-run plans deletion of PR 1 lambda" grep -q 'would run: aws lambda delete-function --function-name myapp-preview-pr-1' <<<"$out"
check "dry-run keeps open PR 2" grep -q 'PR #2 is OPEN; keeping' <<<"$out"
check "unknown PR 7 kept" grep -q 'PR #7 is UNKNOWN; keeping' <<<"$out"

# 2. real run
: > "$CALLS"
DRY_RUN=false bash "$SCRIPT" sweep > "$WORK/out" 2> "$WORK/err"
m=$(mutations)
check "deletes closed PR 1 lambda"      grep -q 'delete-function --function-name myapp-preview-pr-1$' <<<"$m"
check "deletes closed PR 1 s3 prefix"   grep -q 's3 rm s3://bkt/previews/pr-1/' <<<"$m"
check "deletes closed PR 1 image tag"   grep -q 'imageTag=preview-pr-1' <<<"$m"
check "deletes merged PR 8 s3 prefix"   grep -q 's3 rm s3://bkt/previews/pr-8/' <<<"$m"
check "never touches open PR 2"         absent "pr-2([^0-9]|$)" "$m"
check "never touches other-repo PR 3"   absent "pr-3([^0-9]|$)" "$m"
check "never touches tag-mismatch PR 4" absent "pr-4([^0-9]|$)" "$m"
check "never touches odd name pr-5x"    absent "pr-5" "$m"
check "never touches other prefix"      absent "other-preview" "$m"
check "never touches unknown PR 7"      absent "pr-7([^0-9]|$)" "$m"
check "does not delete PR 8 lambda (none listed)" absent "myapp-preview-pr-8" "$m"
check "ignores non-preview ECR tag"     absent "imageTag=latest" "$m"
check "gh junk output (exit 0) keeps PR 9" absent "pr-9([^0-9]|$)" "$m"
check "never looks up PR 3/4 (tags rejected before gh)" absent "^gh pr view (3|4|5) " "$(cat "$CALLS")"

# 2b. any DRY_RUN value other than exactly "false" is a dry run
for v in True 1 yes "" TRUE FALSE " false"; do
  : > "$CALLS"
  DRY_RUN="$v" bash "$SCRIPT" sweep >/dev/null 2>&1
  check "DRY_RUN='$v' makes no mutating calls" test -z "$(mutations)"
done
: > "$CALLS"
env -u DRY_RUN bash "$SCRIPT" sweep >/dev/null 2>&1
check "unset DRY_RUN makes no mutating calls" test -z "$(mutations)"

# 2c. a failed listing stops the run before any delete
for op in "lambda list-functions" "lambda list-tags" "s3api list-objects-v2" "ecr list-images"; do
  : > "$CALLS"
  if FAIL_ON="$op" DRY_RUN=false bash "$SCRIPT" sweep >/dev/null 2>&1; then rc=0; else rc=$?; fi
  check "failed '$op' exits non-zero"      test "$rc" -ne 0
  check "failed '$op' deletes nothing"     test -z "$(mutations)"
done

# 3. SWEEP_S3=false leaves S3 alone
: > "$CALLS"
DRY_RUN=false SWEEP_S3=false bash "$SCRIPT" sweep >/dev/null 2>&1
check "SWEEP_S3=false skips s3"        absent "s3 rm" "$(cat "$CALLS")"

# 4. teardown keeps the old preview-cleanup behaviour
: > "$CALLS"
DRY_RUN=false bash "$SCRIPT" teardown 12 >/dev/null
check "teardown deletes lambda 12"     grep -q 'delete-function --function-name myapp-preview-pr-12$' "$CALLS"
check "teardown deletes s3 12"         grep -q 's3 rm s3://bkt/previews/pr-12/ --recursive' "$CALLS"
check "teardown invalidates 12"        grep -q 'create-invalidation --distribution-id DIST --paths /previews/pr-12/\*' "$CALLS"
check "teardown rejects non-numeric"   fails env DRY_RUN=false bash "$SCRIPT" teardown "1;rm"

# 5. bad prefix refused
check "rejects regex-ish NAME_PREFIX"  fails env NAME_PREFIX="a.*" bash "$SCRIPT" sweep

exit $fail
