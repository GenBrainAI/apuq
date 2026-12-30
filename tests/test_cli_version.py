"""`apuq --version` prints the version and exits 0, as a user sees it: in a new process, on standard output."""

import subprocess
import sys

import apuq


def test_version_is_printed_on_standard_output():
    done = subprocess.run([sys.executable, "-m", "apuq.cli", "--version"], capture_output=True, text=True, timeout=60)
    assert (done.returncode, done.stdout, done.stderr) == (0, apuq.__version__ + "\n", "")


def test_help_names_the_version_option():
    done = subprocess.run([sys.executable, "-m", "apuq.cli", "--help"], capture_output=True, text=True, timeout=60)
    assert done.returncode == 0 and "--version" in done.stdout
