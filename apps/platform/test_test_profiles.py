"""Check the profile entry point without requiring external test services."""

import os
import subprocess
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / "scripts/test_profiles.sh"


def test_s3_profile_requires_credentials_but_not_database_or_cli(tmp_path):
    env = {
        "PATH": os.environ["PATH"],
        "PYTHON": "/bin/echo",
        "QBT_BINARY": str(tmp_path / "does-not-exist"),
        "QBT_TEST_OBJECT_ENDPOINT": "http://127.0.0.1:19000",
        "QBT_TEST_OBJECT_BUCKET": "qbt-test",
    }
    args = ["bash", str(SCRIPT), "s3"]
    missing = subprocess.run(args, cwd=tmp_path, env=env, capture_output=True, text=True, check=False)
    assert missing.returncode == 2
    assert "Missing prerequisite: set test-only AWS_ACCESS_KEY_ID" in missing.stderr

    env.update(AWS_ACCESS_KEY_ID="test", AWS_SECRET_ACCESS_KEY="test", AWS_DEFAULT_REGION="us-east-1")
    selected = subprocess.run(args, cwd=tmp_path, env=env, capture_output=True, text=True, check=True)
    assert selected.stdout.strip() == "-m pytest apps/platform/test_object_storage.py -rs -m s3 and not db"
