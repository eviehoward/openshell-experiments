"""Exercise deployment safety checks without a live cluster or gateway."""
import os
from pathlib import Path
import subprocess

import pytest


SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"


@pytest.fixture
def commands(tmp_path):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    log = tmp_path / "commands.log"

    def add(name, body):
        path = bindir / name
        if name == "openshell":
            body = '''
if [[ "$1 $2 $3" == "provider profile export" ]]; then
  if [[ -n "${TEST_GITHUB_PROFILE:-}" ]]; then echo "$TEST_GITHUB_PROFILE"; else echo '{"id":"github-pr-reviewer"}'; fi
  exit 0
fi
''' + body
        path.write_text("#!/bin/bash\nset -e\nprintf '%s\\n' \"" + name + " $*\" >> \"$COMMAND_LOG\"\n" + body)
        path.chmod(0o755)

    env = os.environ.copy()
    env.update(PATH=f"{bindir}:{env['PATH']}", COMMAND_LOG=str(log))
    return add, env, log


def run_script(name, env, *args, input=None):
    return subprocess.run(
        ["bash", str(SCRIPTS / name), *args], env=env, text=True,
        capture_output=True, input=input,
    )


@pytest.mark.parametrize(
    ("metadata", "migrate", "success", "message"),
    [
        ("openshell||gateway", "0", False, "MIGRATE_LEGACY_OPENSHELL=1"),
        ("openshell||", "1", False, "manually"),
        ("openshell||gateway", "1", True, ""),
        ("openshell|Helm|gateway", "1", True, ""),
        ("", "0", True, ""),
    ],
)
def test_legacy_preflight(commands, metadata, migrate, success, message):
    add, env, log = commands
    add("oc", '''
if [[ "$1 $2" == "get namespace" ]]; then echo namespace/openshell; fi
if [[ "$1 $3 $4" == "-n get service/openshell" ]]; then printf '%s' "$TEST_METADATA"; fi
''')
    add("helm", "")
    env.update(TEST_METADATA=metadata, MIGRATE_LEGACY_OPENSHELL=migrate)
    result = run_script("deploy.sh", env)
    calls = log.read_text()
    assert (result.returncode == 0) == success, result.stderr
    assert message in result.stderr
    if not success:
        assert "oc apply" not in calls
        assert "helm upgrade" not in calls
    assert ("oc -n openshell delete service/openshell" in calls) == (
        metadata == "openshell||gateway" and migrate == "1"
    )


def test_preflight_stops_when_namespace_lookup_fails(commands):
    add, env, log = commands
    add("oc", '''
if [[ "$1 $2" == "get namespace" ]]; then echo 'access denied' >&2; exit 1; fi
''')
    add("helm", "")
    result = run_script("deploy.sh", env)
    assert result.returncode != 0
    assert "access denied" in result.stderr
    assert "oc apply" not in log.read_text()


@pytest.mark.parametrize("crd, versions, blocked", [
    ("sandboxes.agents.x-k8s.io", "v1alpha1 v1beta1 ", True),
    ("sandboxclaims.extensions.agents.x-k8s.io", "v1alpha1 v1beta1 ", True),
    ("sandboxtemplates.extensions.agents.x-k8s.io", "v1alpha1 v1beta1 ", True),
    ("sandboxwarmpools.extensions.agents.x-k8s.io", "v1alpha1 v1beta1 ", True),
    ("sandboxes.agents.x-k8s.io", "v1beta1 ", False),
    ("sandboxes.agents.x-k8s.io", "", False),
])
def test_agent_sandbox_storage_preflight(commands, crd, versions, blocked):
    add, env, log = commands
    add("oc", '''
if [[ "$1 $2 $3" == "get crd $TEST_CRD" ]]; then printf '%s' "$TEST_VERSIONS"; fi
''')
    add("helm", "")
    env.update(TEST_CRD=crd, TEST_VERSIONS=versions)
    result = run_script("deploy.sh", env)
    assert (result.returncode != 0) == blocked, result.stderr
    if blocked:
        assert crd in result.stderr
        assert "v0.5" in result.stderr
        assert "oc apply" not in log.read_text()
        assert "helm upgrade" not in log.read_text()


