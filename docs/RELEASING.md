# Releasing a new version

Every new version is published automatically as a **GitHub Release**: a page on GitHub
(the repository's **Releases** section) with the files people download. Nothing has to be
built or uploaded by hand.

## The short version

1. Change the version number in **two** places to the same value, for example `0.7.1`:
   - `pyproject.toml`: `version = "0.7.1"`
   - `netpoke/__init__.py`: `__version__ = "0.7.1"`
2. Commit and push to `main`.
3. Wait about half an hour. The release **v0.7.1** appears under **Releases**, with:
   - `Netpoke-Setup-0.7.1.exe`: the Windows installer (the file most people want)
   - `netpoke-windows.zip`: the portable Windows version
   - `Netpoke-0.7.1.dmg`: the Mac app (Apple silicon and Intel)
   - `netpoke-linux.pyz`: the Linux version
   - `SHA256SUMS.txt`: checksums, to check that a download is complete

A push that does not change the version publishes nothing new.

## What happens behind the scenes

GitHub runs three **workflows** (scripts in `.github/workflows/` that GitHub executes on its
own computers, called *runners*, every time you push):

1. **tests** (`test.yml`) runs the unit tests on Linux and Windows, builds the files,
   and tests the installer for real on a Windows machine: it installs it, starts apps through
   the Netpoke app, checks the Windows proxy setting is restored, upgrades and uninstalls.
   The files it built are kept for 14 days as *artifacts* of that run (short on purpose:
   a private repository gets 500 MB of free storage for them).
2. **mac** (`mac.yml`) is a part of **tests**: it builds the Mac app and its disk image, copies
   the app to Applications on a real Mac and uses it (`tests/mac_app.py`), then repeats the
   essentials on an Intel Mac. Pushing to a branch whose name starts with `mac-` runs **only**
   this one, which is quicker while working on the Mac app. macOS minutes count ten times in a
   private repository, so it is kept short. Screenshots are in the run's `mac-screenshots`.
3. **release** (`release.yml`) starts when **tests** finishes. It only continues if the tests
   passed, for a push to `main`, and if no release exists yet for the version in
   `pyproject.toml`. Then it downloads the artifacts of that exact tests run (so the
   published installer and disk image are the ones that were tested), writes the checksums and the release
   notes (install instructions plus the list of commits since the last release), and
   creates the release and its *tag* (`v0.7.1`, a name pinned to that commit).

If the tests fail, there is no release: fix the problem and push again. The tests also
check that the two version numbers match, so a forgotten one turns the push red at once.

A few rules the release workflow follows by itself:
- A release that was left half-finished (for example GitHub had an outage while uploading)
  is deleted and made again on the next run, instead of blocking that version.
- If two versions finish out of order, the older one is not marked **Latest**.

## Where to look

- **Actions** tab on GitHub: every run of both workflows, with logs. A red cross means a
  step failed; click it to see which one.
- **Releases** (right-hand side of the repository's main page, or `/releases`): the
  published versions. While the repository is private, only people you invite as
  collaborators can see it and download the files.

## By hand, if needed

- **Publish again** (for example after deleting a broken release): **Actions** > **release**
  > **Run workflow**. Leave the field empty to use the latest successful tests run on main,
  or paste the number from a tests run's address (`.../actions/runs/<number>`). This only
  works within 14 days of that run (its files are deleted after that); later, push again.
- **From a terminal** with the GitHub CLI (`gh`):

  ```bash
  gh release list                      # the releases
  gh run list -w tests -L 5            # recent test runs
  gh workflow run release              # publish by hand
  gh release delete v0.7.1 --cleanup-tag   # remove a release and its tag
  ```

- **Build the Mac app on your own Mac** (needs Xcode's command line tools): `bash release/mac/build-app.sh`
  writes `dist/Netpoke-<version>.dmg`. It can't be built on Linux or Windows.
- **Build the installer on your own Windows PC** (no GitHub needed): see
  [DESKTOP-APP.md](DESKTOP-APP.md), "Building a release".

## The Mac app and Apple

The app is only *ad-hoc signed*: that makes it run on Apple silicon, but it doesn't say who made it.
Notarising needs a paid Apple Developer account. Until then macOS stops the first start, and the
release notes explain **System Settings > Privacy & Security > Open Anyway**. Never tell people to
switch Gatekeeper off. With an account, `build-app.sh` would sign with the Developer ID and submit the
disk image to Apple, and that step would disappear.
