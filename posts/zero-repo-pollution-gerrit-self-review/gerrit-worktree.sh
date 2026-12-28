#!/usr/bin/env bash
# Zero-repo-pollution Gerrit upload and clean export helper.
#
# Replays <base>..HEAD inside a disposable detached git worktree, injecting
# deterministic Change-Id trailers only in the temporary copy so the primary
# checkout never installs commit-msg hooks or mutates local branch commits.
# On export, strips all Change-Id trailers onto a clean branch for upstream PRs.
#
# Companion artifact for:
#   https://clog.mgomez.ch/posts/zero-repo-pollution-gerrit-self-review/

set -euo pipefail

WORKTREE_DIR=""
cleanup() {
  if [[ -n "$WORKTREE_DIR" ]]; then
    git worktree remove --force "$WORKTREE_DIR" >/dev/null 2>&1 || rm -rf "$WORKTREE_DIR"
    WORKTREE_DIR=""
  fi
}
trap cleanup EXIT

usage() {
  cat <<'EOF'
Usage:
  gerrit-worktree.sh upload --base <ref> [--remote <gerrit>] [--branch <target>] [--dry-run]
  gerrit-worktree.sh export --base <ref> --rev <ref-or-sha> --branch <clean-branch>
EOF
  exit 1
}

compute_change_id() {
  local commit="$1"
  local tree parent author subject
  tree="$(git rev-parse "${commit}^{tree}")"
  parent="$(git rev-parse "${commit}^" 2>/dev/null || echo root)"
  author="$(git log -1 --format='%an <%ae> %ad' "$commit")"
  subject="$(git log -1 --format='%s' "$commit")"
  printf 'tree %s\nparent %s\nauthor %s\nsubject %s\n' "$tree" "$parent" "$author" "$subject" \
    | git hash-object --stdin
}

cmd_upload() {
  local base="" remote="gerrit" branch="main" dry_run=0
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --base) base="$2"; shift 2 ;;
      --remote) remote="$2"; shift 2 ;;
      --branch) branch="$2"; shift 2 ;;
      --dry-run) dry_run=1; shift ;;
      *) usage ;;
    esac
  done
  [[ -n "$base" ]] || usage

  local base_sha head_sha commits
  base_sha="$(git rev-parse --verify "$base")"
  head_sha="$(git rev-parse --verify HEAD)"
  commits="$(git rev-list --reverse "${base_sha}..${head_sha}")"
  if [[ -z "$commits" ]]; then
    echo "No commits in ${base}..HEAD" >&2
    exit 1
  fi

  WORKTREE_DIR="$(mktemp -d)"
  local tmpdir="$WORKTREE_DIR"

  git worktree add --quiet --detach "$tmpdir" "$base_sha"

  local c msg cid
  for c in $commits; do
    git -C "$tmpdir" cherry-pick --no-commit "$c"
    msg="$(git log -1 --format='%B' "$c")"
    if ! printf '%s\n' "$msg" | grep -qE '^Change-Id: I[0-9a-f]{40}$'; then
      cid="I$(compute_change_id "$c")"
      msg="$(printf '%s\n' "$msg" | git interpret-trailers --trailer "Change-Id: ${cid}")"
    fi
    GIT_AUTHOR_NAME="$(git log -1 --format='%an' "$c")" \
    GIT_AUTHOR_EMAIL="$(git log -1 --format='%ae' "$c")" \
    GIT_AUTHOR_DATE="$(git log -1 --format='%ad' "$c")" \
      git -C "$tmpdir" commit --quiet -m "$msg"
  done

  if [[ "$dry_run" -eq 1 ]]; then
    echo "Dry-run replayed commits in disposable worktree (primary HEAD untouched):"
    git -C "$tmpdir" log --format='%h %s%n%b---' "${base_sha}..HEAD"
  else
    git -C "$tmpdir" push "$remote" "HEAD:refs/for/${branch}"
  fi
}

cmd_export() {
  local base="" rev="" branch=""
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --base) base="$2"; shift 2 ;;
      --rev) rev="$2"; shift 2 ;;
      --branch) branch="$2"; shift 2 ;;
      *) usage ;;
    esac
  done
  [[ -n "$base" && -n "$rev" && -n "$branch" ]] || usage

  local base_sha rev_sha commits
  base_sha="$(git rev-parse --verify "$base")"
  rev_sha="$(git rev-parse --verify "$rev")"
  commits="$(git rev-list --reverse "${base_sha}..${rev_sha}")"
  if [[ -z "$commits" ]]; then
    echo "No commits in ${base}..${rev}" >&2
    exit 1
  fi

  WORKTREE_DIR="$(mktemp -d)"
  local tmpdir="$WORKTREE_DIR"

  git worktree add --quiet --detach "$tmpdir" "$base_sha"

  local c clean_msg
  for c in $commits; do
    git -C "$tmpdir" cherry-pick --no-commit "$c"
    clean_msg="$(git log -1 --format='%B' "$c" | grep -vE '^Change-Id: I[0-9a-f]{40}$' | awk 'NF{p=1} {lines[NR]=$0} END{for(i=1;i<=NR;i++) if(i<NR || lines[i]!="") print lines[i]}')"
    GIT_AUTHOR_NAME="$(git log -1 --format='%an' "$c")" \
    GIT_AUTHOR_EMAIL="$(git log -1 --format='%ae' "$c")" \
    GIT_AUTHOR_DATE="$(git log -1 --format='%ad' "$c")" \
      git -C "$tmpdir" commit --quiet -m "$clean_msg"
  done

  local exported_sha
  exported_sha="$(git -C "$tmpdir" rev-parse HEAD)"
  git branch -f "$branch" "$exported_sha"

  if git log "${base_sha}..${branch}" --grep='^Change-Id:' --format='%h' | grep -q .; then
    echo "ERROR: Change-Id trailer survived export on branch ${branch}" >&2
    exit 1
  fi
  echo "Exported clean branch '${branch}' at ${exported_sha} (0 Change-Id trailers)."
}

[[ $# -ge 1 ]] || usage
subcmd="$1"
shift
case "$subcmd" in
  upload) cmd_upload "$@" ;;
  export) cmd_export "$@" ;;
  *) usage ;;
esac
