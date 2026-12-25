#!/usr/bin/env bash
# =============================================================================
#  release-uat.sh — main: point UAT at the build that staging already tested.
#  Builds nothing and deploys nothing. It finds the oan-a2c-service and
#  oan-a2c-gateway charts in repository/staging/ of oan-helm that were built from
#  this same source tree and opens one pull request there that moves the UAT
#  release files, environments/ati/<chart>.chart ("<version> <sha256>").
#
#  Fails when staging never built this tree: main must equal staging.
#  Same script as oan_a2c_ui ci/release-uat.sh, for two charts.
#
#  Env: GH_TOKEN      token that can push a branch and open a pull request in oan-helm
#       BUILD_NUMBER  Jenkins build number, part of the branch name
#       DRY_RUN=1     print the change; no push, no pull request, no token needed
# =============================================================================
set -euo pipefail

APP=oan-a2c-service
GATEWAY=oan-a2c-gateway
SLUG="${OAN_HELM_SLUG:-Centre-for-Open-Societal-Systems/oan-helm}"
GIT_URL="${OAN_HELM_URL:-https://github.com/${SLUG}.git}"
API="${GITHUB_API:-https://api.github.com}"
DRY_RUN="${DRY_RUN:-0}"
die() { echo "FAIL: $*" >&2; exit 1; }
release_file() { echo "environments/ati/$1.chart"; }

[ "${DRY_RUN}" = 1 ] || : "${GH_TOKEN:?GH_TOKEN must be set}" "${BUILD_NUMBER:?BUILD_NUMBER must be set}"

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
WORK="$(mktemp -d)"
trap 'rm -rf "${WORK}"' EXIT
HELM_REPO="${WORK}/oan-helm"

git clone --quiet --depth 1 --branch main --filter=blob:none --no-checkout "${GIT_URL}" "${HELM_REPO}"
git -C "${HELM_REPO}" show HEAD:repository/staging/index.yaml > "${WORK}/index.yaml"

