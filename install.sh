#!/usr/bin/env bash
# Installs the `netpoke` command for the current user. No root needed.
#   ./install.sh            install ~/.local/bin/netpoke and the Sober app-menu entry
#   ./install.sh --remove   remove them (your config and state are kept)
set -euo pipefail
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BIN="$HOME/.local/bin/netpoke"
APPS="${XDG_DATA_HOME:-$HOME/.local/share}/applications"

if [ "${1:-}" = "--remove" ]; then
  rm -f "$BIN" "$APPS"/netpoke-*.desktop
  echo "Removed $BIN and netpoke app-menu entries."
  echo "Config (~/.config/netpoke) and state (~/.local/state/netpoke) were kept."
  exit 0
fi

mkdir -p "$(dirname "$BIN")"
cat > "$BIN" <<WRAP
#!/bin/sh
# netpoke launcher (installed by $REPO/install.sh)
PYTHONPATH="$REPO" exec python3 -m netpoke.cli "\$@"
WRAP
chmod 755 "$BIN"
echo "Installed $BIN"

"$BIN" doctor || true
if flatpak info org.vinegarhq.Sober >/dev/null 2>&1; then
  "$BIN" desktop sober
fi
case ":$PATH:" in *":$HOME/.local/bin:"*) ;; *)
  echo "Note: $HOME/.local/bin is not on your PATH. In fish: fish_add_path ~/.local/bin" ;;
esac
echo
echo "Try:  netpoke help"
