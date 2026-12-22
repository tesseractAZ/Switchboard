"""One temporary folder for a whole test run, removed when the run ends.

Tests make temporary folders with tempfile and most never remove them:
test_rtpmon's _drive_samples makes up to three on every call, and a full run
left about 3,400 in the system temporary directory. Rather than each test
cleaning up after itself, the run gets a folder of its own. tempfile makes
everything inside it unless told where (dir=), and a process a test starts
with the run's environment inherits it through TMPDIR. A process started with
an environment built from scratch does not. The folder is removed when the
process that made it exits.

pytest's tmp_path folders are made inside it too, so they go with the run
instead of being kept for the last three runs. To look at one after a failure,
run pytest with --basetemp=<folder>, whose contents pytest deletes when a test
first asks for tmp_path.

conftest.py takes the folder for a pytest run, before anything else is made,
and _runner.run for a test file run on its own (``python3 tests/<file>.py``).
A file that makes a folder as it is imported, before its runner starts, takes
it first itself (test_console.py, test_wakeup.py).
"""
import atexit
import os
import shutil
import tempfile

_ROOT = None

# A Unix socket's path is capped at 104 bytes on macOS. A test that binds one
# needs a folder this short, leaving room for the socket's own name.
SOCKET_DIR_MAX = 80


def _remove_at_exit(path: str) -> None:
    owner = os.getpid()

    def remove() -> None:
        # A forked child runs the exit handlers it inherited. The folder is
        # still in use by the process that made it.
        if os.getpid() == owner:
            shutil.rmtree(path, ignore_errors=True)
    atexit.register(remove)


def private_root() -> str:
    """The run's folder, made on the first call. From then on tempfile makes
    its folders and files inside it unless given dir=, and TMPDIR names it to
    every process started with the run's environment."""
    global _ROOT
    if _ROOT is None:
        root = tempfile.mkdtemp(prefix="sb-tests-")
        _remove_at_exit(root)
        tempfile.tempdir = root
        os.environ["TMPDIR"] = root
        _ROOT = root
    return _ROOT


def socket_dir(prefix: str) -> str:
    """A new temporary folder short enough to bind a Unix socket in. It is made
    in the usual place when that is short enough, and otherwise in /tmp, where
    it is removed when this process exits."""
    d = tempfile.mkdtemp(prefix=prefix)
    if len(d) <= SOCKET_DIR_MAX:
        return d
    d = tempfile.mkdtemp(prefix=prefix, dir="/tmp")
    _remove_at_exit(d)
    return d
