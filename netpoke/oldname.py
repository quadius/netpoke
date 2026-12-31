"""This program was called "Bypass" (package bypassd) up to version 0.9.2.

Its settings are taken over once, and on Windows an installed copy is removed by its own
uninstaller: two copies would compete for the same Windows proxy setting.
"""
import os
import shutil
import subprocess
import sys

_NO_WINDOW = 0x08000000


def adopt_settings(new_config, override="NETPOKE_CONFIG"):
    """Copy the old settings folder if there are no new settings yet. The old one is kept."""
    if os.environ.get(override) or sys.platform == "darwin":       # there was no Bypass for Mac
        return False
    new = os.path.dirname(new_config)
    old = os.path.join(os.path.dirname(new), "bypassd")
    if os.path.exists(new) or not os.path.isdir(old):
        return False
    tmp = new + ".tmp"
    try:
        shutil.rmtree(tmp, ignore_errors=True)
        shutil.copytree(old, tmp)
        os.rename(tmp, new)             # all of it or nothing
    except OSError:
        shutil.rmtree(tmp, ignore_errors=True)
        return False
    return True


def old_install():
    """The folder of an installed Bypass (Windows), or None."""
    base = os.environ.get("LOCALAPPDATA")
    folder = os.path.join(base, "Programs", "bypass") if base else ""
    return folder if folder and os.path.isfile(os.path.join(folder, "python", "python.exe")) else None


def _run(cmd, folder, timeout):
    try:
        return subprocess.run(cmd, cwd=os.path.dirname(folder), stdin=subprocess.DEVNULL,
                              capture_output=True, timeout=timeout,
                              creationflags=_NO_WINDOW if sys.platform == "win32" else 0).returncode
    except (OSError, subprocess.TimeoutExpired):
        return None


def quit_old():
    """Close a running Bypass, which puts the Windows proxy setting back."""
    folder = old_install()
    if folder:
        _run([os.path.join(folder, "python", "python.exe"), "-m", "bypassd.gui", "--quit"], folder, 60)


def remove_old():
    """Uninstall Bypass with its own uninstaller, which undoes what it changed and keeps the
    settings. Returns True if there was one."""
    folder = old_install()
    if not folder:
        return False
    setup = os.path.join(folder, "unins000.exe")
    if os.path.isfile(setup):
        _run([setup, "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART"], folder, 300)
    else:
        _run([os.path.join(folder, "python", "python.exe"), "-m", "bypassd", "uninstall"], folder, 300)
    return True
