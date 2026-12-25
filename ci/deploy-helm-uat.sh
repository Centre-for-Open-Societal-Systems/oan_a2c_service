#!/usr/bin/env bash
# =============================================================================
#  deploy-helm-uat.sh — install the released A2C service and its APISIX routes on
#  UAT (ATI oan-cluster) via Helm. Run by an operator who can reach that cluster,
#  from a checkout of main, after the UAT release pull request in oan-helm is merged.
#
#  Versions: environments/ati/oan-a2c-{service,gateway}.chart in oan-helm ("<version> <sha256>").
#  Values:   helm/environments/uat/ in this repository.
#
#  Helm on this machine:  KUBECONFIG=<oan-cluster kubeconfig> bash ci/deploy-helm-uat.sh
#  Helm on a control-plane node (REMOTE runs a command there):
#    REMOTE="ssh <cp-node>" \
#    HELM="ssh <cp-node> sudo helm --kubeconfig /etc/rancher/rke2/rke2.yaml" \
#    KUBECTL="ssh <cp-node> sudo /var/lib/rancher/rke2/bin/kubectl --kubeconfig /etc/rancher/rke2/rke2.yaml" \
#      bash ci/deploy-helm-uat.sh
#  DRY=1: server-side dry run, nothing is applied.
#
#  No --atomic: a failed install keeps what it created, so it can be inspected and run again.
# =============================================================================
set -euo pipefail

HELM="${HELM:-helm}"
KUBECTL="${KUBECTL:-kubectl}"
NS="${HELM_NAMESPACE:-a2c}"
OAN_HELM="${OAN_HELM_RAW:-https://raw.githubusercontent.com/Centre-for-Open-Societal-Systems/oan-helm/main}"
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
WORK="$(mktemp -d)"
trap 'rm -rf "${WORK}"' EXIT
die() { echo "FAIL: $*" >&2; exit 1; }

# Download and check both charts before anything is installed.
fetch() {
  local chart="$1" version sha256
  curl -fsSL --retry 3 -o "${WORK}/${chart}.release" "${OAN_HELM}/environments/ati/${chart}.chart" \
    || die "no UAT release file in oan-helm (environments/ati/${chart}.chart)"
  read -r version sha256 < "${WORK}/${chart}.release" || true
  [ -n "${version:-}" ] && [ -n "${sha256:-}" ] || die "environments/ati/${chart}.chart must be '<version> <sha256>'"
  curl -fsSL --retry 3 -o "${WORK}/${chart}.tgz" "${OAN_HELM}/repository/staging/${chart}-${version}.tgz" \
    || die "cannot download ${chart}-${version}.tgz"
  [ "$(sha256sum < "${WORK}/${chart}.tgz" | cut -d' ' -f1)" = "${sha256}" ] \
    || die "${chart}-${version}.tgz does not match the sha256 of the UAT release file"
  echo "${version}" > "${WORK}/${chart}.version"
}
fetch oan-a2c-service
fetch oan-a2c-gateway
VERSION="$(cat "${WORK}/oan-a2c-service.version")"
[ "${VERSION}" = "$(cat "${WORK}/oan-a2c-gateway.version")" ] \
  || die "the UAT release files name different versions of the service and the gateway"

# HELM and KUBECTL may hold a command with arguments (ssh ...), so they are not quoted.
for secret in ecr-creds oan-frappe-common-db; do
  $KUBECTL -n "${NS}" get secret "${secret}" >/dev/null || die "cannot read Secret ${secret} in namespace ${NS}"
done
$KUBECTL -n db-proxy get service service-db >/dev/null || die "Service db-proxy/service-db is missing"
$KUBECTL -n api6-gateway get service apisix-redis-master >/dev/null || die "Service api6-gateway/apisix-redis-master is missing"
for secret in a2c-bank-loan-status-webhook a2c-openg2p-consent-webhook; do
  $KUBECTL -n "${NS}" get secret "${secret}" >/dev/null 2>&1 \
    || echo "WARNING: Secret ${secret} is missing in ${NS}: that partner webhook will refuse every call" >&2
done

deploy() {
  local release="$1" chart="$2" timeout="$3"
  local values="${ROOT}/helm/environments/uat/${chart}.yaml" target="${WORK}/${chart}.tgz"
  echo "=== UAT: ${chart} ${VERSION} -> release ${release}, namespace ${NS} ==="
  if [ -n "${REMOTE:-}" ]; then
    target="/tmp/${chart}-${VERSION}.tgz"
    $REMOTE "cat > ${target}" < "${WORK}/${chart}.tgz"
  fi

  echo "=== Pre-flight: server-side dry run ==="
  $HELM upgrade "${release}" "${target}" --install --namespace "${NS}" --values - \
    --dry-run=server --hide-secret < "${values}" > "${WORK}/dry-run.txt"
  grep -E '^ *image:' "${WORK}/dry-run.txt" | sort -u || true

  if [ "${DRY:-0}" = 1 ]; then
    echo "DRY=1: nothing was applied."
  else
    $HELM upgrade "${release}" "${target}" --install --namespace "${NS}" --values - \
      --wait --wait-for-jobs --timeout "${timeout}" < "${values}"
    $HELM history "${release}" --namespace "${NS}" --max 3
  fi
  if [ -n "${REMOTE:-}" ]; then $REMOTE "rm -f ${target}"; fi
}

deploy a2c oan-a2c-service 30m
# After the app: the routes name its Services.
deploy a2c-gateway oan-a2c-gateway 5m

# The partner routes send Frappe $env://A2C_FRAPPE_SERVICE_AUTHORIZATION, which the APISIX pods read at start from their own
# copy of a Secret the service chart generates. After the first install there is no copy yet. Checked last for that reason.
APISIX_NS=api6-gateway
CREDENTIAL=a2c-frappe-service-credential
credential() { $KUBECTL -n "$1" get secret "${CREDENTIAL}" -o "jsonpath={.data.authorization}" 2>/dev/null || true; }
source_value="$(credential "${NS}")"
if [ -z "${source_value}" ]; then
  echo "WARNING: Secret ${CREDENTIAL} is missing in ${NS} (the first install creates it): partner routes cannot reach Frappe" >&2
elif [ "${source_value}" != "$(credential "${APISIX_NS}")" ]; then
  echo "WARNING: Secret ${CREDENTIAL} in ${APISIX_NS} is missing or differs from the one in ${NS}: partner calls will be refused." >&2
  echo "         Upgrade the APISIX release (it copies the Secret) or copy it, then restart the APISIX pods." >&2
fi
$KUBECTL -n "${APISIX_NS}" get apisixconsumer oan-ivr-vendor >/dev/null 2>&1 \
  || echo "WARNING: ApisixConsumer oan-ivr-vendor is missing in ${APISIX_NS}: the IVR vendor's calls will be refused (the APISIX release creates it)" >&2
echo "=== Done ==="
