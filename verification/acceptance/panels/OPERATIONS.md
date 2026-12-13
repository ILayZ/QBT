# Interpreting the experiments 2–5 runner

The registered scoring revision is [c4d202b](https://github.com/ILayZ/QBT/commit/c4d202b93dfb1210253b134b19825eac7b62c4c5).
Use that exact revision for the original experiment. See the [pre-design
checkpoint](https://github.com/ILayZ/QBT/pull/396#issuecomment-7669448797).
The review added synthetic tests after design. They are separate from the
frozen designer suite and do not change the protocol or original measurements.

## Exit codes and row diagnostics

- Exit 0 means no execution errors and no original mismatches. Successful
  detection of a mutant may produce a positive failure count on that row.
- Exit 1 with a complete report requires inspecting the rows. Check both
  baseline.rows and, for offline scoring, private. If an original has a
  nonzero failure count or an error, invalidate that panel. For any mutant
  with an error on either side, retain the row as inconclusive. Do not count
  it as detected or missed. The public workflow fails on either condition.
- If the report is absent, incomplete or malformed, treat the run as
  unavailable regardless of exit code. For example, an input validation
  exception can also exit 1 without a report. A failed hosted baseline
  cannot serve as a successful checkpoint. Never infer a score from the
  presence of an artifact alone.

The hosted tests run the real pinned modules with synthetic cases through
run(suite). They leave the GitHub Actions score-command refusal in force.
For the full local CLI round trip run the command below outside Actions in a
trusted, complete checkout with CPython 3.12.16. It uses only temporary
synthetic inputs and placeholder run metadata.

```bash
python -m unittest discover -s verification/acceptance/panels -v
```
