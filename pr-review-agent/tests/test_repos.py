"""Repository polling recovers interrupted Git operations without racing reviews."""
import subprocess

import pytest

import repos


@pytest.mark.parametrize("existing,failed_command", [(False, 1), (True, 1), (True, 2)])
def test_interrupted_git_is_recloned_next_poll(tmp_path, monkeypatch, existing, failed_command):
    dest = tmp_path / "org" / "repo"
    if existing:
        (dest / ".git").mkdir(parents=True)
    calls = []

    def git(args):
        calls.append(args)
        if len(calls) == failed_command:
            (dest / ".git").mkdir(parents=True, exist_ok=True)
            (dest / ".git" / "index.lock").touch()
            raise subprocess.TimeoutExpired(args, 60)

    monkeypatch.setattr(repos, "run_git", git)
    with pytest.raises(subprocess.TimeoutExpired):
        repos.clone_or_fetch("org", "repo", str(tmp_path))
    assert not dest.exists()
    monkeypatch.setattr(repos, "run_git", lambda args: calls.append(args))
    repos.clone_or_fetch("org", "repo", str(tmp_path))
    assert calls[-1][1] == "clone"


def test_poll_does_not_modify_a_clone_in_use(tmp_path, monkeypatch):
    monkeypatch.setattr(repos, "run_git", lambda args: pytest.fail("Git must not run"))
    with repos.repo_lock("org", "repo", str(tmp_path)):
        with pytest.raises(BlockingIOError):
            repos.clone_or_fetch("org", "repo", str(tmp_path))


def test_git_timeout_kills_process_group(monkeypatch):
    killed = []

    class Process:
        pid = 42
        def communicate(self, timeout=None):
            if timeout:
                raise subprocess.TimeoutExpired("git", timeout)
            return b"", b""

    monkeypatch.setattr(repos.subprocess, "Popen", lambda *a, **kw: Process())
    monkeypatch.setattr(repos.os, "killpg", lambda pid, sig: killed.append(pid))
    with pytest.raises(subprocess.TimeoutExpired):
        repos.run_git(["git", "fetch"])
    assert killed == [42]
