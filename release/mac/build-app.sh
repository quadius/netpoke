#!/bin/bash
# Builds dist/Netpoke-<version>.dmg: Netpoke.app for Apple silicon and Intel, Python included.
# Runs on a Mac with Xcode or its command line tools; works with the bash 3.2 that macOS has.
#
#   release/mac/build-app.sh
#
# Python is python-build-standalone, checked against pinned SHA-256 sums and cached in
# ~/.cache/netpoke-build. The app has an ad-hoc signature only: Apple silicon runs nothing without
# one, but macOS still asks the user to confirm the first start (see "Open me first").
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/../.." && pwd)"
OUT="$REPO/dist"
VER="$(sed -n 's/^version = "\(.*\)"/\1/p' "$REPO/pyproject.toml")"
PBS=20261215
PYVER=3.13.18
PYLIB=python3.13
SHA_arm64=d48c41b0e03bb060c3a87e18b00e4b1947671fb0286fa6c9066e1637f40c82c8
SHA_x86_64=f42a1c210e73a27dcbecb5bafc0ef6733b5d9f2606c73fc714ecef3e3428cfc0
CACHE="${XDG_CACHE_HOME:-$HOME/.cache}/netpoke-build"
WORK="$(mktemp -d "${TMPDIR:-/tmp}/netpoke-app.XXXXXX")"
trap 'rm -rf "${WORK:?}"' EXIT
mkdir -p "$OUT" "$CACHE"
[ -n "$VER" ] || { echo "no version in pyproject.toml" >&2; exit 1; }

DMGROOT="$WORK/dmg"
APP="$DMGROOT/Netpoke.app"
RES="$APP/Contents/Resources"
mkdir -p "$APP/Contents/MacOS" "$RES/app"

say() { echo "== $*"; }

# ---------------------------------------------------------------- Python, one per processor
add_python() {   # $1 = our name of the architecture, $2 = theirs, $3 = SHA-256
  local name="cpython-$PYVER+$PBS-$2-apple-darwin-install_only_stripped.tar.gz"
  local to="$RES/python-$1" lib extra
  if [ ! -f "$CACHE/$name" ]; then
    curl -fsSL --retry 3 -o "$CACHE/$name.part" \
      "https://github.com/astral-sh/python-build-standalone/releases/download/$PBS/cpython-$PYVER%2B$PBS-$2-apple-darwin-install_only_stripped.tar.gz"
    mv "$CACHE/$name.part" "$CACHE/$name"
  fi
  if ! echo "$3  $CACHE/$name" | shasum -a 256 -c - >/dev/null; then
    rm -f "${CACHE:?}/${name:?}"
    echo "$name: checksum mismatch" >&2
    exit 1
  fi
  mkdir -p "$to"
  tar -xzf "$CACHE/$name" -C "$to" --strip-components 1

  # What a program that is not a Python installation does not need. bin/python3 contains the
  # whole interpreter: libpython is only for programs that embed it.
  lib="$to/lib/$PYLIB"
  mkdir -p "$RES/app/netpoke"           # Mozilla's root certificates, as pip carries them
  cp "$lib/site-packages/pip/_vendor/certifi/cacert.pem" "$RES/app/netpoke/cacert.pem"
  find "$to/bin" ! -type d ! -name python3 ! -name "$PYLIB" -delete
  rm -rf "${to:?}/include" "${to:?}/share"
  find "$to/lib" -mindepth 1 -maxdepth 1 ! -name "$PYLIB" -exec rm -rf {} +
  for extra in idlelib tkinter turtledemo turtle.py ensurepip venv test pydoc_data sqlite3 \
               __phello__ site-packages; do
    rm -rf "${lib:?}/${extra:?}"
  done
  rm -rf "${lib:?}"/config-*
  find "$lib/lib-dynload" \( -name '_tkinter.*' -o -name '_sqlite3.*' -o -name '_test*' \
    -o -name '_xxtestfuzz.*' -o -name 'xx*' \) -delete
  find "$to" -name '*.a' -delete
  find "$to" -name '*.pyc' -delete
  # Our code, for this Python and every one it starts, without any environment variable.
  mkdir -p "$lib/site-packages"
  echo "../../../../app" > "$lib/site-packages/netpoke.pth"
}
say "Python $PYVER"
add_python arm64 aarch64 "$SHA_arm64"
add_python x86_64 x86_64 "$SHA_x86_64"
# This machine's own (the other one may not run here). NETPOKE_BUILD_PYTHON: another 3.13.
NATIVE="$RES/python-$(uname -m)/bin/python3"
PY="${NETPOKE_BUILD_PYTHON:-$NATIVE}"

