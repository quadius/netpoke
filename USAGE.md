# netpoke — quick guide

`netpoke` runs a program so that sites blocked on your network work for it,
without turning on a VPN for the whole computer. Everything else on your
computer is untouched, and nothing changes after the program closes.

## Install (once)

```bash
./install.sh
```

This puts `netpoke` in `~/.local/bin` and adds **Sober (netpoke)** to your app
launcher. No root needed. Undo with `./install.sh --remove`.

## Everyday use

```bash
netpoke <any command> [its arguments]          # run anything through netpoke
netpoke <any command> [its arguments] --tor    # only if a site still fails: add a Tor exit
```

Examples:

```bash
netpoke sober                 # Roblox
netpoke steam                 # Steam client, store, downloads
netpoke firefox               # Krunker, and other blocked sites, detected automatically
netpoke curl https://krunker.io
```

| You want to… | Run |
|---|---|
| Play Roblox | `netpoke sober`, or pick **Sober (netpoke)** in your app launcher |
| Use Steam | `netpoke steam` |
| Browse blocked sites | close Firefox, then `netpoke firefox` |
| See how a site is handled | `netpoke check twitch.tv` |
| Check your setup | `netpoke doctor` |
| All commands | `netpoke help` |

The program runs as you (not root), with its own private network. Close it
normally (or Ctrl-C) and everything `netpoke` started stops with it.

### How a blocked site is reached (no Tor needed for most)

For each new site, `netpoke` tries every method **at the same time** and uses the
first one that works, usually in a third of a second:

1. **Direct**: the site works normally (then nothing is changed).
2. **Split**: the network blocks sites by inspecting the start of the encrypted
   connection. `netpoke` sends that first message in pieces the inspector does
   not reassemble. The site answers with its own real certificate, at full
   speed. This is what makes Steam, Krunker and Roblox work without Tor.
3. **Local relay**: a fallback for sites that refuse the split (Linux).
4. **Tor** (only with `--tor`): the last resort.

Every method that wins is also checked against the public certificate
authorities, so a network that answers with its own certificate is never chosen.

The answer is remembered **per network** (two Wi-Fi networks are kept
apart) for 7 days, and the sites you used before are re-tested in the
background when `netpoke` starts, so programs rarely wait at all.

Sites on your list are handled this way automatically. Sites not on the list
are checked once, and handled the same way if the network blocks them.

### Browsers

- **Close the browser first.** If Firefox is already open, `netpoke firefox`
  would only open a window in the running copy, which is not using netpoke, so
  `netpoke` refuses and tells you.
- The browser only needs the netpoke certificate for the local-relay fallback,
  which is rare now. If a site shows a certificate warning, run it once: You can also run
  `netpoke trust-browser firefox` (or `chromium`) yourself; undo with
  `netpoke untrust-browser firefox`. The certificate only works for the sites
  in `netpoke hosts`.

## Find out what the network does

```bash
netpoke diagnose example.com          # name lookup, connection, handshake, certificate, and why
netpoke diagnose example.com --json   # the same, for scripts
```

How to read the result: [docs/HOW-FILTERING-WORKS.md](docs/HOW-FILTERING-WORKS.md).

## Adding your own sites and apps

```bash
netpoke block example.com          # handle example.com and its subdomains
netpoke block example.com --tunnel # always send it through Tor (needs --tor)
netpoke unblock example.com
netpoke hosts                      # what is handled
netpoke exclude portal.example.edu # never touch this site (undo: --remove)

netpoke add-app myapp -- some-program --its-args
netpoke add-app myapp --tor -- some-program   # app that always uses Tor
netpoke desktop myapp              # add "Myapp (netpoke)" to the app launcher
netpoke apps
netpoke remove-app myapp
```

## How it works, briefly

- Each run gets a private network namespace (a separate network stack), so
  only that program's traffic is redirected. Its own HTTPS goes through a
  local proxy that picks the method per site (see above). Other programs are
  untouched.
- The split method changes only how the start of the connection is sent. The
  site's real certificate reaches your program, so nothing is trusted or
  intercepted, and transfer speed is the normal one (measured: the same as
  an unblocked connection).
