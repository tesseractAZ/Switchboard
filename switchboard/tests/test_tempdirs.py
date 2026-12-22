"""A test run leaves no temporary folder behind (_tempdirs.py).

    python3 -m pytest switchboard/tests/test_tempdirs.py

Before this, a full run left about 3,400 folders in the system temporary
directory, most of them made by helpers that make a fresh folder on every
call. Two checks run a small suite in a fresh process, as pytest and as a
file on its own, with TMPDIR set to an empty folder, through the real
conftest.py, _runner.py and _tempdirs.py, and require that folder to be empty
again when the process has exited. A third imports every real test file that
has a runner the same way.
"""
import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
from pathlib import Path

import _tempdirs

TESTS = Path(__file__).resolve().parent

# Leaves behind each kind of thing a test makes in the usual place: a folder,
# a file, a file kept by NamedTemporaryFile, pytest's tmp_path, and a folder
# made by a process it starts with the run's environment. (A folder made with
# dir=, or by a process given an environment built from scratch, is outside
# the run's folder: _tempdirs.py.) Then forks a child that runs the exit
# handlers it inherited, and takes a socket folder in /tmp.
_SAMPLE = '''
import atexit
import os
import subprocess
import sys
import tempfile

import _tempdirs


def test_leaves_what_it_makes(tmp_path):
    tempfile.mkdtemp(prefix="kept-")
    fd, _ = tempfile.mkstemp(prefix="kept-")
    os.close(fd)
    tempfile.NamedTemporaryFile(prefix="kept-", delete=False).close()
    (tmp_path / "kept").write_text("x")
    subprocess.run([sys.executable, "-c",
                    "import tempfile; tempfile.mkdtemp(prefix='child-')"], check=True)


def test_a_forked_child_leaves_the_runs_folder():
    if not hasattr(os, "fork"):
        return
    pid = os.fork()
    if pid == 0:
        atexit._run_exitfuncs()
        os._exit(0)
    os.waitpid(pid, 0)
    assert os.path.isdir(_tempdirs.private_root())


def test_a_socket_folder_too_long_for_the_usual_place_is_made_in_tmp():
    long = tempfile.mkdtemp(prefix="x" * 90)
    saved = tempfile.tempdir
    tempfile.tempdir = long
    try:
        d = _tempdirs.socket_dir("sbt-")
    finally:
        tempfile.tempdir = saved
    assert os.path.dirname(d) == "/tmp", d
    with open(os.environ["SB_TEMPDIRS_REPORT"], "a") as fh:
        fh.write(d + "\\n")
'''

_RUNNER = 'if __name__ == "__main__":\n    import _runner\n    raise SystemExit(_runner.run(globals()))\n'


