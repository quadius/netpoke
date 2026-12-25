#!/usr/bin/env bash
# Builds the two self-contained files:
#
#   dist/netpoke-linux.pyz     one file. Install: python3 netpoke-linux.pyz install
#   dist/netpoke-windows.zip   unzip, double-click Install.cmd. Python is included.
#
# The Windows bundle uses the official embeddable Python from python.org, checked against a
# pinned SHA-256 and cached in ~/.cache/netpoke-build (downloaded once).
set -euo pipefail
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
OUT="$REPO/dist"
VER="$(sed -n 's/^version = "\(.*\)"/\1/p' "$REPO/pyproject.toml")"
PYVER=3.12.10
PYZIP="python-$PYVER-embed-amd64.zip"
PYSHA=4acbed6dd1c744b0376e3b1cf57ce906f9dc9e95e68824584c8099a63025a3c3
CACHE="${XDG_CACHE_HOME:-$HOME/.cache}/netpoke-build"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT
mkdir -p "$OUT" "$CACHE"

copy_package() {   # $1 = destination folder that will contain netpoke/
  mkdir -p "$1/netpoke/gui/static"
  cp "$REPO"/netpoke/*.py "$REPO/netpoke/defaults.json" "$1/netpoke/"
  cp "$REPO"/netpoke/gui/*.py "$1/netpoke/gui/"
  cp "$REPO"/netpoke/gui/static/* "$1/netpoke/gui/static/"
  # Sites excluded from the start in the builds for one particular network (a build setting,
  # not part of the source): NETPOKE_EXCLUDE_SITES="example.edu another.example"
  if [ -n "${NETPOKE_EXCLUDE_SITES:-}" ]; then
    python3 -I - "$1/netpoke/defaults.json" $NETPOKE_EXCLUDE_SITES <<'PY'
import json, sys
d = json.load(open(sys.argv[1]))
d["exclude"]["sites"] = sys.argv[2:]
json.dump(d, open(sys.argv[1], "w"), indent=2)
PY
  fi
}

# ---------------------------------------------------------------- Linux: one .pyz file
copy_package "$WORK/pyz"
cat > "$WORK/pyz/__main__.py" <<'EOF'
import os, runpy, sys
os.environ["NETPOKE_BUNDLE"] = os.path.abspath(sys.argv[0])   # this .pyz file (install copies it)
runpy.run_module("netpoke", run_name="__main__", alter_sys=True)
EOF
python3 -m zipapp "$WORK/pyz" -p "/usr/bin/env python3" -c -o "$OUT/netpoke-linux.pyz"
chmod 755 "$OUT/netpoke-linux.pyz"

# ---------------------------------------------------------------- Windows: zip with Python
if [ ! -f "$CACHE/$PYZIP" ]; then
  curl -fsSL -o "$CACHE/$PYZIP.part" "https://www.python.org/ftp/python/$PYVER/$PYZIP"
  mv "$CACHE/$PYZIP.part" "$CACHE/$PYZIP"
fi
echo "$PYSHA  $CACHE/$PYZIP" | sha256sum -c --quiet - || { echo "embeddable Python checksum mismatch" >&2; exit 1; }

W="$WORK/win/netpoke"
mkdir -p "$W/python" "$W/app"
python3 -I -c "import zipfile,sys; zipfile.ZipFile(sys.argv[1]).extractall(sys.argv[2])" "$CACHE/$PYZIP" "$W/python"
# Python's search path: its own stdlib zip, its folder, and our code in ..\app
printf 'python312.zip\r\n.\r\n..\\app\r\n' > "$W/python/python312._pth"
copy_package "$W/app"

crlf() { sed 's/$/\r/' > "$1"; }
crlf "$W/netpoke.cmd" <<'EOF'
@"%~dp0python\python.exe" -m netpoke %*
EOF
crlf "$W/Install.cmd" <<'EOF'
@echo off
rem Installs netpoke for this Windows user (no administrator rights needed).
"%~dp0python\python.exe" -m netpoke install
echo.
pause
EOF
crlf "$W/Open Netpoke.cmd" <<'EOF'
@start "" "%~dp0python\pythonw.exe" -m netpoke.gui
EOF
python3 -I "$REPO/release/windows/make_icon.py" "$W/netpoke.ico"
crlf "$W/README.txt" <<EOF
netpoke $VER for Windows (portable)
====================================

The easiest way to get Netpoke is the installer, Netpoke-Setup-$VER.exe: it adds Netpoke to
the Start menu and to Settings > Apps. This zip is the portable version:

  Open Netpoke.cmd   opens the Netpoke app from this folder, without installing anything.
  Install.cmd        installs it for this Windows user (no admin rights): Start menu, and the
                     netpoke command for terminals.

The netpoke command (open a NEW terminal after Install.cmd):

  netpoke roblox          Roblox (exit Roblox first)
  netpoke steam           Steam  (Steam menu > Exit first)
  netpoke chrome          or msedge, brave, helium, firefox (close the browser first)
  netpoke on              everything that follows the Windows proxy setting, until Ctrl-C
  netpoke off             undo the proxy setting if a netpoke window was killed
  netpoke doctor          check the setup
  netpoke uninstall       remove netpoke (your settings are kept)

The Start menu also gets a "netpoke" folder with shortcuts.

If Windows SmartScreen warns about Install.cmd: More info > Run anyway.
(python\python.exe is the official Python from python.org, signed by the
Python Software Foundation.)
EOF
rm -f "$OUT/netpoke-windows.zip"
(cd "$WORK/win" && python3 -I -c "
import os, sys, zipfile
with zipfile.ZipFile(sys.argv[1], 'w', zipfile.ZIP_DEFLATED) as z:
    for root, _, files in os.walk('netpoke'):
        for f in sorted(files):
            p = os.path.join(root, f)
            z.write(p, p)
" "$OUT/netpoke-windows.zip")

ls -l "$OUT/netpoke-linux.pyz" "$OUT/netpoke-windows.zip"
