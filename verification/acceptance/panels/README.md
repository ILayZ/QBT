# RES-04 • Experiments 2–5

Record the PR head, successful public run, attempt and RES04_PANEL_SHA256
before commissioning a designer. Keep this commit unchanged for scoring.
A fresh designer receives only contracts.txt with no prior conversation or
tools. Freeze the first complete response as UTF-8 JSON with a terminal LF
and pin its exact SHA-256 before any scoring. No adaptive replacements.
If a contract is ambiguous or an original disagrees, record it for independent
review. Invalidate that panel rather than editing cases after seeing outcomes.

| Panel | Original test module | Fixed one-change mutations |
| --- | --- | --- |
| Contribution scheduling | test_lab | Reset calendar, reverse offset sign, exclude last eligible bar, allow missing next bar |
| Holdout classification | test_lab_gate | Strict return boundary, strict improvement boundary, strict shortfall boundary, reverse shortfall sign |
| Model reservation | test_model_gateway | Substitute opposite price or cap in either term, one substitution at a time |
| Bootstrap seed | test_lab_bootstrap | Exclude zero, exclude maximum, admit one extra value, admit booleans |

All panels import the unmodified test modules from the reviewed base Git tree.
The private process receives only case inputs. The supervisor compares exact
JSON output, including types and order. The holdout adapter checks both verdict
and label. Unit failures or errors count as baseline detections. Process crashes,
timeouts or incomplete tests are inconclusive, never detection credit. Require
both original layers to pass. Retain all rows and report separately the number
of mutants caught by each layer, both, private only, baseline only and neither.
No known-equivalent variant can be dropped silently.

Run baseline on Actions. On a private trusted host with CPython 3.12.16 and
full Git history, review the exact code first. Use a clean checkout of PR_HEAD.
Never run untrusted code with private material. Only reviewed pinned Python
modules and their fixed edits are in scope. This is local execution without a
security sandbox. Keep SUITE and REPORT outside the repository. Never send
private cases or scores to GitHub. Verify the SHA values and run metadata
independently. The runner compares a locally reconstructed public baseline
with the supplied pin before reading the suite.

```bash
umask 077
python verification/acceptance/panels/runner.py score "$SUITE" "$SUITE_SHA" "$BASELINE_SHA" "$PR_HEAD" "$RUN_ID" "$ATTEMPT" > "$REPORT"
```

Record timings in nanoseconds per child process including interpreter startup.
The workloads differ. Do not extrapolate development cost from test time.
Model spend is unavailable unless measured separately. Selection of these
four APIs and mutations used prior code knowledge. The designer is instructed
to remain blind. Neither access isolation nor custody is independently verified.
These are procedural mutation experiments, not four new production bugs or a
comparison against all of CI. No signed-mode fallback or merge credit.
