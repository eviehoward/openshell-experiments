#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "${SCRIPT_DIR}/github-provider.sh"
REPO_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
PROVIDERS_DIR="${REPO_DIR}/providers"

NAMESPACE="${OPENSHELL_NAMESPACE:-openshell}"
GH_SAVED_CONFIG_DIR="${GH_CONFIG_DIR:-${XDG_CONFIG_HOME:-${HOME}/.config}/gh}"
GATEWAY_ENDPOINT="${OPENSHELL_GATEWAY_ENDPOINT:-https://localhost:18080}"
CONFIG_DIR="$(mktemp -d)"

trap 'rm -rf "${CONFIG_DIR}"' EXIT

if [[ "${NAMESPACE}" != "openshell" ]]; then
  echo "OPENSHELL_NAMESPACE must be 'openshell'; the checked-in platform manifest is fixed." >&2
  exit 1
fi

for command in oc openshell; do
  if ! command -v "${command}" >/dev/null 2>&1; then
    echo "Required command not found: ${command}" >&2
    exit 1
  fi
done

TLS_DIR="${CONFIG_DIR}/openshell/gateways/openshift/mtls"
mkdir -p "${TLS_DIR}"
oc extract "secret/openshell-client-tls" -n "${NAMESPACE}" --to="${TLS_DIR}" --confirm

export XDG_CONFIG_HOME="${CONFIG_DIR}"
export OPENSHELL_GATEWAY="openshift"
export OPENSHELL_GATEWAY_ENDPOINT="${GATEWAY_ENDPOINT}"
export OPENSHELL_WORKSPACE="${OPENSHELL_WORKSPACE:-default}"

configure_profile() {
  local profile_id="$1"
  local definition="${PROVIDERS_DIR}/$2"
  local update_file="${CONFIG_DIR}/${profile_id}.yaml"
  local installed version

  if ! openshell provider profile describe "${profile_id}" >/dev/null 2>&1; then
    openshell provider profile lint --file "${definition}"
    openshell provider profile import --file "${definition}"
  elif [[ "${UPDATE_PROVIDER_PROFILES:-0}" == "1" ]]; then
    installed="$(openshell provider profile export "${profile_id}" -o yaml)"
    version="$(awk '/^resource_version:[[:space:]]/ && NF == 2 { print $2 }' <<< "${installed}")"
    if [[ ! "${version}" =~ ^[0-9]+$ ]]; then
      echo "Could not read resource_version for ${profile_id}." >&2
      return 1
    fi
    {
      printf 'resource_version: %s\n' "${version}"
      cat "${definition}"
    } > "${update_file}"
    openshell provider profile update "${profile_id}" --file "${update_file}"
  else
    echo "Using existing ${profile_id} profile."
  fi
}

configure_profile pr-review-enmaas enmaas.yaml
configure_profile github-pr-reviewer github.yaml

if ! openshell provider get pr-review-enmaas >/dev/null 2>&1; then
  if [[ -z "${OPENAI_API_KEY:-}" ]]; then
    if [[ ! -t 0 ]]; then
      echo "Set OPENAI_API_KEY to your EnMaaS API key before running this script." >&2
      exit 1
    fi
    read -r -s -p "EnMaaS API key: " OPENAI_API_KEY
    echo
  fi
  if [[ -z "${OPENAI_API_KEY}" ]]; then
    echo "The EnMaaS API key must not be empty." >&2
    exit 1
  fi
  export OPENAI_API_KEY
  openshell provider create \
    --name pr-review-enmaas \
    --type pr-review-enmaas \
    --credential OPENAI_API_KEY
fi

if github_provider="$(NO_COLOR=1 openshell provider get github-pr-reviewer 2>/dev/null)"; then
  validate_github_provider_type "${github_provider}"
else
  if [[ -z "${GITHUB_TOKEN:-}" ]]; then
    if command -v gh >/dev/null 2>&1; then
      GITHUB_TOKEN="$(GH_CONFIG_DIR="${GH_SAVED_CONFIG_DIR}" gh auth token 2>/dev/null || true)"
    fi
  fi
  if [[ -z "${GITHUB_TOKEN:-}" ]]; then
    if [[ ! -t 0 ]]; then
      echo "Set GITHUB_TOKEN, authenticate with gh, or run this script from a terminal." >&2
      exit 1
    fi
    read -r -s -p "GitHub token: " GITHUB_TOKEN
    echo
  fi
  if [[ -z "${GITHUB_TOKEN}" ]]; then
    echo "The GitHub token must not be empty." >&2
    exit 1
  fi
  export GITHUB_TOKEN
  openshell provider create \
    --name github-pr-reviewer \
    --type github-pr-reviewer \
    --credential GITHUB_TOKEN
fi

openshell provider list
