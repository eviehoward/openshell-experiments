"""Tests for the direct Chat Completions path in run_review()."""

import json
from types import SimpleNamespace

import pytest
import yaml

import review


DIFF = """diff --git a/foo.py b/foo.py
--- a/foo.py
+++ b/foo.py
@@ -1,1 +1,2 @@
 existing
+added
"""


@pytest.mark.parametrize("confidence", ["high", None])
def test_run_review_sends_assembled_prompt_and_posts_findings(monkeypatch, tmp_path, confidence):
    meta = {
        "title": "Test PR",
        "body": "A test change",
        "additions": 1,
        "deletions": 0,
        "changedFiles": 1,
    }
    posted = {}
    generated = {}

    def fake_generate_review(prompt, model, timeout):
        generated.update(prompt=prompt, model=model, timeout=timeout)
        output = (
            "Summary.\n"
            '<!-- FINDINGS [{"file":"foo.py","line":2,"severity":"warning",'
            '"confidence":"high","body":"finding","evidence":"added line",'
            '"impact":"incorrect result","fix":"handle the case"}] -->'
        )

        if confidence is None:
            return output.replace('"confidence":"high",', "")
        return output

    def fake_post_review(org, repo, pr_number, body, comments):
        posted.update(
            org=org,
            repo=repo,
            pr_number=pr_number,
            body=body,
            comments=comments,
        )

    monkeypatch.setattr(review, "get_pr_metadata", lambda *_args: meta)
    monkeypatch.setattr(review, "get_pr_diff", lambda *_args: DIFF)
    monkeypatch.setattr(review, "get_prior_reviews", lambda *_args: [])
    monkeypatch.setattr(review, "_repo_dir", lambda *_args: str(tmp_path))
    monkeypatch.setattr(review, "build_related_context", lambda *_args, **_kwargs: "")
    monkeypatch.setattr(review, "render_instructions", lambda *_args: "INSTRUCTIONS")
    monkeypatch.setattr(review, "build_context", lambda *_args, **_kwargs: "CONTEXT")
    monkeypatch.setattr(review, "generate_review", fake_generate_review)
    monkeypatch.setattr(review, "post_review", fake_post_review)

    config = {
        "repos": [{"org": "example", "repo": "project"}],
        "review_settings": {
            "model": "test-model",
            "review_timeout_seconds": 42,
            "comment_prefix": "**AI PR Review**",
        },
    }

    result = review.run_review("example", "project", 7, "abcdef1234", str(tmp_path), config)
    if confidence is None:
        assert result is False
        assert posted == {}
        return
    assert result is True

    assert generated["model"] == "test-model"
    assert generated["timeout"] == 42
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
    meta = {
        "title": "Test PR", "body": "A test change", "additions": additions,
        "deletions": 0, "changedFiles": changed_files,
    }
    posted = []
    monkeypatch.setattr(review, "get_pr_metadata", lambda *_args: meta)
    monkeypatch.setattr(review, "get_pr_diff", lambda *_args: DIFF)
    monkeypatch.setattr(review, "get_prior_reviews", lambda *_args: [])
    monkeypatch.setattr(review, "_repo_dir", lambda *_args: str(tmp_path))
    monkeypatch.setattr(review, "render_instructions", lambda *_args: "INSTRUCTIONS")
    monkeypatch.setattr(review, "generate_review", lambda *_args: "No issues found.\n<!-- FINDINGS [] -->")
    monkeypatch.setattr(review, "post_review", lambda *args: posted.append(args))

    assert review.run_review("example", "project", 7, "abcdef1234", str(tmp_path), {})
    assert posted[0][3].startswith(f"> [!NOTE]\n> ### 🤖 AI PR Review\n\n{expected}")
    assert posted[0][3].endswith(
        "> *This automated PR reviewer monitors the repo for new pull requests "
        "and reviews their diffs with `rits/zai-org/glm-5-3`. "
        "To trigger another review, push another commit.*"
    )


def test_configured_banner_matches_default():
    config_path = review.os.path.join(review.PAYLOAD_DIR, "..", "config.yaml")
    with open(config_path) as config_file:
        config = yaml.safe_load(config_file)
    assert config["review_settings"]["comment_prefix"] == review._DEFAULT_COMMENT_PREFIX