def test_agent_sandbox_storage_preflight_stops_on_lookup_error(commands):
    add, env, log = commands
    add("oc", '''
if [[ "$1 $2" == "get crd" ]]; then echo 'access denied' >&2; exit 1; fi
''')
    add("helm", "")
    result = run_script("deploy.sh", env)
    assert result.returncode != 0
    assert "access denied" in result.stderr
    assert "oc apply" not in log.read_text()


@pytest.mark.parametrize("chart_secret", ["", "openshell-client-tls", "openshell-jwt-keys"])
def test_migration_rotates_legacy_pki_before_gateway_removal(commands, chart_secret):
    add, env, log = commands
    add("oc", '''
if [[ "$1 $2" == "get namespace" ]]; then echo namespace/openshell; fi
if [[ "$1 $3 $4" == "-n get service/openshell" ]]; then printf 'openshell||gateway'; fi
if [[ "$1 $3 $4" == "-n get secret/$CHART_SECRET" && -n "$CHART_SECRET" ]]; then echo "secret/$CHART_SECRET"; fi
''')
    add("helm", "")
    env.update(MIGRATE_LEGACY_OPENSHELL="1", CHART_SECRET=chart_secret)
    result = run_script("deploy.sh", env)
    calls = log.read_text()
    if chart_secret:
        assert result.returncode != 0
        assert "mixed installation" in result.stderr
        assert "oc apply" not in calls
    else:
        assert result.returncode == 0, result.stderr
        assert calls.index("delete secret/openshell-server-tls") < calls.index("delete service/openshell")
        assert calls.index("delete service/openshell") < calls.index("helm upgrade")


@pytest.mark.parametrize("wait_fails", [False, True])
def test_legacy_gateway_pod_removed_before_helm(commands, wait_fails):
    add, env, log = commands
    add("oc", '''
if [[ "$1 $2" == "get namespace" ]]; then echo namespace/openshell; fi
if [[ "$1 $3 $4" == "-n get statefulset/openshell" ]]; then printf 'openshell||gateway'; fi
if [[ "$1 $3 $4" == "-n wait --for=delete" && "$WAIT_FAILS" == 1 ]]; then exit 1; fi
''')
    add("helm", "")
    env.update(MIGRATE_LEGACY_OPENSHELL="1", WAIT_FAILS=str(int(wait_fails)))
    result = run_script("deploy.sh", env)
    calls = log.read_text()
    assert calls.index("delete statefulset/openshell") < calls.index("wait --for=delete pod/openshell-0")
    if wait_fails:
        assert result.returncode != 0
        assert "helm upgrade" not in calls
    else:
        assert result.returncode == 0, result.stderr
        assert calls.index("wait --for=delete pod/openshell-0") < calls.index("helm upgrade")


@pytest.mark.parametrize("binding,migrate,success", [
    ("openshell-sandbox-privileged|sandbox|system:openshift:scc:privileged|ServiceAccount/openshell/openshell-sandbox;", "1", True),
    ("openshell-sandbox-privileged|sandbox|system:openshift:scc:privileged|ServiceAccount/openshell/openshell-sandbox;", "0", False),
    ("openshell-sandbox-privileged|sandbox|other|ServiceAccount/openshell/openshell-sandbox;", "1", False),
])
def test_migration_checks_and_removes_only_known_scc_binding(commands, binding, migrate, success):
    add, env, log = commands
    add("oc", '''
if [[ "$1 $2" == "get clusterrolebinding/openshell-sandbox-privileged" ]]; then printf '%s' "$TEST_BINDING"; fi
''')
    add("helm", "")
    env.update(TEST_BINDING=binding, MIGRATE_LEGACY_OPENSHELL=migrate)
    result = run_script("deploy.sh", env)
    calls = log.read_text()
    assert (result.returncode == 0) == success, result.stderr
    assert ("oc delete clusterrolebinding/openshell-sandbox-privileged" in calls) == success
    if not success:
        assert "oc apply" not in calls


@pytest.mark.parametrize("migrate", ["0", "1"])
def test_sandbox_legacy_resources_require_opt_in(commands, migrate):
    add, env, log = commands
    add("oc", '''
if [[ "$1 $2" == "get namespace" ]]; then echo namespace/openshell; fi
if [[ "$1" == "-n" && "$3" == "get" ]]; then
  case "$4" in
    serviceaccount/openshell-sandbox) printf 'openshell-sandbox||sandbox';;
    role/openshell-sandbox|rolebinding/openshell-sandbox) printf 'openshell-sandbox||gateway';;
  esac
fi
''')
    add("helm", "")
    env["MIGRATE_LEGACY_OPENSHELL"] = migrate
    result = run_script("deploy.sh", env)
    calls = log.read_text()
    if migrate == "0":
        assert result.returncode != 0
        assert "MIGRATE_LEGACY_OPENSHELL=1" in result.stderr
        assert "oc apply" not in calls
        assert "oc -n openshell delete" not in calls
    else:
        assert result.returncode == 0, result.stderr
        for resource in ("serviceaccount", "role", "rolebinding"):
            assert f"oc -n openshell delete {resource}/openshell-sandbox" in calls