- Game traffic (UDP) is never sent through the proxy or Tor.
- A split adds well under a tenth of a second to starting each new connection
  to such a site. Connections that are already open run at full speed, and
  stay open however long they sit idle.
- `netpoke --host-net <program>` (Linux) runs the program on the normal network
  instead of a private one; only its HTTPS goes through netpoke, through the
  `HTTPS_PROXY` variable. Use it to test whether a problem comes from the
  private network (for example game traffic after a Roblox server hop).
- After a Roblox run, netpoke says how many game servers you joined and
  whether any connection was lost. If one was, run once with
  `netpoke --debug-net sober`: the next lost connection is then reported as
  either "pasta dropped packets" (netpoke's private network is at fault) or
  "the server's packets stopped before reaching this PC" (the network or
  Roblox). Logs stay in `~/.local/state/netpoke/runs/`.
- Tor exits can see the traffic they carry, like any relay; HTTPS keeps the
  content encrypted end to end.

## On Windows

**Use the Netpoke app** (Start menu > Netpoke, after running the installer).

1. **Turn on the switch.** Every app and browser that follows the Windows proxy setting now
   goes through Netpoke. Sites that aren't blocked still connect directly.
2. Apps that were already open keep their old connections: Netpoke names them, restart them.
3. **Closing the window leaves Netpoke on**, as an icon by the clock. Right-click it to turn
   Netpoke off or quit; your previous proxy setting is then put back exactly.

**Exclusions** (below the switch) open without Netpoke: websites, or whole apps. Add what only
works on your local network, such as a campus or office site. Changes apply at once. Addresses
on the local network are always left alone, and so is any site Netpoke can't verify.

**Settings** has the theme, starting at sign-in, the Ubisoft fix, Microsoft Store apps (Windows
keeps them offline while a local proxy is on unless you allow it once) and a report to share.

**Developer mode** (in Settings) adds three tabs:

- **Apps**: run one app through Netpoke, with options, and see how it is really connecting.
- **Logs**: every connection and the method it took, live, with a filter.
- **Diagnose**: test how this network treats a site, and check this PC's setup.

The `netpoke` command does the same from a terminal, with a few differences (see README.md, "Windows"):
`netpoke roblox`, `netpoke steam`, `netpoke chrome`, `netpoke on` / `netpoke off`.
Settings are in `%APPDATA%\netpoke\config.json`, logs in
`%LOCALAPPDATA%\netpoke\runs`. The browser certificate commands and
`netpoke desktop` are Linux-only and not needed on Windows.

- **Steam is already open** (it starts with Windows by default): `netpoke --restart steam`
  asks it to exit, the same as Steam menu > Exit (it is never killed, so a download
  in progress is safe), waits up to a minute, then reopens it through netpoke.
- **Start Steam through netpoke at sign-in:** `netpoke autostart steam` replaces Steam's
  own "start with Windows" entry; `netpoke autostart --off` (or uninstalling netpoke)
  puts the original back. If Steam rewrites its entry, `netpoke doctor` says so.
- **Ubisoft Connect (and Trackmania, Assassin's Creed, ... through it):** some networks
  intercept Ubisoft's main connection (`dmx.upc.ubisoft.com`) and show their own certificate,
  which Ubisoft Connect rightly refuses ("Demux connection is not set up"). Turn on the relay
  for that one site, once:

      netpoke block dmx.upc.ubisoft.com --relay

  Windows asks whether to install a certificate called "netpoke relay CA (this PC only)": click
  Yes. Then start Ubisoft Connect through netpoke (`netpoke on`, or `netpoke steam` for a Ubisoft
  game on Steam). What this does: netpoke makes a certificate authority on your PC that can
  only vouch for the sites you list (X.509 name constraints, which Windows enforces), ends
  Ubisoft Connect's encrypted connection on your PC, and connects to Ubisoft's real server
  itself, checking Ubisoft's real certificate. netpoke can therefore read that one site's
  traffic on your PC; nothing is sent anywhere else. `netpoke relay` lists the relay sites;
  `netpoke relay --off` (or uninstalling netpoke) removes them and the certificate.
- **Bloxstrap / Fishstrap** are started with `-player`, so Roblox opens directly instead
  of their settings window. netpoke stays on while Roblox updates itself and restarts.

## On a Mac

macOS 12 or later, Apple silicon or Intel. Open `Netpoke-<version>.dmg`, drag **Netpoke** to
**Applications**, and open it from there (from the disk image it only asks to be moved).

**The first time**, macOS says it can't check the app, because it isn't signed or notarised by Apple.
Close that message, open **System Settings > Privacy & Security**, scroll down to the line about
Netpoke and click **Open Anyway** (macOS shows it for about an hour after you tried; on macOS 12 it is
in System Preferences > Security & Privacy > General). A new version may need this again.
Leave Gatekeeper itself on; it protects you from everything else. The Mac app is new and has been
tested on GitHub's Macs only.

1. **Turn on the switch.** Every app that follows the Mac's proxy setting now goes through Netpoke.
   It is set for each of your network services (Wi-Fi, Ethernet...), and exceptions you already
   had keep working.
2. Apps that were already open may keep their old connections: restart them.
3. **Closing the window leaves Netpoke on**, as a menu bar icon. Turn it off or quit from there;
   your previous setting, an automatic proxy script included, is then put back exactly.

If Netpoke is killed, a small second process puts the setting back within seconds. After a power
cut that happens when you next sign in; `netpoke off` does it by hand.

macOS lets only an administrator change the proxy setting. On an account that isn't one, or with
*Require an administrator password to access system-wide settings* on (Privacy & Security >
Advanced), macOS asks for an administrator's password when Netpoke turns on, and again when it turns
off. If you cancel the first, nothing changes. If you cancel the second, apps may stay offline until
you open Netpoke again and restore the setting.

**Exclusions**, **Settings** and **Developer mode** work as on Windows, above. What is different:
there is no Ubisoft fix and no Microsoft Store entry, apps are chosen as `.app`, and Safari is
recognised although a helper of macOS makes its connections.

The command line is inside the app:

```bash
/Applications/Netpoke.app/Contents/Resources/netpoke doctor
/Applications/Netpoke.app/Contents/Resources/netpoke diagnose example.com
/Applications/Netpoke.app/Contents/Resources/netpoke off        # undo a proxy setting left behind
```

Settings are in `~/Library/Application Support/Netpoke`, the logs of runs in `state/runs` in that
folder, and the app's own log in `~/Library/Logs/Netpoke`.

**To remove it:** quit Netpoke from the menu bar icon, run
`/Applications/Netpoke.app/Contents/Resources/netpoke uninstall` (it removes the sign-in entry), and
move Netpoke to the Trash. Your settings stay in `~/Library/Application Support/Netpoke`, and logs in
`~/Library/Logs/Netpoke`, until you delete them.

## Files

On Linux (for Windows and Mac see above):

- Settings: `~/.config/netpoke/config.json`
- Logs of the last run: `~/.local/state/netpoke/last-run.log`
- Add `-v` to see the log live: `netpoke -v sober`

## When something goes wrong

`netpoke report` writes one zip with the recent logs, the settings and the apps' own logs
(Steam, Roblox, Bloxstrap, Ubisoft Connect, Sober). Your user name, SteamID, e-mail
addresses and login tokens are removed; netpoke never sends it anywhere. Look through it,
then share it with whoever helps you. On Windows it also lists programs that connected to
the web around netpoke.

| Message | Meaning |
|---|---|
| `could not reach: <site>` | Use `netpoke --tor ...`, or `netpoke block <site> --tunnel` |
| `missing required tools` | `netpoke doctor` shows what to install (Linux) |
| `the local certificate authority was renewed` | You added a site; re-run `netpoke trust-browser ...` if you use a browser |
| `Tor did not finish connecting` | Your network may block Tor at that moment; try again |
| `could not reach: <site>` | Try `netpoke --tor <program>` for that program; some sites refuse every method except Tor |
| `... is already open outside netpoke` | Close that program completely, then run the command again (Steam on Windows: `netpoke --restart steam`) |
| A site loads through `--tor` but shows "access denied" or a captcha | That site refuses Tor itself (seen with Epic Games and minecraft.net); `netpoke` cannot fix that |
| `the app rejected the netpoke certificate` | Run `netpoke trust-browser firefox` (or `chromium`) once |

Bypassing a network's filtering may break its acceptable-use policy. That is
your call.
