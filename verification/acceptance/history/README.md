# RES-04.5 historical controls

Use the **RES-04 historical controls** Actions run for the exact PR revision
and its historical-controls-ATTEMPT artifact as the primary execution record.
The actions block distinguishes QBT_PR_HEAD and QBT_PR_BASE from the tested GITHUB_SHA merge. The Dockerfile base lacks the deployed agent layers. The hosted job compares every baseline count, before/after outcome, revision,
test-tree ID, test diff stat and both script hashes against local.json.
It fails on drift. Verify the run and artifact against GitHub before relying
on the report. A PR author controls both the workflow and the reference.
This workflow is outside the RES-03 observer, which joins only the public
replay workflow. A green history job grants no acceptance or merge credit.

All five targeted checks distinguished the known parent behavior from the fix.
The original affected test modules passed on each parent (40 executions,
including repeated gate tests). This is a retrospective assay of five known
changes across four PRs. The designer saw the fixes and their tests. The sample
cannot estimate blind discovery rates or agent performance.

| PR and fix | Boundary | Original tests passed | Parent observation | Fixed observation | Unverified local baseline / before / after (ms) |
| --- | --- | ---: | --- | --- | ---: |
| [223](https://github.com/ILayZ/QBT/pull/223) · 5b48993 | Same timestamp across windows | 5 | Accepted | Rejected | 1.492 / 3.879 / 0.181 |
| [223](https://github.com/ILayZ/QBT/pull/223) · 1827c4c | Contribution every third bar | 6 | Restarted at bars 7 and 16 | Stayed aligned at 9 and 18 | 1.603 / 1.039 / 1.314 |
| [228](https://github.com/ILayZ/QBT/pull/228) · 8aeead3 | One fewer call than slots | 9 | Accepted | Rejected | 590.654 / 1.507 / 1.520 |
| [241](https://github.com/ILayZ/QBT/pull/241) · d41ea55 | Missing final TWR observation | 4 | Diagnostic unavailable | Invalid input rejected | 290.310 / 0.052 / 0.138 |
| [253](https://github.com/ILayZ/QBT/pull/253) · 2a1db1e | Concurrent capture during late read | 16 | Expired | Already captured | 578.964 / 5.335 / 5.382 |

## Reproduction

Use a full clone with the historical develop commits, Python 3.12+ and Docker.
Run from the repository root with a fresh output path.

```bash
python3 verification/acceptance/history/run.py history.json --docker
```

The hosted job uses 15 disposable containers with no network and a read-only
snapshot. All pairs use the same current deployment base image, not the image
from each historical parent. Each stage records its Python version. The
hosted Python 3.15 environment can differ from the local Python 3.12 run.
Runtime fields and timings are excluded from the comparison. For trusted local history only, omitting --docker runs historical
code directly in separate processes. Never use that mode on an untrusted PR.
Each case checks its Git parent, reconstructs apps/agents, and overlays the
same parent tests and fixture helpers for both probes. Every fix touched
test files. See test_changes in each case for Git numstat (added lines,
removed lines, path). Fix-side helper changes are excluded by design,
so a future incompatible helper could invalidate a comparison. A baseline failure,
skip, unexpected count, exception or changed outcome fails the run.
Historical tests use fixture transports. No live trading or provider calls.

## Interpretation

[Local measurements](local.json) are an author-reported, unverified Python 3.12.16 run. Outer wall
time was 2.841 seconds including extraction and Python startup. Table timings
measure test or probe execution after imports. The baseline exercises a whole
module while each probe covers one boundary. These are different workloads.
The expected model call count is zero by fixture design. It is not metered. Model usage and cost for designing the
checks were unavailable. No cost advantage can be inferred.

Five behavioral differences escaped the selected original modules. No fixed
control was flagged (0/5). Full CI and historical reviewers may have detected
the same defects. No incremental discovery over the full workflow is established.
The two gate cases share code. The malformed TWR case tests the error contract,
and the feed case tests the reported outcome with one model call on each side.

Keep observe-only operation. Before enforcement, commission unseen cases with
separate signed custody and access records, predeclare expected outcomes, compare
against the full baseline, and record independent review, labor and model usage.
Do not count these public cases as independent acceptance evidence.
