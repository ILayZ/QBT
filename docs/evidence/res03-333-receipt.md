# RES-03 proof: QBT #333 search snapshot

[Bug #333](https://github.com/ILayZ/QBT/issues/333) was fixed by [PR #369](https://github.com/ILayZ/QBT/pull/369). The baseline GET for a successful search run receives a valid search snapshot, then incorrectly looks for `resolved_spec.manifest` and raises `KeyError: 'manifest'`. The fixed implementation returns the saved search specification. The test uses an in-memory HTTP transport and does not change expectations between runs.

[Hosted GitHub Actions run 48985546594, attempt 1](https://github.com/ILayZ/QBT/actions/runs/48985546594/attempts/1) verified the expected failure and pass. Its successful job conclusion means both expected outcomes were observed, not that the baseline test passed. The patched commit's first parent is the baseline. Both use the same hash-locked dependencies and byte-identical probe.

[Artifact 16621716541](https://github.com/ILayZ/QBT/actions/runs/48985546594/artifacts/16621716541) contains the probe, requirements lock, receipt and both logs. GitHub reports ZIP SHA-256 `a6b952eafdbc790c86eb08f300fbd448635d7017b2bed8190dabfa9b5e3e3c30`; retention through 2027-03-12. The following receipt is transcribed from the hosted job log:

```text
repository=ILayZ/QBT
workflow_commit=3c0f935a0baba3686897b32c4f6c7ddf8b4e6db6
run_id=48985546594
attempt=1
baseline=d25ba1b5add9cf31a7703008b5b3002a4c45468f
patched=247d7cddbe202ebd66e76c75595511fe0b03a57b
baseline_exit=1
patched_exit=0
Python 3.12.16
90e16d045b05cfe5bf48c5bee334e5a8ed12bc7f9b2f921aeeff5357f8b710c7  results/probe.py
f6542b29d97ac692f59fb024d2fdff6c2024600a2eeeabd4c68f6cbc3c1233d5  results/requirements.lock
47355fa2aa8ca9160060d94132c427226a0d18cc894157ff13a30f5bcb768e7a  results/baseline.log
f4f5a6217f7a85a6db8e6e0f046aeb4e4b2167d4faf5cdccaf1c36dba3c9ad3c  results/patched.log
49a5745f07bc734fa859100e179574b2a1c1eabb8ed413694f9948f40f4f993d  baseline/apps/mcp/qbt_mcp.py
ba3dc2752ece0a3cfc3c728fdc75cd6d5fb8a1403ab8eec6170e6e3d33215c89  patched/apps/mcp/qbt_mcp.py
```

[Exact workflow source](https://github.com/ILayZ/QBT/blob/3c0f935a0baba3686897b32c4f6c7ddf8b4e6db6/.github/workflows/res03-333-paired.yml) · [Exact test source](https://github.com/ILayZ/QBT/blob/3c0f935a0baba3686897b32c4f6c7ddf8b4e6db6/docs/evidence/res03-333-search-snapshot.py)

Independent review for #372: pending. Reviewer should check scope and confirm that the baseline fails only for the reported bug and the patched run passes with the same test and lock. This evidence-branch run is not an output of the default-branch observer or a required merge check. It changes no protected branch, release gate, or repository settings.