# "<version> <source commit> <sha256>" of every staging build of chart $1, newest first.
charts() {
  awk -v chart="  $1:" '
    function flush() { if (version && commit && digest) print version, commit, digest; version = commit = digest = "" }
    { sub(/\r$/, "") }
    /^  [^ -].*:$/ { flush(); inside = ($0 == chart); next }
    /^[^ ]/        { flush(); inside = 0; next }
    !inside        { next }
    /^  - /        { flush() }
    { line = $0; gsub(/["\047]/, "", line); split(line, part, " ") }
    line ~ /^      oan\.org\/source-commit: / { commit = part[2] }
    line ~ /^    version: /                  { version = part[2] }
    line ~ /^    digest: /                   { digest = part[2] }
    END { flush() }
  ' "${WORK}/index.yaml" | sort -rV
}
charts "${APP}" > "${WORK}/app"
charts "${GATEWAY}" > "${WORK}/gateway"
[ -s "${WORK}/app" ] || die "no ${APP} chart in the staging channel of oan-helm"

cd "${ROOT}"
TREE="$(git rev-parse --verify 'HEAD^{tree}')"
# Whether commit $1 has this source tree. Trees, not commits: a promoted chart may record the develop commit its image
# was built from, and the gateway chart the staging merge commit.
same_tree() {
  [[ "$1" =~ ^[0-9a-f]{40}$ ]] || return 1
  git cat-file -e "$1^{commit}" 2>/dev/null \
    || git fetch --quiet --no-tags --depth 1 origin "$1" 2>/dev/null </dev/null || return 1
  [ "$(git rev-parse --verify --quiet "$1^{tree}")" = "${TREE}" ]
}
VERSION="" DIGEST=""
while read -r version commit digest; do
  if [[ "${digest}" =~ ^[0-9a-f]{64}$ ]] && same_tree "${commit}"; then
    VERSION="${version}" DIGEST="${digest}"
    break
  fi
done < "${WORK}/app"
[ -n "${VERSION}" ] || die "no staging chart was built from this source tree. Merge staging into main without other changes, and wait for the staging build to publish its chart, then run this build again."

# The routes of the same staging build: app and gateway are released together.
GATEWAY_COMMIT="" GATEWAY_DIGEST=""
read -r GATEWAY_COMMIT GATEWAY_DIGEST < <(awk -v v="${VERSION}" '$1 == v { print $2, $3; exit }' "${WORK}/gateway") || true
[[ "${GATEWAY_DIGEST}" =~ ^[0-9a-f]{64}$ ]] || die "${APP} ${VERSION} is published but ${GATEWAY} ${VERSION} is not: check 'Publish gateway chart' of that staging build"
same_tree "${GATEWAY_COMMIT}" || die "${GATEWAY} ${VERSION} was built from another source tree than ${APP} ${VERSION}"

CHANGED=()
BODY="Points UAT (ATI oan-cluster) at the build tested on staging.\\n"
for entry in "${APP} ${DIGEST}" "${GATEWAY} ${GATEWAY_DIGEST}"; do
  read -r chart digest <<< "${entry}"
  new="${VERSION} ${digest}"
  old="$(git -C "${HELM_REPO}" show "HEAD:$(release_file "${chart}")" 2>/dev/null | tr -d '\r' || true)"
  echo "${chart}: UAT now: ${old:-nothing}"
  echo "${chart}: UAT new: ${new}"
  [ "${old}" = "${new}" ] || CHANGED+=("${chart} ${digest}")
  BODY+="\\n- ${chart}: ${old:-nothing} -> ${VERSION}"
done
if [ "${#CHANGED[@]}" = 0 ]; then echo "oan-helm already releases ${VERSION} to UAT."; exit 0; fi
if [ "${DRY_RUN}" = 1 ]; then echo "DRY_RUN: no pull request opened."; exit 0; fi

# The token goes through files and the environment, never through a URL or an argument.
printf 'header = "Authorization: Bearer %s"\nheader = "Accept: application/vnd.github+json"\n' "${GH_TOKEN}" > "${WORK}/curl.conf"
chmod 600 "${WORK}/curl.conf"
TITLE="release(uat): ${APP} ${VERSION}"

curl -fsS --retry 3 -K "${WORK}/curl.conf" "${API}/repos/${SLUG}/pulls?state=open&base=main&per_page=100" > "${WORK}/open.json"
if grep -qF "\"${TITLE}\"" "${WORK}/open.json"; then echo "A pull request for ${VERSION} is already open."; exit 0; fi

BRANCH="uat/${APP}-${VERSION}-${BUILD_NUMBER}"
SOURCE="$(git rev-parse HEAD)"
cd "${HELM_REPO}"
git sparse-checkout set --no-cone "/$(release_file "${APP}")" "/$(release_file "${GATEWAY}")"
git checkout --quiet -b "${BRANCH}"
mkdir -p environments/ati
for entry in "${CHANGED[@]}"; do
  read -r chart digest <<< "${entry}"
  printf '%s\n' "${VERSION} ${digest}" > "$(release_file "${chart}")"
  git add --sparse "$(release_file "${chart}")"
done
git -c user.name=oan-uat-release -c user.email=ci@openagrinet.invalid commit --quiet -m "${TITLE}"
export GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=http.extraHeader
GIT_CONFIG_VALUE_0="Authorization: Basic $(printf 'x-access-token:%s' "${GH_TOKEN}" | base64 | tr -d '\n')"
export GIT_CONFIG_VALUE_0
git push --quiet origin "HEAD:refs/heads/${BRANCH}"

BODY+="\\n- Source: oan_a2c_service main ${SOURCE}\\n\\nMerging approves the release. Then run ci/deploy-helm-uat.sh from oan_a2c_service main."
printf '{"title":"%s","head":"%s","base":"main","body":"%s"}' "${TITLE}" "${BRANCH}" "${BODY}" > "${WORK}/pr.json"
curl -fsS -K "${WORK}/curl.conf" -X POST --data-binary "@${WORK}/pr.json" "${API}/repos/${SLUG}/pulls" > "${WORK}/created.json" \
  || die "branch ${BRANCH} is pushed but the pull request was not opened: check that the token may open pull requests in ${SLUG}"
grep -o "\"html_url\": *\"[^\"]*/pull/[0-9]*\"" "${WORK}/created.json" | head -1
