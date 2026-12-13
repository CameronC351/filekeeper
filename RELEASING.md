# Publishing an update

Everyone's copy of FileKeeper checks this project's **Releases** page (once a day, or when they press
*Check now*). Publishing a new version is all it takes; each person then chooses when to install it
(or has chosen to let it install by itself).

## The short way

Make your changes, commit them, then:

```bash
python packaging/release.py 1.4.1
```

It runs the tests, sets the version, tags it `v1.4.1` and pushes. GitHub then builds the installers for
Windows, Mac and Linux (about 15 minutes) and publishes them, with checksums, as a Release.
Or just ask Claude: "release 1.4.1".

* **Versions** go up: `1.4.1` → `1.4.2` → `1.5.0`. A version that isn't newer than what people have is ignored.
* **Beta first?** `python packaging/release.py 1.5.0-beta1`. Only people who picked *Also try beta versions*
  in Settings → Updates (you, for example) are offered it. Release `1.5.0` later for everyone.
* **Pull a bad release:** on GitHub, open Releases, edit the bad one and tick *Set as a pre-release* (or delete it).
  People who haven't installed it yet stop being offered it. Then publish a fixed, higher version.

## What people see

| Setting (Settings → Updates) | Behaviour |
|---|---|
| *Tell me, and I'll choose* (default) | A banner: **Update now**, **Later**, or **Skip this version**. A notification also appears once per version when the window is closed. |
| *Update automatically* | Background runs download, check and install it when the FileKeeper window isn't open. |
| *Never check* | No update checks at all. |

Command line: `filekeeper update` (add `--check` to only look, `-y` to skip the question).

## Safety

* Only GitHub's own addresses are contacted. Nothing is installed unless its SHA-256 matches the
  `SHA256SUMS.txt` published in the same release, and only newer versions are accepted.
* The builds aren't code-signed, so Windows/macOS permission prompts can show again after an update
  (for example Full Disk Access on a Mac may need to be granted again). A signing certificate would fix that.
* Whoever can publish a release on this GitHub project can ship code to every user: keep the account's
  two-factor sign-in on.