# ---------------------------------------------------------------- our code
say "Netpoke $VER"
mkdir -p "$RES/app/netpoke/gui/static"
cp "$REPO"/netpoke/*.py "$REPO/netpoke/defaults.json" "$RES/app/netpoke/"
cp "$REPO"/netpoke/gui/*.py "$RES/app/netpoke/gui/"
cp "$REPO"/netpoke/gui/static/* "$RES/app/netpoke/gui/static/"
cp "$REPO/LICENSE" "$RES/LICENSE"
# As in release/build-bundles.sh: sites excluded from the start, for one particular network.
if [ -n "${NETPOKE_EXCLUDE_SITES:-}" ]; then
  # shellcheck disable=SC2086
  "$PY" -I -B - "$RES/app/netpoke/defaults.json" $NETPOKE_EXCLUDE_SITES <<'PY'
import json, sys
d = json.load(open(sys.argv[1]))
d["exclude"]["sites"] = sys.argv[2:]
json.dump(d, open(sys.argv[1], "w"), indent=2)
PY
fi

cat > "$RES/netpoke" <<'EOS'
#!/bin/sh
# The netpoke command of Netpoke.app. A link to this file works too:
#   sudo ln -s /Applications/Netpoke.app/Contents/Resources/netpoke /usr/local/bin/netpoke
me="$0"
while [ -L "$me" ]; do
  to="$(readlink "$me")"
  case "$to" in
    /*) me="$to" ;;
    *) me="$(dirname "$me")/$to" ;;
  esac
done
here="$(cd "$(dirname "$me")" && pwd -P)"
case "$(uname -m)" in
  arm64) exec "$here/python-arm64/bin/python3" -I -m netpoke "$@" ;;
  *) exec "$here/python-x86_64/bin/python3" -I -m netpoke "$@" ;;
esac
EOS
chmod 755 "$RES/netpoke"

# Compiled ahead, because nothing may be written into the app later (that breaks its signature).
# "unchecked": Python then never compares them with the source. The format is the same for both.
"$PY" -I -B -m compileall -q -f --invalidation-mode unchecked-hash -s "$RES" \
  "$RES/app" "$RES/python-arm64/lib/$PYLIB" "$RES/python-x86_64/lib/$PYLIB"

say "Icon"
"$PY" -I -B "$HERE/make_iconset.py" "$WORK/netpoke.iconset"
iconutil -c icns -o "$RES/netpoke.icns" "$WORK/netpoke.iconset"

say "Program"
for arch in arm64 x86_64; do
  xcrun --sdk macosx swiftc -swift-version 5 -parse-as-library -O -target "$arch-apple-macos12.0" \
    -framework AppKit -framework WebKit -o "$WORK/Netpoke-$arch" "$HERE/Netpoke.swift"
done
lipo -create -output "$APP/Contents/MacOS/Netpoke" "$WORK/Netpoke-arm64" "$WORK/Netpoke-x86_64"
chmod 755 "$APP/Contents/MacOS/Netpoke"
sed "s/@VERSION@/$VER/g" "$HERE/Info.plist" > "$APP/Contents/Info.plist"
plutil -lint -s "$APP/Contents/Info.plist"
printf 'APPL????' > "$APP/Contents/PkgInfo"

# ---------------------------------------------------------------- signature: inside out
say "Signature"
xattr -cr "$APP"
find "$RES"/python-*/lib -type f \( -name '*.so' -o -name '*.dylib' \) -print0 |
  xargs -0 codesign --force --sign - --timestamp=none
for arch in arm64 x86_64; do
  codesign --force --sign - --timestamp=none --identifier io.github.quadius.netpoke.python \
    "$RES/python-$arch/bin/$PYLIB"
done
codesign --force --sign - --timestamp=none "$APP"

# Starts, finds our code in the app, and has the parts we use. Before the check of the signature,
# which then also proves that running it wrote nothing into the app.
found="$("$NATIVE" -I -c 'import ctypes, json, ssl, urllib.request, netpoke.cli, netpoke.gui.server
import netpoke.gui.macshell
print(netpoke.__version__, netpoke.__file__)')"
case "$found" in
  "$VER "*"/Netpoke.app/Contents/Resources/app/netpoke/__init__.py") ;;
  *) echo "the app's Python found: $found (expected version $VER)" >&2; exit 1 ;;
esac
codesign --verify --deep --strict --verbose=2 "$APP"

# ---------------------------------------------------------------- the disk image
say "Disk image"
ln -s /Applications "$DMGROOT/Applications"
cat > "$DMGROOT/Open me first.txt" <<EOF2
Netpoke $VER for Mac (macOS 12 or later)

1. Drag Netpoke to the Applications folder.
2. Open Netpoke from Applications. macOS says it can't check the app. That is
   expected: Netpoke is free and not registered with Apple. Choose Done
   (not Move to Trash).
3. Open System Settings > Privacy & Security, scroll down to Security, and choose
   Open Anyway next to Netpoke. Confirm with your password.
   (On macOS 12: System Preferences > Security & Privacy > General.)

You do this once for each new version. Netpoke then shows its window, and an icon in
the menu bar.

To remove Netpoke: quit it from the menu bar icon, then open Terminal and run
   /Applications/Netpoke.app/Contents/Resources/netpoke uninstall
(this removes its sign-in entry), and drag Netpoke to the Trash.
EOF2
DMG="$OUT/Netpoke-$VER.dmg"
tries=0
until hdiutil create -quiet -volname "Netpoke $VER" -srcfolder "$DMGROOT" -fs HFS+ \
        -format UDZO -imagekey zlib-level=9 -ov "$DMG"; do
  tries=$((tries + 1))                  # "Resource busy": another program is looking at the new disk
  [ "$tries" -lt 5 ] || { echo "hdiutil could not make the disk image" >&2; exit 1; }
  sleep 5
done
hdiutil verify -quiet "$DMG"
ls -l "$DMG"
