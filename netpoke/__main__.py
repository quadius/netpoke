"""Entry point for `python -m netpoke` and for the one-file bundles (.pyz on Linux)."""
import sys

if len(sys.argv) > 1 and sys.argv[1] in ("install", "uninstall") and sys.platform == "darwin":
    from netpoke import maclaunch
    if sys.argv[1] == "uninstall":
        sys.exit(maclaunch.uninstall())
    sys.exit("netpoke: to install Netpoke, open its .dmg file and drag Netpoke to Applications.")
if len(sys.argv) > 1 and sys.argv[1] in ("install", "uninstall") and sys.platform != "win32":
    from netpoke import selfinstall
    sys.exit(selfinstall.main(sys.argv[1:]))
if len(sys.argv) > 1 and sys.argv[1] in ("install", "uninstall", "register", "unregister") \
        and sys.platform == "win32":
    from netpoke import winsetup
    sys.exit(winsetup.main(sys.argv[1:]))

from netpoke.cli import main

sys.exit(main())