def test_sandbox_legacy_preflight_rejects_unexpected_label(commands):
    add, env, log = commands
    add("oc", '''
if [[ "$1 $2" == "get namespace" ]]; then echo namespace/openshell; fi
if [[ "$1 $3 $4" == "-n get serviceaccount/openshell-sandbox" ]]; then
  printf 'openshell-sandbox||gateway'
fi
''')
    add("helm", "")
    env["MIGRATE_LEGACY_OPENSHELL"] = "1"
    result = run_script("deploy.sh", env)
    assert result.returncode != 0
    assert "legacy sandbox label" in result.stderr
    assert "oc apply" not in log.read_text()


@pytest.mark.parametrize("exists", [True, False])
def test_deploy_surfaces_sandbox_delete_failure(commands, exists):
    add, env, log = commands
    add("oc", "")
    add("openshell", '''
case "$1 $2" in
  "--version ") echo 'openshell 0.1.8';;
  "provider get") [[ "$3" != github-pr-reviewer ]] || echo '  Type: github-pr-reviewer';;
  "sandbox get") [[ "$SANDBOX_EXISTS" == 1 ]] || exit 1;;
  "sandbox list") echo '{"sandboxes": [], "next_page_token": ""}';;
  "sandbox delete") echo 'delete failed' >&2; exit 1;;
esac
''')
    env.update(AGENT_IMAGE="example/agent", SKIP_PROVIDER_SETUP="1", ALLOW_REVIEW_STATE_RESET="1", SANDBOX_EXISTS="1" if exists else "0")
    result = run_script("deploy-agent.sh", env)
    calls = log.read_text()
    if exists:
        assert result.returncode != 0
        assert "delete failed" in result.stderr
        assert "openshell sandbox create" not in calls
    else:
        assert result.returncode != 0  # final sandbox get still reports absent in this stub
        assert "openshell sandbox delete" not in calls
        assert "openshell sandbox create" in calls


def test_deploy_stops_when_sandbox_lookup_and_list_fail(commands):
    add, env, log = commands
    add("oc", "")
    add("openshell", '''
case "$1 $2" in
  "--version ") echo 'openshell 0.1.8';;
  "provider get") [[ "$3" != github-pr-reviewer ]] || echo '  Type: github-pr-reviewer';;
  "sandbox get"|"sandbox list") echo 'gateway unavailable' >&2; exit 1;;
esac
''')
    env.update(AGENT_IMAGE="example/agent", SKIP_PROVIDER_SETUP="1")
    result = run_script("deploy-agent.sh", env)
    assert result.returncode != 0
    assert "gateway unavailable" in result.stderr
    assert "openshell sandbox create" not in log.read_text()
    assert "openshell sandbox delete" not in log.read_text()


def test_deploy_refuses_to_destroy_existing_review_state(commands):
    add, env, log = commands
    add("oc", "")
    add("openshell", '''
case "$1 $2" in
  "--version ") echo 'openshell 0.1.8';;
  "provider get") [[ "$3" != github-pr-reviewer ]] || echo '  Type: github-pr-reviewer';;
esac
''')
    env.update(AGENT_IMAGE="example/agent", SKIP_PROVIDER_SETUP="1")
    env.pop("ALLOW_REVIEW_STATE_RESET", None)
    result = run_script("deploy-agent.sh", env)
    assert result.returncode != 0
    assert "destroys review state" in result.stderr
    assert "openshell sandbox delete" not in log.read_text()


def test_gateway_wrapper_keeps_extraction_output_off_stdout(commands):
    add, env, _ = commands
    add("oc", "echo extracted-file\n")
    add("openshell", "echo '{\"providers\": []}'\n")
    result = subprocess.run(
        ["bash", str(SCRIPTS / "gateway-cli.sh"), "provider", "list", "-o", "json"],
        env=env, text=True, capture_output=True,
    )
    assert result.returncode == 0
    assert result.stdout.strip() == '{"providers": []}'
    assert "extracted-file" in result.stderr


