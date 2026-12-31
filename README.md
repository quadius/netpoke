# netpoke

**Find out how a network restricts traffic, and what still gets through.**

When a site doesn't open on a managed network, the browser says "connection reset" and nothing
more. netpoke takes the connection apart step by step and names the cause: DNS blocking, a blocked
address, filtering by site name (SNI), or a replaced certificate.

```console
$ netpoke diagnose blocked.example
  ok   Name lookup                        blocked.example is at 203.0.113.7.
  ok   Connection                         The server accepts connections (12 ms).
   x   Handshake with the real name       Cut off right after the name was sent.
  ok   Handshake with an unrelated name   The same server answers, so only the name makes the difference.
  ok   Handshake with the name split up   Works: first 8 bytes sent one by one, sent byte by byte.

blocked.example: Blocked by name (SNI filtering)
```

It can also apply what it finds: a local proxy picks, for each site, the first connection method
that reaches the real server, for one program or a whole computer. There is no VPN and no remote server.

Python standard library only. Linux, Windows and macOS. [How filtering works, and how to tell the kinds
apart](docs/HOW-FILTERING-WORKS.md) explains the ideas.

## How it works

```
 app ──► local proxy ──┬─ direct ────────────┐
                       ├─ split ClientHello ─┤  all tried together; the first one that gets the
                       │  (5 variants)       │  site's REAL certificate wins, and is remembered
                       │                     │  for this network
                       ├─ local relay        ┘  (only sites you choose)
                       └─ Tor                   (only if you ask)
```

- **Evidence before action.** Every method is checked against the public certificate authorities.
  A forged certificate counts as a failure, never as success.
- **The app's encryption is not opened.** Direct and split connections pass through unchanged:
  the app sees the site's own certificate. The optional relay is the exception; it is limited by
  X.509 name constraints to the sites you list and says so before it is set up.
- **Smallest possible footprint.** Linux: one program in a rootless network namespace (`pasta`,
  `nftables`). Windows and macOS: a proxy on 127.0.0.1, with the previous proxy setting restored
  exactly, even after a crash or reboot. No driver or extension, nothing that runs as administrator.
- **It steps aside.** Local addresses, sites and apps you exclude, and sites it can't verify get
  their normal connection.

## The Windows app

One switch, and a list of what to leave alone. Developer mode adds per-app sessions, a live log of
every connection and the method it took, and the diagnosis above.

<img src="docs/images/diagnose.png" width="620" alt="Developer mode, Diagnose: each step of a connection to example.com with its result"> <img src="docs/images/home.png" width="290" alt="The app: one switch and the exclusions">

Download `Netpoke-Setup-<version>.exe` from **Releases**. It isn't code-signed, so SmartScreen warns
first (More info > Run anyway). Python is included. `netpoke-windows.zip` is the portable version.

## The Mac app

The same app for macOS 12 and later, on Apple silicon and Intel: a menu bar icon, one window, the
same exclusions and diagnosis. The switch uses the Mac's proxy setting.

<img src="docs/images/mac.png" width="290" alt="The Mac app: one switch and the exclusions">

1. Download `Netpoke-<version>.dmg` from **Releases**, open it and drag Netpoke to Applications.
2. Open it once. macOS says it can't check the app; close that message.
3. **System Settings > Privacy & Security**, scroll down, **Open Anyway**.

Step 3 is needed because the app is **not signed or notarised by Apple**: Apple hasn't looked at it,
and nobody but this repository vouches for it. `SHA256SUMS.txt` shows whether your download is the
file that was built and tested here. So far the Mac app has been **tested on GitHub's Macs only**,
not on a restricted network or in daily use.

## Linux

```bash
python3 netpoke-linux.pyz install     # from Releases, or ./install.sh in a clone
netpoke doctor                        # what is missing, and the command to install it
netpoke diagnose example.com
netpoke firefox                       # run one program through it
```

Needs Python 3.10+, `passt`, `nftables`, `util-linux`, `openssl` and unprivileged user namespaces.
Ubuntu 24.04+ restricts those through AppArmor; `netpoke doctor` shows the setting. Snap apps can't
run inside it.

## Inside

| Part | What is interesting there |
|---|---|
| [`diagnose.py`](netpoke/diagnose.py) | Controlled comparisons that separate the causes; the conclusion is a pure, tested function |
| [`probe.py`](netpoke/probe.py), [`race.py`](netpoke/race.py) | Splitting a ClientHello at TCP or TLS level, HelloRetryRequest, racing verified handshakes |
| [`x509lite.py`](netpoke/x509lite.py) | A small DER/X.509 encoder: name-constrained CA and leaf certificates without dependencies |
| [`winlaunch.py`](netpoke/winlaunch.py), [`wintcp.py`](netpoke/wintcp.py) | Win32 through `ctypes`: proxy setting with crash recovery, mapping a socket to its process |
| [`macproc.py`](netpoke/macproc.py), [`macproxy.py`](netpoke/macproxy.py) | The same on macOS: `libproc` and `networksetup`, for every network service, without a helper |
| [`gui/`](netpoke/gui) | A local web UI behind a token, Host check and strict CSP; tray icon without a toolkit; on a Mac a small [Swift shell](release/mac/Netpoke.swift) |

Tests run on every push, on Linux and on real Windows and Mac machines: unit tests, a simulated name
filter in front of a real site with real browsers, the Windows installer from install to uninstall,
and the Mac app from its disk image. A new version is released only if they pass.

```bash
python3 -m pytest tests                       # no network needed
NETPOKE_INTEGRATION=1 python3 -m pytest tests # live tests too (pasta, nft, network)
```

## Limits

- Programs that ignore every proxy setting can't be followed on Windows and macOS. netpoke lists them.
- On a Mac, an account that isn't an administrator is asked for an administrator's password when the switch is used.
- UDP (games, QUIC) is not touched.
- A filter that reassembles the whole handshake, or blocks by address, is recognised, but splitting
  doesn't get past it.

## Docs

[Usage](USAGE.md) · [How filtering works](docs/HOW-FILTERING-WORKS.md) ·
[Engine reference](netpoke/README.md) · [Desktop app](docs/DESKTOP-APP.md) ·
[Client coverage](netpoke/COVERAGE.md) · [Releasing](docs/RELEASING.md)

## Responsible use

Use it on networks you run or may test, or for your own connections where the rules allow it.
Going around a network's filtering can break its acceptable-use policy; diagnosing doesn't change
anything. MIT licensed.
