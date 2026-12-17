#!/usr/bin/env bash
# Provenance of the A2C image: which commits of the Frappe apps it holds.
#
# frappe_docker installs the apps of apps.json by branch name (bench get-app --branch), not by commit, so the image
# holds whatever the branch heads are while it builds. This script pins that down around the build:
#
#   ci/build_provenance.sh before   records the heads of oan_a2c_service (BRANCH_NAME), oan_auth_service and
#                                   oan_messaging_service (AUTH_BRANCH) in .build/provenance.env, and stops unless
#                                   oan_a2c_service's head is GIT_COMMIT, the commit this build checked out
#   ci/build_provenance.sh labels   the docker --label arguments that carry them: org.opencontainers.image.revision
#                                   (GIT_COMMIT) and .source, org.oan.oan_auth_service.revision,
#                                   org.oan.oan_messaging_service.revision, org.oan.frappe.revision
#   ci/build_provenance.sh after    stops when any of those heads moved during the build: the image could then hold
#                                   another commit than its labels say, so it must not be pushed
#
# A head that moved before the build means a newer commit is on the way; its own build publishes it. main promotes
# only an image whose revision label has main's tree (ci/a2c_main.py), so an image without these labels never
# reaches prod. Needs git and network access to GitHub; no credentials.
set -euo pipefail
cd "$(dirname "$0")/.."
: "${GIT_COMMIT:?GIT_COMMIT not set}" "${BRANCH_NAME:?BRANCH_NAME not set}" "${AUTH_BRANCH:?AUTH_BRANCH not set}"
ORG=https://github.com/Centre-for-Open-Societal-Systems
FRAPPE_PATH=${FRAPPE_PATH:-https://github.com/frappe/frappe}
FRAPPE_BRANCH=${FRAPPE_BRANCH:-version-16}
record=.build/provenance.env
stop() { echo "STOP: $*" >&2; exit 1; }

head_of() {
  local sha
  sha=$(git ls-remote "$1" "refs/heads/$2" | cut -f1)
  [[ $sha =~ ^[0-9a-f]{40}$ ]] || stop "cannot read the head of $2 in $1"
  echo "$sha"
}

state() {
  printf 'APP_COMMIT=%s\n' "$(head_of "$ORG/oan_a2c_service.git" "$BRANCH_NAME")"
  printf 'AUTH_COMMIT=%s\n' "$(head_of "$ORG/oan_auth_service.git" "$AUTH_BRANCH")"
  printf 'CONNECTOR_COMMIT=%s\n' "$(head_of "$ORG/oan_messaging_service.git" "$AUTH_BRANCH")"
  printf 'FRAPPE_COMMIT=%s\n' "$(head_of "$FRAPPE_PATH" "$FRAPPE_BRANCH")"
}

case "${1:-}" in
  before)
    mkdir -p .build
    state > "$record"
    app=$(sed -n 's/^APP_COMMIT=//p' "$record")
    [ "$app" = "$GIT_COMMIT" ] || stop "$BRANCH_NAME is at $app, not at $GIT_COMMIT (this build's commit): the image would \
not be this commit. The build of $app publishes it."
    echo "provenance: $(tr '\n' ' ' < "$record")"
    ;;
  labels)
    [ -s "$record" ] || stop "run 'ci/build_provenance.sh before' first"
    # shellcheck disable=SC1090
    . "$record"
    printf -- '--label org.opencontainers.image.revision=%s ' "$GIT_COMMIT"
    printf -- '--label org.opencontainers.image.source=%s ' "$ORG/oan_a2c_service"
    printf -- '--label org.oan.oan_auth_service.revision=%s ' "$AUTH_COMMIT"
    printf -- '--label org.oan.oan_messaging_service.revision=%s ' "$CONNECTOR_COMMIT"
    printf -- '--label org.oan.frappe.revision=%s\n' "$FRAPPE_COMMIT"
    ;;
  after)
    [ -s "$record" ] || stop "run 'ci/build_provenance.sh before' first"
    now=$(state)
    [ "$now" = "$(cat "$record")" ] || stop "a branch moved while the image was built, so it may hold other commits than \
its labels say; it is not pushed (the next build publishes the new head):
$(diff <(cat "$record") <(echo "$now") || true)"
    echo "provenance: unchanged during the build"
    ;;
  *) stop "usage: ci/build_provenance.sh before|labels|after" ;;
esac