@pytest.mark.parametrize("mode", ["eventual", "timeout", "gateway_failure"])
def test_deploy_waits_for_deleted_sandbox(commands, tmp_path, mode):
    add, env, log = commands
    add("oc", "")
    add("sleep", "")
    add("openshell", '''
case "$1 $2" in
  "--version ") echo 'openshell 0.1.8';;
  "provider get") [[ "$3" != github-pr-reviewer ]] || echo '  Type: github-pr-reviewer';;
  "sandbox get")
    count=0
    [[ ! -f "$COUNT_FILE" ]] || read -r count < "$COUNT_FILE"
    count=$((count + 1))
    echo "$count" > "$COUNT_FILE"
    if [[ "$TEST_MODE" == timeout || "$count" -le 3 || "$count" -ge 5 ]]; then exit 0; fi
    exit 1;;
  "sandbox list")
    [[ "$TEST_MODE" != gateway_failure ]] || exit 1
    echo '{"sandboxes": [], "next_page_token": ""}';;
esac
''')
    env.update(AGENT_IMAGE="example/agent", SKIP_PROVIDER_SETUP="1", ALLOW_REVIEW_STATE_RESET="1",
               COUNT_FILE=str(tmp_path / "count"), TEST_MODE=mode)
    result = run_script("deploy-agent.sh", env)
    calls = log.read_text()
    assert "openshell sandbox delete pr-reviewer" in calls
    if mode == "eventual":
        assert result.returncode == 0, result.stderr
        assert calls.index("openshell sandbox list -o json") < calls.index("openshell sandbox create")
        assert calls.count("sleep 2") == 2
    else:
        assert result.returncode != 0
        assert "openshell sandbox create" not in calls
        if mode == "timeout":
            assert "Timed out waiting" in result.stderr


@pytest.mark.parametrize("mode", ["present_then_absent", "later_page_failure"])
def test_deploy_checks_later_sandbox_pages(commands, tmp_path, mode):
    add, env, log = commands
    add("oc", "")
    add("sleep", "")
    add("openshell", '''
case "$1 $2" in
  "--version ") echo 'openshell 0.1.8';;
  "provider get") [[ "$3" != github-pr-reviewer ]] || echo '  Type: github-pr-reviewer';;
  "sandbox get")
    [[ ! -f "$COUNT_FILE.created" ]] || exit 0
    if [[ ! -f "$COUNT_FILE" ]]; then touch "$COUNT_FILE"; exit 0; fi
    exit 1;;
  "sandbox create") touch "$COUNT_FILE.created";;
  "sandbox list")
    if [[ "$5" != --page-token ]]; then
      echo '{"sandboxes":[{"name":"other"}],"next_page_token":"next"}'
    elif [[ "$TEST_MODE" == later_page_failure ]]; then
      exit 1
    elif [[ ! -f "$COUNT_FILE.page" ]]; then
      touch "$COUNT_FILE.page"
      echo '{"sandboxes":[{"name":"pr-reviewer"}],"next_page_token":""}'
    else
      echo '{"sandboxes":[],"next_page_token":""}'
    fi;;
esac
''')
    env.update(AGENT_IMAGE="example/agent", SKIP_PROVIDER_SETUP="1", ALLOW_REVIEW_STATE_RESET="1",
               COUNT_FILE=str(tmp_path / "count"), TEST_MODE=mode)
    result = run_script("deploy-agent.sh", env)
    calls = log.read_text()
    assert "openshell sandbox list -o json --page-token next" in calls
    if mode == "present_then_absent":
        assert result.returncode == 0, result.stderr
        assert calls.count("sleep 2") == 1
        assert "openshell sandbox create" in calls
    else:
        assert result.returncode != 0
        assert "openshell sandbox create" not in calls


def test_deploy_rejects_old_github_profile(commands):
    add, env, log = commands
    add("oc", "")
    add("openshell", '''
case "$1 $2" in
  "--version ") echo 'openshell 0.1.8';;
  "provider get") [[ "$3" != github-pr-reviewer ]] || echo '  Type: github-pr-reviewer';;
esac
''')
    env.update(AGENT_IMAGE="example/agent", SKIP_PROVIDER_SETUP="1",
               TEST_GITHUB_PROFILE='{"endpoints":[{"host":"github.com"}]}')
    result = run_script("deploy-agent.sh", env)
    assert result.returncode != 0
    assert "UPDATE_PROVIDER_PROFILES=1" in result.stderr
    assert "openshell sandbox create" not in log.read_text()


