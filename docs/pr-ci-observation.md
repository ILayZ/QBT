# Observe PR checks via GitHub

This RES-03 increment collects platform-reported metadata. Run it from a
maintainer-controlled checkout, **not** from a candidate PR checkout. It
does not run, fetch, or trust PR code/artifacts or post anything to GitHub.
For a public repository it can run anonymously; an optional `GH_TOKEN`
needs only read access to repository metadata, Pull Requests and Actions.

```sh
python scripts/collect_pr_ci_observation.py --repo ILayZ/QBT --pr "$PR" \
  --base "$BASE_SHA" --head "$HEAD_SHA" > github-pr-observation.json
```

Supply the full SHAs from a separate trusted PR read. The collector
validates that pair and checks the live target branch ref before and after
collection. If the branch advances, sync the PR and wait for fresh CI.
It sums all paginated changed-file results, includes both names of renamed files, selects the
latest matching PR run of the existing CI workflow, then only accepts
jobs from the run's explicit latest attempt. It refuses to mix bases,
heads, runs, or attempts. Changes to `ci.yml` itself are flagged. Review
sparse or unavailable metadata instead of substituting an older successful
run. A partial rerun can leave a requirement missing in the latest attempt
(`earlier_attempt_only` or `not_listed_in_latest_attempt`); the collector
never credits earlier attempts. If a single attempt needs to contain every
required job, rerun all jobs. No host configuration or GitHub writes are needed.

The output is **not** a `qbt.trusted-ci-snapshot.v1` for the verifier.
GitHub Actions REST reports a PR **head** on the run and its jobs; a default
PR checkout can instead execute a generated merge commit. The collector
therefore records `tested_sha: null` and uses `observed_success`, never
`verified`. This is not a trusted statement about workflow contents,
step coverage, artifact digests, or the tree actually tested. The existing
[offline verifier](pr-verification-evidence.md) still requires independent
tested-SHA evidence. Keep these records separate until a trusted
collect-and-attest path supplies that missing evidence.

- Exit 0: all applicable jobs report success (or the prototype has no
  applicable runtime checks). This does **not** mean merge-ready.
- Exit 1: a valid observation contains missing, pending, skipped, failed or
  stale jobs. Run again after CI finishes or on the fresh current base/head.
- Exit 2: identity, pagination, status metadata or GitHub access could not
  be verified. No observation is emitted. HTTP errors show the status and
  endpoint without credentials or response content.

The collector currently reads REST [PR files](https://docs.github.com/en/rest/pulls/pulls#list-pull-requests-files),
[workflow runs](https://docs.github.com/en/rest/actions/workflow-runs#list-workflow-runs-for-a-workflow),
and [jobs for a workflow-run attempt](https://docs.github.com/en/rest/actions/workflow-jobs#list-jobs-for-a-workflow-run-attempt).
A follow-up should bind the actual tested checkout, include authenticated
workflow/step provenance, retain the evidence in hosted CI and pilot against
representative changes before any enforcement.
