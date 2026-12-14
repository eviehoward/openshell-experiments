#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "${SCRIPT_DIR}/github-provider.sh"
PROJECT_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"

AGENT_IMAGE="${AGENT_IMAGE:?AGENT_IMAGE must point to the pushed PR Review Agent image}"
OPENSHELL_MIN_VERSION="0.1.8"
NAMESPACE="${OPENSHELL_NAMESPACE:-openshell}"
GATEWAY_ENDPOINT="${OPENSHELL_GATEWAY_ENDPOINT:-https://localhost:18080}"
WORKSPACE="${OPENSHELL_WORKSPACE:-default}"
CONFIG_DIR="$(mktemp -d)"

trap 'rm -rf "${CONFIG_DIR}"' EXIT

for command in oc openshell python3; do
  if ! command -v "${command}" >/dev/null 2>&1; then
    echo "Required command not found: ${command}" >&2
    exit 1
  fi
done

TLS_DIR="${CONFIG_DIR}/openshell/gateways/openshift/mtls"
mkdir -p "${TLS_DIR}"
oc extract "secret/openshell-client-tls" -n "${NAMESPACE}" --to="${TLS_DIR}" --confirm

export GH_CONFIG_DIR="${GH_CONFIG_DIR:-${XDG_CONFIG_HOME:-${HOME}/.config}/gh}"
export XDG_CONFIG_HOME="${CONFIG_DIR}"
export OPENSHELL_GATEWAY="openshift"
export OPENSHELL_GATEWAY_ENDPOINT="${GATEWAY_ENDPOINT}"
export OPENSHELL_WORKSPACE="${WORKSPACE}"

OPENSHELL_VERSION="$(openshell --version | awk '{print $2}')"
if [[ -z "${OPENSHELL_VERSION}" ]]; then
  echo "Could not determine the OpenShell CLI version." >&2
  exit 1
fi
if [[ "$(printf '%s\n' "${OPENSHELL_MIN_VERSION}" "${OPENSHELL_VERSION}" | sort -V | head -n1)" != "${OPENSHELL_MIN_VERSION}" ]]; then
  echo "OpenShell ${OPENSHELL_MIN_VERSION} or newer is required; found ${OPENSHELL_VERSION}." >&2
  exit 1
fi

if [[ "${NAMESPACE}" != "openshell" ]]; then
  echo "OPENSHELL_NAMESPACE must be 'openshell'; the checked-in platform manifest is fixed." >&2
  exit 1
fi

if [[ "${SKIP_PROVIDER_SETUP:-0}" != "1" ]]; then
  OPENSHELL_NAMESPACE="${NAMESPACE}" \
  OPENSHELL_GATEWAY_ENDPOINT="${GATEWAY_ENDPOINT}" \
  OPENSHELL_WORKSPACE="${WORKSPACE}" \
    bash "${SCRIPT_DIR}/configure-providers.sh"
fi

openshell provider get pr-review-enmaas >/dev/null
github_provider="$(NO_COLOR=1 openshell provider get github-pr-reviewer)"
validate_github_provider_type "${github_provider}"
github_profile="$(openshell provider profile export github-pr-reviewer -o json)"
if ! printf '%s' "${github_profile}" | python3 -c 'import json, sys; p = json.load(sys.stdin); sys.exit(not isinstance(p, dict) or p.get("id") != "github-pr-reviewer" or bool(p.get("endpoints") or p.get("binaries")))'; then
  echo "GitHub profile must be endpointless. Run configure-providers.sh with UPDATE_PROVIDER_PROFILES=1." >&2
  exit 1
fi

echo "Deploying PR Review Agent sandbox..."
echo "Image: ${AGENT_IMAGE}"
echo "Gateway: ${GATEWAY_ENDPOINT}"
echo

if ! openshell sandbox get pr-reviewer >/dev/null 2>&1; then
  # A failed lookup can also mean the gateway is unavailable. Never treat that
  # as a fresh installation without confirming the sandbox is absent.
  sandbox_status="$(python3 "${SCRIPT_DIR}/sandbox-exists.py" openshell pr-reviewer)"
else
  sandbox_status=present
fi
if [[ "${sandbox_status}" == present ]]; then
  if [[ "${ALLOW_REVIEW_STATE_RESET:-0}" != "1" ]]; then
    echo "Refusing to replace pr-reviewer: deleting it destroys review state and may skip pending PRs." >&2
    echo "Back up the state and plan a restore, or explicitly set ALLOW_REVIEW_STATE_RESET=1 to discard it." >&2
    exit 1
  fi
  openshell sandbox delete pr-reviewer
  for ((attempt = 1; attempt <= 30; attempt++)); do
    if ! openshell sandbox get pr-reviewer >/dev/null 2>&1; then
      # Do not mistake a gateway connection failure for a completed deletion.
      sandbox_status="$(python3 "${SCRIPT_DIR}/sandbox-exists.py" openshell pr-reviewer)"
      if [[ "${sandbox_status}" == absent ]]; then
        break
      fi
    fi
    if (( attempt == 30 )); then
      echo "Timed out waiting for pr-reviewer sandbox deletion." >&2
      exit 1
    fi
    sleep 2
  done
fi

openshell sandbox create \
  --name pr-reviewer \
  --from "${AGENT_IMAGE}" \
  --policy "${PROJECT_DIR}/policy.yaml" \
  --provider pr-review-enmaas \
  --provider github-pr-reviewer \
  --restart-policy always \
  --detach \
  --no-tty \
  --no-auto-providers \
  --label app=pr-review-agent \
  --env OPENAI_BASE_URL=https://api.enmaas.devshift.net/v1 \
  --env PYTHONUNBUFFERED=1 \
  -- python3 /app/payload/entrypoint.py

echo
echo "PR Review Agent sandbox deployed."
echo
openshell sandbox get pr-reviewer
echo
echo "Follow logs with:"
echo "  bash ${SCRIPT_DIR}/gateway-cli.sh sandbox connect pr-reviewer"