def _run(args, files):
    """Runs `args` in a folder holding `files` and the real helpers, with TMPDIR
    an empty folder. Returns the process, what is left in that folder, and the
    socket folders the sample reported."""
    work = Path(tempfile.mkdtemp(prefix="sb-tempdirs-work-"))
    for name in ("conftest.py", "_runner.py", "_tempdirs.py"):
        shutil.copy(TESTS / name, work / name)
    for name, text in files.items():
        (work / name).write_text(text, encoding="utf-8")
    empty = Path(tempfile.mkdtemp(prefix="sb-tempdirs-tmp-"))
    report = work / "socket-dirs.txt"
    env = dict(os.environ, TMPDIR=str(empty), SB_TEMPDIRS_REPORT=str(report),
               PYTHONDONTWRITEBYTECODE="1")
    p = subprocess.run([sys.executable, *args], cwd=work, env=env, timeout=120,
                       stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    sockets = report.read_text().split() if report.exists() else []
    return p, sorted(os.listdir(empty)), sockets


def test_the_run_makes_its_temporary_folders_in_one_of_its_own():
    root = _tempdirs.private_root()
    assert os.path.basename(root).startswith("sb-tests-"), root
    assert tempfile.gettempdir() == root
    assert os.environ["TMPDIR"] == root
    assert os.path.dirname(tempfile.mkdtemp()) == root


def test_a_socket_folder_stays_where_it_is_made_up_to_80_characters():
    # The run's folder can itself be longer than 80 characters (a long TMPDIR,
    # such as a sandbox's, makes it so), so the lengths are built up from a
    # folder in /tmp. mkdtemp names a folder with the prefix and 8 random characters.
    prefix, saved = "sbt-", tempfile.tempdir
    top = tempfile.mkdtemp(prefix="sb-tempdirs-", dir="/tmp")
    made = [top]
    try:
        for length in (80, 81):
            base = os.path.join(top, "x" * (length - len(top) - len("//" + prefix) - 8))
            os.makedirs(base)
            assert len(os.path.join(base, prefix + "12345678")) == length
            tempfile.tempdir = base
            d = _tempdirs.socket_dir(prefix)
            made.append(d)
            assert os.path.dirname(d) == (base if length == 80 else "/tmp"), (length, d)
    finally:
        tempfile.tempdir = saved
        for d in made:
            shutil.rmtree(d, ignore_errors=True)


def test_a_pytest_run_leaves_no_temporary_folder_behind():
    p, left, sockets = _run(["-m", "pytest", "-q", "-p", "no:cacheprovider", "test_sample.py"],
                            {"test_sample.py": _SAMPLE})
    assert p.returncode == 0 and "3 passed" in p.stdout, p.stdout
    assert left == [], left
    assert len(sockets) == 1, sockets
    assert not os.path.exists(sockets[0]), sockets


def test_a_test_file_run_on_its_own_leaves_no_temporary_folder_behind():
    # The standalone runner skips tests that take a pytest fixture.
    sample = _SAMPLE.replace("def test_leaves_what_it_makes(tmp_path):",
                             "def test_leaves_what_it_makes():")
    sample = sample.replace('    (tmp_path / "kept").write_text("x")\n', "")
    p, left, sockets = _run(["test_sample.py"], {"test_sample.py": sample + "\n\n" + _RUNNER})
    assert p.returncode == 0 and "OK: 3 test(s) run" in p.stdout, p.stdout
    assert left == [], left
    assert len(sockets) == 1, sockets
    assert not os.path.exists(sockets[0]), sockets


def test_no_test_file_run_on_its_own_leaves_a_folder_made_as_it_is_imported():
    """A test file run on its own is imported before its runner takes the run's
    folder, so one that makes a folder as it is imported takes it first itself
    (test_console.py, test_wakeup.py). Each file with a runner is imported
    here in a fresh process, as running it on its own does, with TMPDIR an
    empty folder that must be empty again once the process has exited."""
    import concurrent.futures
    import re
    files = [p.name for p in sorted(TESTS.glob("test_*.py"))
             if re.search(r'^if __name__ == "__main__":', p.read_text(), re.M)]
    assert len(files) >= 30, files
    # As from a shell: none of the paths conftest.py sets for a pytest run.
    env = {k: v for k, v in os.environ.items() if not k.startswith("SWITCHBOARD_")}

    def imported(name):
        empty = tempfile.mkdtemp(prefix="sb-tempdirs-tmp-")
        p = subprocess.run([sys.executable, "-c", "import runpy, sys; runpy.run_path(sys.argv[1])", name],
                           cwd=TESTS, env=dict(env, TMPDIR=empty, PYTHONDONTWRITEBYTECODE="1"),
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=120)
        return name, p.returncode, p.stdout[-600:], sorted(os.listdir(empty))

    with concurrent.futures.ThreadPoolExecutor(8) as pool:
        results = list(pool.map(imported, files))
    failed = [(name, rc, out) for name, rc, out, _ in results if rc]
    assert not failed, failed
    left = {name: names for name, _, _, names in results if names}
    assert not left, left


if __name__ == "__main__":
    import _runner
    raise SystemExit(_runner.run(globals()))