@pytest.mark.parametrize("argument", ["--full", "--unknown"])
def test_teardown_rejects_shared_infrastructure_removal(commands, argument):
    add, env, log = commands
    add("oc", "")
    add("helm", "")
    result = run_script("teardown.sh", env, argument, input="y\n")
    assert result.returncode != 0
    assert "shared OpenShell infrastructure is not removed" in result.stderr
    assert not log.exists()


def test_default_teardown_stops_on_gateway_failure(commands):
    add, env, log = commands
    add("oc", "exit 1\n")
    add("openshell", "")
    result = run_script("teardown.sh", env, input="y\n")
    assert result.returncode != 0
    assert "oc extract" in log.read_text()
    assert "Teardown complete" not in result.stdout


def test_default_teardown_deletes_only_reviewer_resources(commands):
    add, env, log = commands
    add("oc", "")
    add("openshell", '''
if [[ "$1 $2" == "sandbox list" ]]; then echo '{"sandboxes": [], "next_page_token": ""}'; fi
''')
    result = run_script("teardown.sh", env, input="y\n")
    assert result.returncode == 0, result.stderr
    calls = log.read_text()
    assert "openshell sandbox delete pr-reviewer" in calls
    assert "openshell provider delete pr-review-enmaas" in calls
    assert "openshell provider delete github-pr-reviewer" in calls
    assert "helm " not in calls
    assert "oc delete" not in calls
    assert "Teardown complete" in result.stdout


def test_teardown_attempts_both_provider_deletions_after_failure(commands):
    add, env, log = commands
    add("oc", "")
    add("openshell", '''
if [[ "$1 $2" == "sandbox list" ]]; then echo '{"sandboxes": [], "next_page_token": ""}'; fi
if [[ "$1 $2 $3" == "provider delete pr-review-enmaas" ]]; then
  echo 'provider deletion failed' >&2
  exit 1
fi
''')
    result = run_script("teardown.sh", env, input="y\n")
    assert result.returncode != 0
    assert "provider deletion failed" in result.stderr
    assert "Provider teardown incomplete" in result.stderr
    assert "openshell provider delete github-pr-reviewer" in log.read_text()
    assert "Teardown complete" not in result.stdout


@pytest.mark.parametrize("mode", ["eventual", "timeout", "gateway_failure"])
def test_teardown_waits_for_sandbox_deletion(commands, tmp_path, mode):
    add, env, log = commands
    add("oc", "")
    add("sleep", "")
    add("openshell", '''
if [[ "$1 $2" == "sandbox list" ]]; then
  [[ "$TEST_MODE" != gateway_failure ]] || exit 1
  count=0
  [[ ! -f "$COUNT_FILE" ]] || read -r count < "$COUNT_FILE"
  count=$((count + 1))
  echo "$count" > "$COUNT_FILE"
  if [[ "$TEST_MODE" == timeout || "$count" -lt 3 ]]; then
    echo '{"sandboxes": [{"name": "pr-reviewer"}], "next_page_token": ""}'
  else
    echo '{"sandboxes": [], "next_page_token": ""}'
  fi
fi
''')
    env.update(COUNT_FILE=str(tmp_path / "count"), TEST_MODE=mode)
    result = run_script("teardown.sh", env, input="y\n")
    calls = log.read_text()
    if mode == "eventual":
        assert result.returncode == 0, result.stderr
        assert calls.count("openshell sandbox list -o json") == 3
        assert calls.index("openshell sandbox list -o json") < calls.index("openshell provider delete")
    else:
        assert result.returncode != 0
        assert "openshell provider delete" not in calls
        if mode == "timeout":
            assert "Timed out waiting" in result.stderr


