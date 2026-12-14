#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
if [[ $# -ne 0 ]]; then
  echo "Usage: bash ${SCRIPT_DIR}/teardown.sh (shared OpenShell infrastructure is not removed)" >&2
  exit 1
fi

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
log_warn "Deletes the PR reviewer sandbox (including its review state) and its providers."
echo ""
read -r -p "Continue? (y/N) " reply
[[ "${reply}" =~ ^[Yy]$ ]] || { log_info "Teardown cancelled"; exit 0; }

if ! command -v python3 >/dev/null 2>&1; then
  echo "python3 is required to check sandbox deletion." >&2
  exit 1
fi

# OpenShell 0.1.8+ delete requests allow missing resources and report each outcome.
log_step "Deleting sandbox..."
bash "${SCRIPT_DIR}/gateway-cli.sh" sandbox delete pr-reviewer
for ((attempt = 1; attempt <= 30; attempt++)); do
  sandbox_status="$(python3 "${SCRIPT_DIR}/sandbox-exists.py" "${SCRIPT_DIR}/gateway-cli.sh" pr-reviewer)"
  if [[ "${sandbox_status}" == absent ]]; then
    break
  fi
  if (( attempt == 30 )); then
    echo "Timed out waiting for pr-reviewer sandbox deletion." >&2
    exit 1
  fi
  sleep 2
done
log_step "Deleting providers..."
provider_delete_failed=false
for provider in pr-review-enmaas github-pr-reviewer; do
  if ! bash "${SCRIPT_DIR}/gateway-cli.sh" provider delete "${provider}"; then
    log_warn "Failed to delete provider ${provider}."
    provider_delete_failed=true
  fi
done
if [[ "${provider_delete_failed}" == "true" ]]; then
  echo "Provider teardown incomplete; retry after resolving the errors above." >&2
  exit 1
fi

log_info "Teardown complete."
