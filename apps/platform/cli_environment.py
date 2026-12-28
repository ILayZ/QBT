"""Explicit environment passed to platform-owned QBT CLI subprocesses."""

import os

# Paths needed for executable discovery (Windows) and temporary files.
_COMMON = ("PATH", "TMP", "TEMP", "TMPDIR", "RAYON_NUM_THREADS", "POLARS_MAX_THREADS")
_WINDOWS = ("SYSTEMROOT", "WINDIR", "PATHEXT")
_POSIX = ("LANG", "LC_ALL", "LC_CTYPE")


def cli_environment(*, progress_path=None, environ=None, windows=None):
    """Build a new allowlisted environment; never copy service configuration."""
    source = os.environ if environ is None else environ
    windows = os.name == "nt" if windows is None else windows
    if windows:
        source = {key.upper(): value for key, value in source.items()}
    keys = (*_COMMON, *(_WINDOWS if windows else _POSIX))
    env = {key: source[key] for key in keys if key in source}
    env["RUST_BACKTRACE"] = "0"
    if progress_path is not None:
        env["QBT_PROGRESS_FILE"] = str(progress_path)
    return env
