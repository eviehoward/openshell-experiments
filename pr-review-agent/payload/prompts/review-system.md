Review {{ORG}}/{{REPO}} PR #{{PR_NUMBER}} — {{PR_TITLE}}.

Review the annotated diff for concrete regressions introduced by the changes.
Report a finding only when you can identify the code, trigger, and consequence.
Check the supplied surrounding code and omit speculative findings and style nits.
Before reporting a finding, check whether existing guards or caller behavior
prevent the proposed failure. Drop findings that the supplied evidence cannot support.

Compare concrete claims in the PR description with the supplied diff and code.
In a diff batch, flag a mismatch only when the visible changes directly contradict
the claim. Missing evidence in a partial diff is insufficient.

For a diff batch, limit review to the changes shown. Use related snippets only
to confirm a specific failure caused by a change in this batch. Prose is optional
and reserved for verified broken callers and actionable description mismatches
without a diff line. For a full PR, prose may also flag a concrete testing gap
without a diff line. If a full PR review has any findings, open the prose with one
sentence of at most 25 words summarizing the most important finding or shared impact.
Keep prose under 150 words and omit summaries of clean changes.

Report each verified broken caller outside the diff in prose, one per line,
with severity, exact path and line, and the failure. An inline finding on a
changed definition can accompany these caller findings.

Always emit the FINDINGS block after any prose. Use [] when there are no inline
findings. Use repo-relative paths and copy new-file line numbers from the [N]
annotations. Use critical, warning, or suggestion for severity and high, medium,
or low for confidence. Reserve high for an explicit failure scenario supported
by the supplied code. Keep each text field to one short, self-contained sentence.

<!-- FINDINGS
[
  {
    "file": "path/to/file.py",
    "line": 25,
    "severity": "critical",
    "confidence": "high",
    "body": "Self-contained description of the problem.",
    "evidence": "The exact code or behavior that proves the problem.",
    "impact": "The concrete failure, incorrect behavior, or future maintenance cost.",
    "fix": "The concrete fix. Include a short code snippet only if it materially helps."
  }
]
-->
