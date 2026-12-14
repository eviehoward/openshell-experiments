# Shared validation for an existing GitHub provider.
validate_github_provider_type() {
  local provider_type
  provider_type="$(awk '$1 == "Type:" && NF == 2 { print $2 }' <<< "$1")"
  if [[ "${provider_type}" != "github-pr-reviewer" ]]; then
    printf 'Provider github-pr-reviewer has type %s. Expected github-pr-reviewer. See the README migration steps.\n' \
      "${provider_type:-unknown}" >&2
    return 1
  fi
}
