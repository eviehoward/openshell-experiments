"""Tests for the hardened sandbox policy and provider profile alignment."""

from pathlib import Path

import yaml


PROJECT_DIR = Path(__file__).resolve().parents[1]


def load_yaml(path: str) -> dict:
    with (PROJECT_DIR / path).open() as handle:
        return yaml.safe_load(handle)


def test_policy_fails_closed_and_restricts_filesystem():
    policy = load_yaml("policy.yaml")

    assert policy["landlock"]["compatibility"] == "hard_requirement"
    assert "/lib64" in policy["filesystem_policy"]["read_only"]
    assert "/proc/self" in policy["filesystem_policy"]["read_only"]
    assert "/proc" not in policy["filesystem_policy"]["read_only"]


def test_policy_binds_github_credentials_per_endpoint():
    policy = load_yaml("policy.yaml")
    endpoints = {
        endpoint["host"]: endpoint
        for network_policy in policy["network_policies"].values()
        for endpoint in network_policy["endpoints"]
    }

    assert set(endpoints) == {
        "api.github.com",
        "github.com",
        "api.enmaas.devshift.net",
    }
    for host in ("api.github.com", "github.com"):
        assert endpoints[host]["credential_binding"] == {"provider": "github-pr-reviewer"}
    assert "credential_binding" not in endpoints["api.enmaas.devshift.net"]
    assert all(endpoint["enforcement"] == "enforce" for endpoint in endpoints.values())


def test_provider_profiles_preserve_endpoint_binary_restrictions():
    profiles = {
        profile["id"]: profile
        for profile in (
            load_yaml("providers/enmaas.yaml"),
            load_yaml("providers/github.yaml"),
        )
    }
    provider_endpoints = {
        (profile_id, endpoint["host"], endpoint["port"])
        for profile_id, profile in profiles.items()
        for endpoint in profile.get("endpoints", [])
    }

    assert provider_endpoints == {
        ("pr-review-enmaas", "api.enmaas.devshift.net", 443),
    }
    assert profiles["pr-review-enmaas"]["binaries"] == ["/usr/local/bin/python3*"]
    assert not profiles["github-pr-reviewer"].get("endpoints")
    assert not profiles["github-pr-reviewer"].get("binaries")

    policies = load_yaml("policy.yaml")["network_policies"]
    assert policies["github_api"]["binaries"] == [{"path": "/usr/bin/gh"}]
    assert policies["github_git"]["binaries"] == [
        {"path": "/usr/bin/git"}, {"path": "/usr/lib/git-core/git-remote-https"},
    ]

    # Provider patterns must cover every binary pattern allowed by each policy.
    # These profiles use exact paths or trailing-star prefix globs.
    for policy in [policies["enmaas"]]:
        for endpoint in policy["endpoints"]:
            matching = [profile for profile in profiles.values() if any(
                (item["host"], item["port"]) == (endpoint["host"], endpoint["port"])
                for item in profile.get("endpoints", [])
            )]
            assert len(matching) == 1
            provider_endpoint = next(
                item for item in matching[0]["endpoints"]
                if (item["host"], item["port"]) == (endpoint["host"], endpoint["port"])
            )
            assert provider_endpoint["protocol"] == endpoint["protocol"]
            assert provider_endpoint["enforcement"] == endpoint["enforcement"]
            assert {
                (rule["allow"]["method"], rule["allow"]["path"])
                for rule in provider_endpoint["rules"]
            } == {
                (rule["allow"]["method"], rule["allow"]["path"])
                for rule in endpoint["rules"]
            }
            for entry in policy["binaries"]:
                path = entry if isinstance(entry, str) else entry["path"]
                assert any(
                    path == pattern or (pattern.endswith("*") and path.startswith(pattern[:-1]))
                    for pattern in matching[0]["binaries"]
                ), (endpoint["host"], path)


def test_policy_matches_python_slim_runtime_binaries():
    policy = load_yaml("policy.yaml")
    binaries = {
        entry if isinstance(entry, str) else entry["path"]
        for network_policy in policy["network_policies"].values()
        for entry in network_policy["binaries"]
    }

    assert "/usr/local/bin/python3*" in binaries
    assert "/usr/lib/git-core/git-remote-https" in binaries


def test_policy_allows_only_review_runtime_egress():
    policy = load_yaml("policy.yaml")
    github_api = policy["network_policies"]["github_api"]["endpoints"][0]
    github_git = policy["network_policies"]["github_git"]["endpoints"][0]
    enmaas = policy["network_policies"]["enmaas"]["endpoints"][0]

    def allowed(endpoint) -> set[tuple[str, str]]:
        return {
            (rule["allow"]["method"], rule["allow"]["path"])
            for rule in endpoint["rules"]
        }

    assert allowed(github_api) == {
        ("GET", "/user"),
        ("GET", "/rate_limit"),
        ("GET", "/repos/**"),
        ("POST", "/repos/*/*/pulls/*/reviews"),
    }
    assert allowed(github_git) == {
        ("GET", "/**/info/refs*"),
        ("POST", "/**/git-upload-pack"),
    }
    assert allowed(enmaas) == {("POST", "/v1/chat/completions")}


def test_provider_profile_matches_runtime_github_reads():
    endpoint = load_yaml("policy.yaml")["network_policies"]["github_api"]["endpoints"][0]
    paths = {
        (rule["allow"]["method"], rule["allow"]["path"])
        for rule in endpoint["rules"]
    }

    assert ("GET", "/user") in paths
    assert ("GET", "/rate_limit") in paths
    assert ("GET", "/repos/**") in paths
