# One-shot signed paid timing experiment

This is a separate workflow from the no-key rehearsal. It is not the ongoing
pilot and cannot place orders. The hosted no-key run 49826345523 confirmed
the exact 111-request set. The launcher checks those same pinned hashes and
does not permit retries, an edited plan, a second dispatch, or a job rerun.

**Do not dispatch the paid workflow to test it.** This draft intentionally
contains no operator key. It is disabled until the operator supplies only
their OpenSSH Ed25519 **public** key for review at
`.github/qbt-timing-approver.pub` on protected `develop`. The operator keeps
the private signing key off GitHub and inaccessible to agent automation.
Using the same GitHub account to dispatch is not itself approval. Configure
the `qbt-timing-lab` environment for `develop` only and keep the capped inference
key in its environment secret, not at repository scope. The pilot key is
never used. A trusted branch, runner and public-key enrollment are required.

After review and merge, the operator can sign an expiring approval on
their own machine. Use the **current full develop SHA** for the approved
workflow revision and a UTC expiry less than 24 hours ahead. For a new
Ed25519 identity, create it locally with OpenSSH `ssh-keygen -t ed25519`;
use a passphrase and keep the private file local.

```bash
python3 -m scripts.qbt_timing_paid --approval-message timing-approval.json \
  --commit <approved-develop-sha> --expires <YYYY-MM-DDTHH:MM:SSZ>
ssh-keygen -Y sign -f <local-private-key-file> -n qbt-timing-paid-v1 timing-approval.json
```

Dispatch on `develop` with the same `holdout_base64` as the dry run,
`approval_expires_utc` set exactly as signed, and `approval_signature_base64`
set to standard base64 of the detached `timing-approval.json.sig` file.
Only publish the detached signature, not a private key or provider key
in workflow inputs. Approval binds the first attempt, exact commit, original
dry run, model, input and request hashes, 111 calls, and spend limits.
A branch advance requires a new signature. Invalid input consumes the first
run, so rehearse the offline signing flow before dispatch. Subsequent
dispatches and reruns skip the paid job even if the first run failed.

The no-secret verification job checks approval before the paid job can start.
The paid job rechecks approval and the actual OpenRouter key: non-resetting
inference key capped at $0.20 or less, with at least $0.1086912 remaining.
The local request reservation is $0.1086912, not a provider billing guarantee.
A non-inference OpenRouter metadata request is used to check the key cap.
On error the collector stops without retrying and retains its sanitized
journal when available. Output is visible per public repository Actions
permissions; it contains no credential or raw response.
