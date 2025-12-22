import subprocess
import sys


def test_help_runs() -> None:
    cp = subprocess.run([sys.executable, "iosrun.py", "--help"], text=True, stdout=subprocess.PIPE)
    assert cp.returncode == 0
    assert "--list-devices" in cp.stdout
    assert "--clean-install" in cp.stdout
    assert "--console-kill-after-seconds" in cp.stdout


def test_list_devices_has_help_text() -> None:
    cp = subprocess.run([sys.executable, "iosrun.py", "--help"], text=True, stdout=subprocess.PIPE)
    assert cp.returncode == 0
    assert "List paired devices and exit" in cp.stdout
