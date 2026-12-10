#!/usr/bin/env bash
# Run only against an already downloaded, pinned local TLC jar.
set -euo pipefail

if [[ $# != 2 ]]; then
    echo "Usage: $0 /path/to/tla2tools.jar /path/to/log-directory" >&2
    exit 2
fi
jar=$(realpath "$1")
mkdir -p "$2"
logs=$(realpath "$2")
cd -- "$(dirname -- "$0")"

# Upstream v1.7.4 asset; see docs/paper-order-verification.md.
# scripts/check_ci_pins.py reads this line; keep it equal to TLC_SHA256 in CI.
tlc_sha256='936a262061c914694dfd669a543be24573c45d5aa0ff20a8b96b23d01e050e88'
printf '%s  %s\n' "$tlc_sha256" "$jar" \
    | sha256sum --strict --check -
work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT
cp PaperOrder.tla PaperOrder.cfg "$work/"
cd -- "$work"
export LC_ALL=C

run_tlc() {
    local config=$1 name=$2
    timeout --kill-after=3s 30s java -Xmx512m -XX:+UseParallelGC -jar "$jar" \
        -workers 1 -seed 1 -fp 0 -config "$config" -metadir "states-$name" PaperOrder.tla \
        2>&1 | tee "$logs/$name.log"
}

# Controls replace these declarations. Validate the original first so a
# dropped baseline assertion cannot be silently reinserted only by a control.
require_config_line() {
    if ! grep -Fxq "$1" PaperOrder.cfg; then
        printf 'Missing required baseline declaration: %s\n' "$1" >&2
        exit 2
    fi
}
require_config_line 'SPECIFICATION Spec'
require_config_line '    AllowMissingRetry = FALSE'
require_config_line 'INVARIANTS TypeOK AtMostOneSubmit ReservationSafety ExactlyOnceFillAccounting'
require_config_line 'PROPERTIES WorkerWritesAreFenced SendIsFenced MissingDoesNotAuthorize'

run_tlc PaperOrder.cfg baseline
grep -Fq 'Model checking completed. No error has been found.' "$logs/baseline.log"
grep -Eq '[0-9]+ distinct states found, 0 states left on queue\.' "$logs/baseline.log"

expect_counterexample() {
    local invariant=$1 name=$2 status=0
    run_tlc "$name.cfg" "$name" || status=$?
    # TLC's invariant-violation exit code and exact invariant name. A crash,
    # syntax error or timeout is not evidence that the negative control works.
    if [[ $status != 12 ]] ||
        ! grep -Fxq "Error: Invariant $invariant is violated." "$logs/$name.log"; then
        echo "Expected TLC invariant violation $invariant in $name (exit $status)." >&2
        return 1
    fi
}

# These expected counterexamples witness non-vacuous reachability in the safe model.
for invariant in NoTerminalWitness NoCrashWitness NoMissingWitness NoLateAcceptWitness NoReportWitness; do
    sed -E "s/^INVARIANTS .*/INVARIANT $invariant/; /^PROPERTIES /d" \
        PaperOrder.cfg > "$invariant.cfg"
    expect_counterexample "$invariant" "$invariant"
done

# Deliberately allow an unsafe retry, then let TLC expose a second submission.
sed -E 's/AllowMissingRetry = FALSE/AllowMissingRetry = TRUE/;
    s/^INVARIANTS .*/INVARIANT AtMostOneSubmit/; /^PROPERTIES /d' \
    PaperOrder.cfg > weakened.cfg
expect_counterexample AtMostOneSubmit weakened
