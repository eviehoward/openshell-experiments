#!/usr/bin/env bash
set -euo pipefail

NAMESPACE="${OPENSHELL_NAMESPACE:-openshell}"
GATEWAY_ENDPOINT="${OPENSHELL_GATEWAY_ENDPOINT:-https://localhost:18080}"
WORKSPACE="${OPENSHELL_WORKSPACE:-default}"
CONFIG_DIR="$(mktemp -d)"

trap 'rm -rf "${CONFIG_DIR}"' EXIT

if [[ "${NAMESPACE}" != "openshell" ]]; then
  echo "OPENSHELL_NAMESPACE must be 'openshell'; the checked-in platform manifest is fixed." >&2
  exit 1
fi

for required_command in oc openshell; do
  if ! command -v "${required_command}" >/dev/null 2>&1; then
    echo "Required command not found: ${required_command}" >&2
    exit 1
  fi
done

TLS_DIR="${CONFIG_DIR}/openshell/gateways/openshift/mtls"
mkdir -p "${TLS_DIR}"
oc extract "secret/openshell-client-tls" -n "${NAMESPACE}" --to="${TLS_DIR}" --confirm 1>&2

export XDG_CONFIG_HOME="${CONFIG_DIR}"
export OPENSHELL_GATEWAY="openshift"
export OPENSHELL_GATEWAY_ENDPOINT="${GATEWAY_ENDPOINT}"
export OPENSHELL_WORKSPACE="${WORKSPACE}"

openshell "$@"
