#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
MANIFESTS="${PROJECT_DIR}/manifests"

OPENSHELL_CHART_VERSION="${OPENSHELL_CHART_VERSION:-0.1.8}"
AGENT_SANDBOX_VERSION="${AGENT_SANDBOX_VERSION:-v1.0.11}"
NAMESPACE="${OPENSHELL_NAMESPACE:-openshell}"

if [[ "${NAMESPACE}" != "openshell" ]]; then
  echo "OPENSHELL_NAMESPACE must be 'openshell'; the checked-in namespace manifest is fixed." >&2
  exit 1
fi

for command in oc helm; do
  if ! command -v "${command}" >/dev/null 2>&1; then
    echo "Required command not found: ${command}" >&2
    exit 1
  fi
done

if ! oc cluster-info >/dev/null 2>&1; then
  echo "Cannot connect to the OpenShift cluster. Check oc login." >&2
  exit 1
fi

# Agent Sandbox v1 removes v1alpha1; Kubernetes rejects the CRD update while
# that version remains in storedVersions, even if no resources use it now.
for crd in sandboxes.agents.x-k8s.io \
  sandboxclaims.extensions.agents.x-k8s.io \
  sandboxtemplates.extensions.agents.x-k8s.io \
  sandboxwarmpools.extensions.agents.x-k8s.io; do
  stored_versions="$(oc get crd "${crd}" --ignore-not-found -o jsonpath='{range .status.storedVersions[*]}{.}{" "}{end}')"
  for version in ${stored_versions}; do
    if [[ "${version}" == "v1alpha1" ]]; then
      echo "Cannot upgrade Agent Sandbox: ${crd} still stores v1alpha1." >&2
      echo "Upgrade to v0.5.x, migrate resources to v1beta1, and prune storedVersions before retrying:" >&2
      echo "https://github.com/kubernetes-sigs/agent-sandbox/blob/v0.5.2/docs/api-migration-guide.md" >&2
      exit 1
    fi
  done
done

