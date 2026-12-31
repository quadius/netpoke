"""The desktop app's Mac side: its wording, the apps it offers, icons, open programs, and the way
to maclaunch, macproc and macproxy. The other modules ask IS_MAC here, so that a test on any
system can switch it on with those three replaced by fakes.
"""
import os
import plistlib
import re
import shutil
import subprocess
import sys
import tempfile

IS_MAC = sys.platform == "darwin"

# The app's texts are written for Windows; these phrases read differently on a Mac. First match
# first. Only whole phrases: a program or website with "PC" in its name keeps it.
_WORDS = [
    ("Restore Windows proxy settings", "Restore the Mac's proxy settings"),
    ("your Windows proxy setting", "the Mac's proxy setting"),
    ("the Windows proxy setting", "the Mac's proxy setting"),
    ("The Windows proxy setting", "The Mac's proxy setting"),
    ("Windows proxy setting", "Proxy setting"),
    ("(or Windows)", "(or macOS)"),
    ("The local relay is only needed on Windows.", "The local relay isn't needed on a Mac."),
    ("Only needed on Windows.", "Not needed on a Mac."),
    (" (as Steam > Exit does)", ""),
    ("install the Tor Expert Bundle", "install Tor"),
    ("check the system tray too", "check the menu bar too"),
    ("for example Ubisoft Connect", "for example Safari"),
    (", installed for this Windows user.", "."),
    ("Open it from this icon. Right-click to turn it off or quit.",
     "Use its menu bar icon to open it, turn it off or quit."),
    ("this PC", "this Mac"),
]


def say(text):
    """A text of the app, in Mac words on a Mac; unchanged elsewhere."""
    if IS_MAC:
        for windows, mac in _WORDS:
            text = text.replace(windows, mac)
    return text


def sentence(message):
    """What the netpoke command said, as a sentence of the app: without "run: netpoke ..."."""
    text = re.sub(r"\s*\(?\b(?:run|try|use):?\s*`?netpoke [a-z-]+[^.;)]*`?\)?", "", message, flags=re.I)
    text = say(re.sub(r"\bnetpoke\b", "Netpoke", text.strip() or message))
    return text[:1].upper() + text[1:] + ("" if text.endswith((".", "!", "?")) else ".")


def launcher():
    """The module that knows how this system finds and starts programs."""
    if IS_MAC:
        from .. import maclaunch
        return maclaunch
    from .. import winlaunch
    return winlaunch


def app_key(path):
    from .. import macproc
    return macproc.app_key(path)


def _app(app_id, name, file=None):
    return app_id, name, lambda: launcher().locate(file or app_id), None


APPS = [_app("safari", "Safari"), _app("chrome", "Chrome"), _app("msedge", "Edge"),
        _app("firefox", "Firefox", "Firefox.app"), _app("brave", "Brave"), _app("steam", "Steam"),
        _app("roblox", "Roblox"), _app("discord", "Discord", "Discord.app"),
        _app("spotify", "Spotify", "Spotify.app")]

# Names people know, by app_key.
NICE = {"safari.app": "Safari", "google chrome.app": "Chrome", "microsoft edge.app": "Edge",
        "firefox.app": "Firefox", "brave browser.app": "Brave", "opera.app": "Opera", "steam.app": "Steam",
        "roblox.app": "Roblox", "discord.app": "Discord",
        "spotify.app": "Spotify", "epic games launcher.app": "Epic Games Launcher", "whatsapp.app": "WhatsApp",
        "telegram.app": "Telegram", "zoom.us.app": "Zoom", "microsoft teams.app": "Teams"}


def is_app(path):
    return os.path.isdir(os.path.join(path, "Contents", "MacOS"))


def validate_path(path):
    """An app or program the user picked or typed: None if usable, else why not."""
    if is_app(path):
        return None
    if os.path.isdir(path):
        return "Choose an app."
    if not os.path.isfile(path):
        return "That app doesn't exist."
    if not os.access(path, os.X_OK):
        return "That file isn't an app or a program."
    return None


def _info(bundle):
    try:
        with open(os.path.join(bundle, "Contents", "Info.plist"), "rb") as fh:
            info = plistlib.load(fh)
        return info if isinstance(info, dict) else {}
    except Exception:                   # noqa: BLE001 - another program's file: any damage is possible
        return {}


def open_programs():
    """[{exe, path}] of the apps open now, without macOS's own services and background helpers."""
    from .. import macproc
    out, seen = [], set()
    for _pid, path in macproc.processes():
        bundle = macproc.bundle_path(path)
        key = macproc.app_key(path)
        # (Safari runs from /System/Volumes, or from /Applications.)
        if not bundle or key in seen or key == "netpoke.app" or "/System/Library/" in bundle:
            continue
        seen.add(key)
        info = _info(bundle)
        if info.get("LSBackgroundOnly") or (info.get("LSUIElement") and "/Library/" in bundle):
            continue                    # updaters and the like; menu bar apps in /Applications stay
        out.append({"exe": key, "path": bundle})
    return out


def around(prog):
    """The name to show for a program (its app_key) that connected around Netpoke, or None for
    macOS's own services, which do that whatever the setting says."""
    key = prog.lower()
    if key in NICE:
        return NICE[key]
    return prog[:-4] if key.endswith(".app") and key != "netpoke.app" else None


def icon_png(path, size=64, run=subprocess.run):
    """An app's icon as PNG bytes, or None."""
    from .. import macproc
    bundle = path and (macproc.bundle_path(path) or (path if is_app(path) else None))
    if not bundle:
        return None
    res = os.path.join(bundle, "Contents", "Resources")
    name = os.path.basename(str(_info(bundle).get("CFBundleIconFile") or "AppIcon"))
    src = os.path.join(res, name if name.lower().endswith(".icns") else name + ".icns")
    if not os.path.isfile(src):
        return None
    tmp = tempfile.mkdtemp(prefix="netpoke-icon-")
    try:
        out = os.path.join(tmp, "icon.png")
        run(["/usr/bin/sips", "-s", "format", "png", "-Z", str(size), src, "--out", out],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=20)
        with open(out, "rb") as fh:
            data = fh.read()
        return data if data.startswith(b"\x89PNG") else None
    except (OSError, subprocess.SubprocessError):
        return None
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def open_app(cmd, run=subprocess.run):
    """Open an app as the Finder does. OSError if macOS refuses."""
    if not is_app(cmd[0]):
        subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True)
        return
    args = ["--args", *cmd[1:]] if cmd[1:] else []
    try:
        r = run(["/usr/bin/open", "-a", cmd[0], *args], stdin=subprocess.DEVNULL, capture_output=True, timeout=30)
    except subprocess.SubprocessError as e:
        raise OSError("macOS didn't answer") from e
    if r.returncode:
        raise OSError("macOS couldn't open it")


def find_tor():
    """Tor in the places a Mac has it, which are not on an app's PATH."""
    return launcher().find_tor() if IS_MAC else None


def shell():
    """The native window and menu bar icon this app was started by, or None."""
    if not IS_MAC:
        return None
    from . import macshell
    return macshell.current()


def alert(text):
    """A plain alert, for an error before or without a window."""
    subprocess.run(["/usr/bin/osascript", "-e", "on run argv", "-e",
                    'display alert "Netpoke" message (item 1 of argv)', "-e", "end run", text],
                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def signin_get():
    return launcher().launch_agent_mode() == "background"


def signin_set(on, proxy_in_use=False):
    """Off keeps the entry that puts the proxy setting back after a power cut while it is needed."""
    launcher().launch_agent("background" if on else "restore" if proxy_in_use else None)
