import logging
import os
import fcntl
import shutil
import signal
import subprocess
from contextlib import contextmanager

log = logging.getLogger("repos")
GIT_TIMEOUT_SECONDS = 60


class RepoLockBusy(BlockingIOError):
    pass


def repo_dir(org: str, repo: str, repos_base: str) -> str:
    return os.path.join(repos_base, org, repo)


@contextmanager
def repo_lock(org: str, repo: str, repos_base: str, *, blocking: bool = True):
    lock_dir = os.path.join(repos_base, ".locks", org)
    os.makedirs(lock_dir, exist_ok=True)
    with open(os.path.join(lock_dir, repo + ".lock"), "a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        except BlockingIOError as exc:
            raise RepoLockBusy(f"Repository {org}/{repo} is locked") from exc
        try:
            yield
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def run_git(args: list[str], *, timeout: int = GIT_TIMEOUT_SECONDS) -> bytes:
    proc = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            start_new_session=True)
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        proc.communicate()
        raise
    if proc.returncode:
        raise subprocess.CalledProcessError(proc.returncode, args, stdout, stderr)
    return stdout


def clone_or_fetch(org: str, repo: str, repos_base: str) -> None:
    dest = os.path.join(repos_base, org, repo)
    with repo_lock(org, repo, repos_base, blocking=False):
        cloning = not os.path.isdir(os.path.join(dest, ".git"))
        try:
            if cloning:
                log.info("Cloning %s/%s...", org, repo)
                os.makedirs(os.path.dirname(dest), exist_ok=True)
                run_git(["git", "clone", "--depth=1",
                         f"https://github.com/{org}/{repo}.git", dest])
            else:
                log.info("Fetching %s/%s...", org, repo)
                run_git(["git", "-C", dest, "fetch", "--prune", "--depth=1", "origin"])
                run_git(["git", "-C", dest, "checkout", "FETCH_HEAD"])
        except (subprocess.TimeoutExpired, subprocess.CalledProcessError):
            # An interrupted Git operation may leave locks or an incomplete clone.
            # Reviews hold the same lock while using this clone.
            if os.path.exists(dest):
                shutil.rmtree(dest)
            raise
