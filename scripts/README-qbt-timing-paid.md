# Signed verification of the frozen timing experiment

**This draft cannot run the paid experiment.** There is no secret-consuming
job and the launcher has no execution mode. No operator public key is
enrolled. The ongoing pilot and the original no-key workflow are unchanged.
The hosted no-key run 49826345523 confirmed the frozen 111-request plan.

The verifier checks a signature against the public key in the exact checked-out
commit. That is not independent approval: a GitHub principal that can change
the trusted revision can also change the key and verifier. The signed
`approver_key_sha256` hashes the exact public-key file bytes and appears in
the verified plan for comparison with an independently reviewed enrollment.
It is an audit identifier, not protection against someone who controls the
branch. This draft deliberately does not pretend that Git history checked by
the same branch provides an independent trust root.

Do not enroll an operator key, merge this draft, or restore a paid job as part
of this review. A follow-up to enable paid execution needs an explicit approval
boundary not controlled by the shared GitHub login, independent review of the
workflow and key enrollment, and a dedicated bounded inference key.

## Offline rehearsal

Use a throwaway Ed25519 key pair or run the unit tests. Do not send private keys
or API keys to GitHub. Give the CLI the exact **public** key file, the full
commit SHA, and canonical UTC issuance and expiry. The claimed issuance is
signed but is not an independently attested timestamp. Verification requires
`issued <= now < expires` and a window no longer than 24 hours.

```bash
python3 -m scripts.qbt_timing_paid --approval-message timing-approval.json \
  --approver-public-key <local-public-key-file> --commit <approved-develop-sha> \
  --issued <YYYY-MM-DDTHH:MM:SSZ> --expires <YYYY-MM-DDTHH:MM:SSZ>
ssh-keygen -Y sign -f <local-private-key-file> -n qbt-timing-paid-v2 timing-approval.json
```

The proposed hosted verifier takes the original `holdout_base64`,
`approval_issued_utc`, `approval_expires_utc`, and the detached signature
as `approval_signature_base64`. It validates the exact revision and frozen
plan and prints only plan metadata. The provider cap and local reservation
in the signed plan describe proposed limits; neither is spent or checked
against a provider in this rehearsal.

The guard allows only attempt 1 of run number 1 for this workflow, not one
run per approval. A wrong-ref dispatch, failure, cancellation, or branch
advance can consume run 1 without a successful verification. Reruns and later
dispatches cannot recover it. If this path is ever enabled, rehearse offline
first and remove the feature branch after merge to reduce wrong-ref mistakes.
Any replacement for the one-shot guard needs a durable atomic claim; a
historical Actions API lookup alone is not that claim.
