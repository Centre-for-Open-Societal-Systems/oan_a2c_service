#!/usr/bin/env bash
# Promotion rules this repository's delivery depends on, checked the same way by GitHub Actions and Jenkins.
#
#   ci/check_promotion.sh pull-request <base branch> <head branch>
#       develop <- any feature branch; staging <- develop only; main <- staging only.
#   ci/check_promotion.sh main [<commit>]          (default HEAD)
#       The commit's git tree must be the tree of a commit on staging. main changes only by a staging -> main merge
#       commit, so its code is exactly code UAT ran, and main publishes only the images UAT ran.
#       The gated stage 'Promote A2C backend (main)' then takes the staging chart built from that tree and tags its
#       image (revision label must agree) main-<commit12>, by digest: ci/a2c_main.py. Nothing is rebuilt.
#       Writes reports/release.json: commit, tree and the staging commit with that tree.
#
# Needs only the public repository (no credentials). The staging history is fetched when it is missing.
set -euo pipefail
cd "$(dirname "$0")/.."
stop() { echo "STOP: $*" >&2; exit 1; }

case "${1:-}" in
  pull-request)
    base=${2:?base branch}; head=${3:?head branch}
    case "$base" in
      main) [ "$head" = staging ] || stop "main takes pull requests from staging only (got $head)" ;;
      staging) [ "$head" = develop ] || stop "staging takes pull requests from develop only (got $head); fixes go to develop first" ;;
    esac
    echo "PASS: $head -> $base follows develop -> staging -> main"
    ;;
  main)
    commit=$(git rev-parse --verify "${2:-HEAD}^{commit}")
    tree=$(git rev-parse "$commit^{tree}")
    source=https://github.com/Centre-for-Open-Societal-Systems/oan_a2c_service.git
    git fetch --quiet --no-tags --filter=blob:none "$source" +refs/heads/staging:refs/remotes/promotion/staging
    # awk reads to the end: stopping early would end git log with SIGPIPE, which pipefail turns into a failure.
    tested=$(git log --format='%H %T' refs/remotes/promotion/staging | awk -v t="$tree" '$2 == t && !found {print $1; found = 1}')
    [ -n "$tested" ] || stop "main $commit (tree $tree) matches no staging commit: main holds code UAT never ran.
      Change develop, promote develop -> staging, then staging -> main with a merge commit."
    mkdir -p reports
    printf '{\n  "branch": "main",\n  "commit": "%s",\n  "tree": "%s",\n  "stagingCommit": "%s"\n}\n' \
      "$commit" "$tree" "$tested" > reports/release.json
    echo "PASS: main $commit has the tree of staging $tested"
    ;;
  *) stop "usage: ci/check_promotion.sh pull-request <base> <head> | main [<commit>]" ;;
esac
