import subprocess
import sys

from trot import __version__


def test_version_flag():
    result = subprocess.run(
        [sys.executable, "-m", "trot", "--version"], capture_output=True, text=True
    )
    assert result.returncode == 0
    assert result.stdout.strip() == f"trot {__version__}"
