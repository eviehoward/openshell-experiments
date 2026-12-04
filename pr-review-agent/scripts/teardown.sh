#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
NAMESPACE="${OPENSHELL_NAMESPACE:-openshell}"
FULL=false
AGENT_SANDBOX_VERSION="${AGENT_SANDBOX_VERSION:-v1.0.11}"

for arg in "$@"; do
  [[ "${arg}" == "--full" ]] && FULL=true
done

GREEN='\033[0;32m'
YELLOW='\033[1;33m'
BLUE='\033[0;34m'
NC='\033[0m'

log_info() { echo -e "${GREEN}[INFO]${NC} $*"; }
log_warn() { echo -e "${YELLOW}[WARN]${NC} $*"; }
log_step() { echo -e "${BLUE}==>${NC} $*"; }

echo "=========================================="
echo "  PR Review Agent — Teardown"
echo "=========================================="
if [[ "${FULL}" == "true" ]]; then
  log_warn "Full teardown: will delete namespace and all cluster resources"
else
  log_warn "Default teardown: deletes sandbox and providers only"
fi
echo ""
read -r -p "Continue? (y/N) " reply
[[ "${reply}" =~ ^[Yy]$ ]] || { log_info "Teardown cancelled"; exit 0; }

if [[ "${FULL}" == "true" ]]; then
  log_step "Uninstalling the OpenShell Helm release..."
  helm uninstall openshell --namespace "${NAMESPACE}" --ignore-not-found

  oc delete clusterrole openshell-gateway --ignore-not-found=true
  oc delete clusterrolebinding openshell-gateway openshell-sandbox-privileged --ignore-not-found=true

  log_step "Deleting openshell namespace (cascades to all resources)..."
  oc delete namespace "${NAMESPACE}" --ignore-not-found=true

  read -r -p "Remove Agent Sandbox controller? (y/N) " reply
  if [[ "${reply}" =~ ^[Yy]$ ]]; then
    oc delete -f "https://github.com/kubernetes-sigs/agent-sandbox/releases/download/${AGENT_SANDBOX_VERSION}/sandbox.yaml" \
      --ignore-not-found=true
    log_info "Agent Sandbox controller removed"
  fi
else
  # OpenShell 0.1.8+ delete requests allow missing resources and report each outcome.
  log_step "Deleting sandbox..."
  bash "${SCRIPT_DIR}/gateway-cli.sh" sandbox delete pr-reviewer
  log_step "Deleting providers..."
  bash "${SCRIPT_DIR}/gateway-cli.sh" provider delete pr-review-enmaas
  bash "${SCRIPT_DIR}/gateway-cli.sh" provider delete github-pr-reviewer
fi

log_info "Teardown complete."