@pytest.mark.parametrize("mode", ["eventual", "later_page_failure", "repeated_token"])
def test_teardown_checks_later_sandbox_pages(commands, tmp_path, mode):
    add, env, log = commands
    add("oc", "")
    add("sleep", "")
    add("openshell", '''
if [[ "$1 $2" == "sandbox list" ]]; then
  if [[ "$5" != "--page-token" ]]; then
    echo '{"sandboxes": [{"name": "other"}], "next_page_token": "next"}'
  elif [[ "$TEST_MODE" == later_page_failure ]]; then
    echo 'gateway failed' >&2; exit 1
  elif [[ "$TEST_MODE" == repeated_token ]]; then
    echo '{"sandboxes": [], "next_page_token": "next"}'
  else
    count=0
    [[ ! -f "$COUNT_FILE" ]] || read -r count < "$COUNT_FILE"
    count=$((count + 1))
    echo "$count" > "$COUNT_FILE"
    if [[ "$count" -eq 1 ]]; then
      echo '{"sandboxes": [{"name": "pr-reviewer"}], "next_page_token": ""}'
    else
      echo '{"sandboxes": [], "next_page_token": ""}'
    fi
  fi
fi
''')
    env.update(COUNT_FILE=str(tmp_path / "count"), TEST_MODE=mode)
    result = run_script("teardown.sh", env, input="y\n")
    calls = log.read_text()
    assert "openshell sandbox list -o json --page-token next" in calls
    if mode == "eventual":
        assert result.returncode == 0, result.stderr
        assert calls.count("sleep 2") == 1
        assert "openshell provider delete" in calls
    else:
        assert result.returncode != 0
        assert "openshell provider delete" not in calls


@pytest.mark.parametrize("mode", ["eventual", "timeout"])
def test_deploy_waits_for_gateway_pod_creation(commands, tmp_path, mode):
    add, env, log = commands
    add("helm", "")
    add("sleep", "")
    add("oc", '''
if [[ "$1 $3 $4" == "-n get pod/openshell-0" ]]; then
  count=0
  [[ ! -f "$COUNT_FILE" ]] || read -r count < "$COUNT_FILE"
  count=$((count + 1))
  echo "$count" > "$COUNT_FILE"
  if [[ "$TEST_MODE" == timeout || "$count" -lt 3 ]]; then exit 1; fi
fi
''')
    env.update(COUNT_FILE=str(tmp_path / "count"), TEST_MODE=mode)
    result = run_script("deploy.sh", env)
    calls = log.read_text()
    assert "--wait --timeout 5m" in calls
    if mode == "eventual":
        assert result.returncode == 0, result.stderr
        assert calls.count("oc -n openshell get pod/openshell-0") == 3
        assert "oc -n openshell wait --for=condition=Ready pod/openshell-0" in calls
    else:
        assert result.returncode != 0
        assert "Timed out waiting for openshell-0" in result.stderr
        assert "oc -n openshell wait --for=condition=Ready pod/openshell-0" not in calls


@pytest.mark.parametrize("script", ["configure-providers.sh", "deploy-agent.sh"])
def test_legacy_github_provider_type_stops_setup_and_deploy(commands, script):
    add, env, log = commands
    add("oc", "")
    add("openshell", '''
case "$1 $2 $3" in
  "--version  ") echo 'openshell 0.1.8';;
  "provider get github-pr-reviewer") echo '  Type: github';;
esac
''')
    env.update(AGENT_IMAGE="example/agent", SKIP_PROVIDER_SETUP="1")
    result = run_script(script, env)
    assert result.returncode != 0
    assert "has type github. Expected github-pr-reviewer" in result.stderr
    assert "openshell sandbox delete" not in log.read_text()
    assert "openshell provider create" not in log.read_text()


@pytest.mark.parametrize("failure", [False, True])
def test_teardown_respects_openshell_delete_outcomes(commands, failure):
    add, env, log = commands
    add("oc", "")
    add("openshell", '''
case "$1 $2 $3" in
  "sandbox list -o") echo '{"sandboxes": [], "next_page_token": ""}';;
  "sandbox delete pr-reviewer")
    if [[ "$TEST_FAILURE" == 1 ]]; then
      echo 'permission denied' >&2
      exit 1
    fi
    echo 'Sandbox pr-reviewer already deleted';;
  "provider delete pr-review-enmaas") echo 'Provider pr-review-enmaas not found';;
esac
''')
    env["TEST_FAILURE"] = str(int(failure))
    result = run_script("teardown.sh", env, input="y\n")
    if failure:
        assert result.returncode != 0
        assert "permission denied" in result.stderr
        assert "provider delete" not in log.read_text()
    else:
        assert result.returncode == 0, result.stderr
        assert "already deleted" in result.stdout
        assert "not found" in result.stdout
        assert "provider delete github-pr-reviewer" in log.read_text()
