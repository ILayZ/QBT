# RES-04.5 historical controls

All five targeted checks distinguished the known parent behavior from the fix.
The original affected test modules passed on each parent (40 executions,
including repeated gate tests). This is a retrospective assay of five known
changes across four PRs. The designer saw the fixes and their tests. The sample
cannot estimate blind discovery rates or agent performance.

| PR and fix | Boundary | Original tests passed | Parent observation | Fixed observation | Baseline / before / after (ms) |
| --- | --- | ---: | --- | --- | ---: |
| [223](https://github.com/ILayZ/QBT/pull/223) · 5b48993 | Same timestamp across windows | 5 | Accepted | Rejected | 1.177 / 3.811 / 0.081 |
| [223](https://github.com/ILayZ/QBT/pull/223) · 1827c4c | Contribution every third bar | 6 | Restarted at bars 7 and 16 | Stayed aligned at 9 and 18 | 1.548 / 0.985 / 1.032 |
| [228](https://github.com/ILayZ/QBT/pull/228) · 8aeead3 | One fewer call than slots | 9 | Accepted | Rejected | 537.827 / 1.083 / 1.010 |
| [241](https://github.com/ILayZ/QBT/pull/241) · d41ea55 | Missing final TWR observation | 4 | Diagnostic unavailable | Invalid input rejected | 304.718 / 0.043 / 0.076 |
| [253](https://github.com/ILayZ/QBT/pull/253) · 2a1db1e | Concurrent capture during late read | 16 | Expired | Already captured | 471.658 / 3.392 / 3.473 |

## Reproduction

Use a full clone with the historical develop commits, Python 3.12+ and Docker.
Run from the repository root with a fresh output path.

```bash
python3 verification/acceptance/history/run.py history.json --docker
```

The hosted job uses 15 disposable containers with no network and a read-only
snapshot. For trusted local history only, omitting --docker runs historical
code directly in separate processes. Never use that mode on an untrusted PR.
Each case checks its Git parent, reconstructs apps/agents, and overlays the
same parent tests and fixture helpers for both probes. A baseline failure,
skip, unexpected count, exception or changed outcome fails the run.
Historical tests use fixture transports. No live trading or provider calls.

## Interpretation

[Local measurements](local.json) are a single Python 3.12.16 run. Outer wall
time was 2.511 seconds including extraction and Python startup. Table timings
measure test or probe execution after imports. The baseline exercises a whole
module while each probe covers one boundary. These are different workloads.
Model calls during replay were zero. Model usage and cost for designing the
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