# Check all conflicts before changing the cluster. Only the known legacy
# gateway and sandbox objects may be replaced, and only with explicit opt-in.
legacy_resources=()
rotate_legacy_pki=0
remove_legacy_scc=0
namespace="$(oc get namespace "${NAMESPACE}" --ignore-not-found -o name)"
if [[ -n "${namespace}" ]]; then
  for resource in statefulset/openshell service/openshell serviceaccount/openshell \
    serviceaccount/openshell-sandbox role/openshell-sandbox rolebinding/openshell-sandbox; do
    metadata="$(oc -n "${NAMESPACE}" get "${resource}" --ignore-not-found -o jsonpath='{.metadata.name}{"|"}{.metadata.labels.app\.kubernetes\.io/managed-by}{"|"}{.metadata.labels.app\.kubernetes\.io/component}')"
    [[ -n "${metadata}" ]] || continue
    IFS='|' read -r _name managed_by component <<< "${metadata}"
    [[ "${managed_by}" == "Helm" ]] && continue
    expected_component="gateway"
    [[ "${resource}" != "serviceaccount/openshell-sandbox" ]] || expected_component="sandbox"
    if [[ "${component}" != "${expected_component}" ]]; then
      echo "Refusing to replace ${resource}: it lacks the legacy ${expected_component} label. Inspect and remove it manually if appropriate." >&2
      exit 1
    fi
    if [[ "${MIGRATE_LEGACY_OPENSHELL:-0}" != "1" ]]; then
      echo "Legacy ${resource} conflicts with Helm. Back up gateway data and rerun with MIGRATE_LEGACY_OPENSHELL=1." >&2
      exit 1
    fi
    legacy_resources+=("${resource}")
  done

  # The old deployment used a separate client CA and sandbox certificate.
  # They cannot form the chart's single-CA bundle and must be rotated together.
  if [[ ${#legacy_resources[@]} -gt 0 ]]; then
    chart_client="$(oc -n "${NAMESPACE}" get secret/openshell-client-tls --ignore-not-found -o name)"
    chart_jwt="$(oc -n "${NAMESPACE}" get secret/openshell-jwt-keys --ignore-not-found -o name)"
    if [[ -n "${chart_client}" || -n "${chart_jwt}" ]]; then
      echo "Refusing automatic PKI rotation: chart PKI secrets already exist. Inspect the mixed installation manually." >&2
      exit 1
    fi
    rotate_legacy_pki=1
  fi
fi

binding="$(oc get clusterrolebinding/openshell-sandbox-privileged --ignore-not-found -o jsonpath='{.metadata.name}{"|"}{.metadata.labels.app\.kubernetes\.io/component}{"|"}{.roleRef.name}{"|"}{range .subjects[*]}{.kind}{"/"}{.namespace}{"/"}{.name}{";"}{end}')"
if [[ -n "${binding}" ]]; then
  if [[ "${binding}" != 'openshell-sandbox-privileged|sandbox|system:openshift:scc:privileged|ServiceAccount/openshell/openshell-sandbox;' ]]; then
    echo "Refusing to remove unexpected clusterrolebinding/openshell-sandbox-privileged; inspect it manually." >&2
    exit 1
  fi
  if [[ "${MIGRATE_LEGACY_OPENSHELL:-0}" != "1" ]]; then
    echo "Legacy privileged binding found. Back up gateway data and rerun with MIGRATE_LEGACY_OPENSHELL=1." >&2
    exit 1
  fi
  remove_legacy_scc=1
fi

echo "=== OpenShell Platform for PR Review Agent ==="
echo "Chart: ${OPENSHELL_CHART_VERSION}"
echo "Agent Sandbox: ${AGENT_SANDBOX_VERSION}"
echo

echo "[1/3] Installing Agent Sandbox CRDs and controller..."
oc apply -f "https://github.com/kubernetes-sigs/agent-sandbox/releases/download/${AGENT_SANDBOX_VERSION}/sandbox.yaml"
oc -n agent-sandbox-system wait --for=condition=available deployment \
  -l app=agent-sandbox-controller --timeout=120s
echo

echo "[2/3] Creating namespace and applying gateway ingress policy..."
oc apply -f "${MANIFESTS}/00-namespace.yaml"
oc apply -f "${MANIFESTS}/02-network-policy.yaml"
echo

echo "[3/3] Installing OpenShell from the official Helm chart..."
if [[ "${rotate_legacy_pki}" == "1" ]]; then
  echo "Rotating legacy TLS credentials; existing clients must use the new chart credentials."
  oc -n "${NAMESPACE}" delete secret/openshell-server-tls secret/openshell-server-client-ca \
    secret/openshell-sandbox-client-tls --ignore-not-found=true
fi
if [[ "${remove_legacy_scc}" == "1" ]]; then
  oc delete clusterrolebinding/openshell-sandbox-privileged --ignore-not-found=true
fi
# The old manifest-managed gateway has incompatible StatefulSet selectors and
# Service ports. Replace only the preflighted legacy resources.
if [[ -n "${legacy_resources[*]-}" ]]; then
  for resource in "${legacy_resources[@]}"; do
    oc -n "${NAMESPACE}" delete "${resource}" --ignore-not-found=true
  done
  if [[ " ${legacy_resources[*]} " == *" statefulset/openshell "* ]]; then
    oc -n "${NAMESPACE}" wait --for=delete pod/openshell-0 --timeout=120s
  fi
fi
helm upgrade --install openshell oci://ghcr.io/nvidia/openshell/helm-chart \
  --version "${OPENSHELL_CHART_VERSION}" \
  --namespace "${NAMESPACE}" \
  --values "${MANIFESTS}/01-helm-values.yaml" \
  --wait --timeout 5m

for ((attempt = 1; attempt <= 60; attempt++)); do
  if oc -n "${NAMESPACE}" get pod/openshell-0 >/dev/null 2>&1; then
    break
  fi
  if (( attempt == 60 )); then
    echo "Timed out waiting for openshell-0 to be created." >&2
    exit 1
  fi
  sleep 2
done
oc -n "${NAMESPACE}" wait --for=condition=Ready pod/openshell-0 --timeout=120s
echo

echo "=== Platform installation complete ==="
echo
oc get pods -n "${NAMESPACE}"
echo
echo "Next steps:"
echo "  1. Forward the gateway: oc port-forward service/openshell 18080:8080 -n ${NAMESPACE}"
echo "  2. Configure EnMaaS and GitHub providers."
echo "  3. Deploy the persistent pr-reviewer sandbox with scripts/deploy-agent.sh."
