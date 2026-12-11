"""Tests for the direct Chat Completions path in run_review()."""

import subprocess
from unittest.mock import Mock

import pytest
import review


DIFF = """diff --git a/foo.py b/foo.py
--- a/foo.py
+++ b/foo.py
@@ -1,1 +1,2 @@
 existing
+added
"""
HEAD_SHA = "a" * 40
META = {
    "title": "Test PR", "body": "A test change", "head_sha": HEAD_SHA,
    "base_sha": "b" * 40, "additions": 1, "deletions": 0, "changedFiles": 1,
}


def test_prior_review_context_handles_null_and_normal_commit_ids(tmp_path):
    prior_reviews = [
        {"user": {"login": "first"}, "body": "Old review", "commit_id": None},
        {"user": {"login": "second"}, "body": "New review", "commit_id": "abcdef123456"},
    ]
    context = review.build_context({}, str(tmp_path), prior_reviews)
    assert "@first" in context and "Old review" in context
    assert "(commit abcdef12)" in context


@pytest.mark.parametrize("confidence", ["high", None])
def test_run_review_sends_assembled_prompt_and_posts_findings(monkeypatch, tmp_path, confidence):
    monkeypatch.setenv("REPOS_BASE", str(tmp_path))
    posted = {}
    generated = {}

    def fake_generate_review(prompt, model, timeout, max_output_tokens):
        generated.update(prompt=prompt, model=model, timeout=timeout, max_output_tokens=max_output_tokens)
        output = (
            "Summary.\n"
            '<!-- FINDINGS [{"file":"foo.py","line":2,"severity":"warning",'
            '"confidence":"high","body":"finding","evidence":"added line",'
            '"impact":"incorrect result","fix":"handle the case"}] -->'
        )

        if confidence is None:
            return output.replace('"confidence":"high",', "")
        return output

    def fake_post_review(org, repo, pr_number, body, comments, *, commit_id):
        posted.update(
            org=org,
            repo=repo,
            pr_number=pr_number,
            body=body,
            comments=comments,
            commit_id=commit_id,
        )

    monkeypatch.setattr(review, "get_pr_metadata", lambda *_args: META)
    monkeypatch.setattr(review, "get_pr_diff", lambda *_args: DIFF)
    monkeypatch.setattr(review, "get_prior_reviews", lambda *_args: [])
    monkeypatch.setattr(review, "_repo_dir", lambda *_args: str(tmp_path))
    monkeypatch.setattr(review, "render_instructions", lambda *_args: "INSTRUCTIONS")
    monkeypatch.setattr(review, "build_context", lambda *_args, **_kwargs: "CONTEXT")
    monkeypatch.setattr(review, "generate_review", fake_generate_review)
    monkeypatch.setattr(review, "post_review", fake_post_review)

    config = {
        "repos": [{"org": "example", "repo": "project"}],
        "review_settings": {
            "model": "test-model",
            "review_timeout_seconds": 42,
            "enmaas_max_output_tokens": 1234,
            "comment_prefix": "**AI PR Review**",
            "codebase_aware": False,
        },
    }

    result = review.run_review("example", "project", 7, HEAD_SHA, str(tmp_path), config)
    if confidence is None:
        assert result is False
        assert posted == {}
        return
    assert result is True
    assert posted["commit_id"] == HEAD_SHA

    assert generated["model"] == "test-model"
    assert generated["timeout"] == 42
    assert generated["max_output_tokens"] == 1234
    assert "INSTRUCTIONS" in generated["prompt"]
    assert "CONTEXT" in generated["prompt"]
    assert "## Diff" in generated["prompt"]
    assert "+++ b/foo.py" in generated["prompt"]
    assert posted["comments"] == [
        {
            "path": "foo.py",
            "line": 2,
            "side": "RIGHT",
            "body": (
                "**Warning · High confidence**\n\n"
                "**Problem:** finding\n\n"
                "**Evidence:** added line\n\n"
                "**Impact:** incorrect result\n\n"
                "**Fix:** handle the case"
            ),
        }
    ]
    assert posted["body"].startswith("**AI PR Review**\n\nSummary.")
    assert posted["body"].endswith(
        "> *This automated PR reviewer monitors the repo for new pull requests "
        "and reviews their diffs with `test-model`. "
        "To trigger another review, push another commit.*"
    )


