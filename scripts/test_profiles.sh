#!/usr/bin/env bash
# Run from any directory. Paths and relative QBT_BINARY values are repo-root-relative.
set -euo pipefail

root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
cd "$root"
python=${PYTHON:-python3}
export QBT_TEST_FORBID_SKIPS=1
export NO_PROXY="${NO_PROXY:+$NO_PROXY,}127.0.0.1,localhost"
export no_proxy="${no_proxy:+$no_proxy,}${NO_PROXY}"
# The local DB/browser profiles own their API and worker; do not attach to an existing API.
unset QBT_TEST_REUSE_SERVICES

missing() { echo "Missing prerequisite: $*" >&2; exit 2; }
require_cli() {
    export QBT_BINARY=${QBT_BINARY:-target/release/qbt}
    if [[ "$QBT_BINARY" != /* ]]; then QBT_BINARY="$root/$QBT_BINARY"; fi
    [[ -f "$QBT_BINARY" && -x "$QBT_BINARY" ]] || missing "build qbt with cargo build --locked --release --bin qbt, or set QBT_BINARY"
}
require_db() {
    [[ -n ${DATABASE_URL:-} ]] || missing "set DATABASE_URL to a disposable PostgreSQL database"
}
pytest_profile() {
    "$python" -m pytest apps/platform -rs -m "$1"
}

case "${1:-}" in
    cli)
        require_cli
        PYTHON="$python" bash scripts/e2e_verify.sh "$QBT_BINARY"
        ;;
    unit)
        require_cli
        pytest_profile 'not db and not browser and not s3 and not compose'
        ;;
    db)
        require_db
        require_cli
        pytest_profile 'db and not browser and not s3 and not compose'
        ;;
    s3)
        [[ -n ${QBT_TEST_OBJECT_ENDPOINT:-} && -n ${QBT_TEST_OBJECT_BUCKET:-} ]] ||
            missing "set QBT_TEST_OBJECT_ENDPOINT and QBT_TEST_OBJECT_BUCKET for a disposable private S3 bucket"
        [[ -n ${AWS_ACCESS_KEY_ID:-} && -n ${AWS_SECRET_ACCESS_KEY:-} && -n ${AWS_DEFAULT_REGION:-} ]] ||
            missing "set test-only AWS_ACCESS_KEY_ID, AWS_SECRET_ACCESS_KEY and AWS_DEFAULT_REGION"
        "$python" -m pytest apps/platform/test_object_storage.py -rs -m 's3 and not db'
        ;;
    browser)
        require_db
        require_cli
        pytest_profile 'browser and not s3 and not compose'
        ;;
    compose)
        [[ -n ${COMPOSE_PROJECT_NAME:-} ]] || missing "set COMPOSE_PROJECT_NAME to your disposable Compose project"
        docker compose version >/dev/null 2>&1 || missing "install Docker with the Compose plugin"
        docker info >/dev/null 2>&1 || missing "start or connect to a Docker daemon"
        "$python" apps/platform/test_compose.py
        ;;
    *)
        echo "Usage: $0 {cli|unit|db|s3|browser|compose}" >&2
        exit 2
        ;;
esac
