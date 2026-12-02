"""Exercise retry reconciliation without starting the polling daemon."""
import os
from unittest.mock import Mock

import pytest

import entrypoint
import state


KEY = ("org", "repo", 1, "abc")
REPO = dict(org="org", repo="repo", backfill=True)


@pytest.fixture
def executor(tmp_path, monkeypatch):
    monkeypatch.setattr(entrypoint, "STATE_DIR", str(tmp_path))
    monkeypatch.setattr(entrypoint, "REPOS_BASE", str(tmp_path))
    monkeypatch.setattr(entrypoint, "BOT_LOGIN", "bot")
    monkeypatch.setattr(entrypoint, "in_flight", set())
    monkeypatch.setattr(entrypoint, "_heal_checked", {})
    monkeypatch.setattr(entrypoint, "max_outstanding", 3, raising=False)
    monkeypatch.setattr(entrypoint, "clone_or_fetch", Mock())
    monkeypatch.setattr(entrypoint, "should_skip_pr", Mock(return_value=False))
    monkeypatch.setattr(entrypoint, "get_prior_reviews", Mock(return_value=[]))
    monkeypatch.setattr(
        entrypoint, "list_open_prs",
        Mock(return_value=[dict(number=1, head_sha="abc", title="test", draft=False)]),
    )
    pool = Mock()
    monkeypatch.setattr(entrypoint, "executor", pool, raising=False)
    return pool


def test_failed_attempt_reconciles_post_before_retry(executor, monkeypatch):
    prior = Mock(side_effect=[[], [{"commit_id": "abc", "user": {"login": "bot"}}]])
    monkeypatch.setattr(entrypoint, "get_prior_reviews", prior)
    entrypoint._poll_one_repo(REPO, 60, 1)
    assert executor.submit.call_count == 1
    state.record_failure(entrypoint.STATE_DIR, *KEY)
    entrypoint.in_flight.clear()
    entrypoint._poll_one_repo(REPO, 60, 1)
    assert prior.call_count == 2
    assert executor.submit.call_count == 1
    assert state.is_reviewed(entrypoint.STATE_DIR, *KEY)


def test_poll_does_not_resubmit_review_that_finishes_during_label_check(executor, monkeypatch):
    entrypoint._poll_one_repo(REPO, 60, 1)
    monkeypatch.setattr(entrypoint, "run_review_subprocess", Mock(return_value=True))

    def finish_review(*args):
        entrypoint._review_and_record(KEY, *KEY, review_timeout=60, max_retries=1)
        return False

    monkeypatch.setattr(entrypoint, "should_skip_pr", finish_review)
    entrypoint._poll_one_repo(REPO, 60, 1)

    assert state.is_reviewed(entrypoint.STATE_DIR, *KEY)
    assert executor.submit.call_count == 1


def test_temporary_deferral_leaves_head_eligible_for_another_poll(executor, monkeypatch):
    process = Mock(returncode=os.EX_TEMPFAIL)
    process.communicate.return_value = (None, "")
    monkeypatch.setattr(entrypoint.subprocess, "Popen", Mock(return_value=process))
    entrypoint._poll_one_repo(REPO, 60, 1)
    worker, *args = executor.submit.call_args.args
    worker(*args)

    assert KEY not in entrypoint.in_flight
    assert state.get_failure_count(entrypoint.STATE_DIR, *KEY) == 0
    assert not state.is_reviewed(entrypoint.STATE_DIR, *KEY)
    entrypoint._poll_one_repo(REPO, 60, 1)
    assert executor.submit.call_count == 2