@pytest.mark.parametrize(
    ("additions", "changed_files", "expected"),
    [
        (1, 1, "No issues found."),
        (8001, 1, "This PR is too large to review automatically"),
        (1, 51, "This PR touches too many files to review automatically"),
    ],
)
def test_default_banner_for_reviews_and_skips(
    monkeypatch, tmp_path, additions, changed_files, expected
):
    monkeypatch.setenv("REPOS_BASE", str(tmp_path))
    meta = {**META, "additions": additions, "changedFiles": changed_files}
    posted = Mock()
    monkeypatch.setattr(review, "get_pr_metadata", lambda *_args: meta)
    monkeypatch.setattr(review, "get_pr_diff", lambda *_args: DIFF)
    monkeypatch.setattr(review, "get_prior_reviews", lambda *_args: [])
    monkeypatch.setattr(review, "_repo_dir", lambda *_args: str(tmp_path))
    monkeypatch.setattr(review, "render_instructions", lambda *_args: "INSTRUCTIONS")
    monkeypatch.setattr(review, "generate_review", lambda *_args: "No issues found.\n<!-- FINDINGS [] -->")
    monkeypatch.setattr(review, "post_review", posted)

    assert review.run_review("example", "project", 7, HEAD_SHA, str(tmp_path),
                             {"review_settings": {"codebase_aware": False}})
    posted.assert_called_once()
    assert posted.call_args.kwargs["commit_id"] == HEAD_SHA
    body = posted.call_args.args[3]
    assert body.startswith(f"> [!NOTE]\n> ### 🤖 AI PR Review\n\n{expected}")
    assert body.endswith(
        "> *This automated PR reviewer monitors the repo for new pull requests "
        "and reviews their diffs with `rits/zai-org/glm-5-3`. "
        "To trigger another review, push another commit.*"
    )


@pytest.fixture
def review_dependencies(monkeypatch, tmp_path):
    monkeypatch.setenv("REPOS_BASE", str(tmp_path))
    dependencies = {
        "get_pr_metadata": Mock(return_value=META),
        "get_pr_diff": Mock(return_value=DIFF),
        "get_prior_reviews": Mock(return_value=[]),
        "generate_review": Mock(return_value="No issues found.\n<!-- FINDINGS [] -->"),
        "post_review": Mock(),
        "run_git": Mock(side_effect=[b"", HEAD_SHA.encode()]),
        "build_related_context": Mock(return_value=""),
    }
    for name, mock in dependencies.items():
        monkeypatch.setattr(review, name, mock)
    return dependencies


@pytest.mark.parametrize("unchanged_reads, changed_field", [
    (0, "head_sha"), (1, "base_sha"), (2, "head_sha"),
])
def test_moved_pr_is_discarded(review_dependencies, unchanged_reads, changed_field):
    deps = review_dependencies
    deps["get_pr_metadata"].side_effect = [META] * unchanged_reads + [
        {**META, changed_field: "c" * 40},
    ]

    with pytest.raises(review.PrRevisionChanged):
        review.run_review("example", "project", 7, HEAD_SHA, review.PAYLOAD_DIR, {})

    assert deps["get_pr_diff"].call_count == int(unchanged_reads > 0)
    assert deps["generate_review"].call_count == int(unchanged_reads == 2)
    deps["post_review"].assert_not_called()


def test_stale_fetched_tree_is_discarded(review_dependencies):
    deps = review_dependencies
    deps["run_git"].side_effect = [b"", b"c" * 40]

    with pytest.raises(review.PrRevisionChanged):
        review.run_review("example", "project", 7, HEAD_SHA, review.PAYLOAD_DIR, {})

    deps["build_related_context"].assert_not_called()
    deps["generate_review"].assert_not_called()
    deps["post_review"].assert_not_called()


def test_busy_repo_defers_before_model_call(review_dependencies, tmp_path):
    deps = review_dependencies
    with review.repo_lock("example", "project", str(tmp_path)):
        with pytest.raises(review.RepoLockBusy):
            review.run_review("example", "project", 7, HEAD_SHA, review.PAYLOAD_DIR, {})
    deps["run_git"].assert_not_called()
    deps["generate_review"].assert_not_called()
    deps["post_review"].assert_not_called()


@pytest.mark.parametrize("override", [False, True])
def test_optional_pr_fetch_can_fail_without_blocking_review(review_dependencies, override):
    deps = review_dependencies
    deps["run_git"].side_effect = subprocess.TimeoutExpired("git fetch", 15)
    config = {
        "repos": [{"org": "example", "repo": "project", "codebase_aware": override}],
    }

    assert review.run_review("example", "project", 7, HEAD_SHA, review.PAYLOAD_DIR, config)

    assert deps["run_git"].call_count == int(override)
    if override:
        assert deps["run_git"].call_args.kwargs["timeout"] == 15
    deps["build_related_context"].assert_not_called()
    deps["post_review"].assert_called_once()
