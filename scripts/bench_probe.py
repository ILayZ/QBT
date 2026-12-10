"""Measure one POSIX child from a fresh interpreter, not the fixture producer."""

import json
import os
import subprocess
import sys
import time


def main():
    stdout_path, stderr_path, *cmd = sys.argv[1:]
    with open(stdout_path, "wb") as out, open(stderr_path, "wb") as err:
        start = time.perf_counter()
        proc = subprocess.Popen(cmd, stdout=out, stderr=err)
        _, status, usage = os.wait4(proc.pid, 0)
        proc.returncode = os.waitstatus_to_exitcode(status)
        seconds = time.perf_counter() - start
    print(json.dumps({
        "returncode": proc.returncode,
        "seconds": seconds,
        "peak": usage.ru_maxrss // 1024 if sys.platform == "darwin" else usage.ru_maxrss,
        "cpu_seconds": usage.ru_utime + usage.ru_stime,
    }))


if __name__ == "__main__":
    main()
