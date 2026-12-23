---
name: release
description: Release a new version of Mouse Plus. Bumps the version, finishes the changelog, runs the tests, builds MousePlus.exe, pushes main and publishes the GitHub release with the gh CLI. Use when the user asks to release, publish or ship a new version of Mouse Plus, with or without a version number.
---

# Release Mouse Plus

A release is one commit on `main` named `release: X.Y.Z`, a tag `vX.Y.Z` on that commit, and a GitHub release that carries `MousePlus.exe`.

The user asking for a release covers the release commit, pushing `main`, the tag and the GitHub release. It covers nothing else: no force push, no deleting branches, no quitting the user's running app.

Commands below are PowerShell, run from the repository root.

## What to decide first

- **Version.** Use the one the user gave. Otherwise read what is waiting in `CHANGELOG.md` and follow Semantic Versioning: an `Added` section means a minor bump, only `Changed` or `Fixed` tweaks mean a patch, a break or a rebrand means a major bump.
- **Nickname.** Every release title has a short nickname and one emoji. Use the user's if they gave one, otherwise pick one that names the headline change. Earlier ones: `Rebrand 🪄`, `Tiny Patch 📐`, `Scroll Sound 🔊`, `Real Wheel 🛞`.

Do not stop to ask about either. Say in the final report which ones you chose.

## Steps

### 1. Check where things stand

```powershell
git status -sb
git fetch origin --tags --prune
git log --oneline main..origin/main    # must be empty, or fast-forward main first
git describe --tags --abbrev=0         # the last release
gh auth status
```

- The work must be on `main` with a clean working tree. Uncommitted changes are the user's: stop and ask what to do with them.
- If the user wants a branch merged first, run the tests on it, then `git merge --ff-only <branch>` on `main`. If it cannot fast-forward, ask.
- The tag `vX.Y.Z` must not exist yet.

### 2. Changelog and version

In `CHANGELOG.md`:

- Rename `## [Unreleased]` to `## [X.Y.Z] - YYYY-MM-DD` with today's date. If there is no Unreleased section, write the section from the commits since the last tag, in the style of the sections above it: what changed for the person using the app, not how the code changed.
- Add the compare link at the top of the link list at the end of the file:
  `[X.Y.Z]: https://github.com/EnderDragonEP/MousePlus/compare/vPREVIOUS...vX.Y.Z`

In `mouseplus/__init__.py` set `__version__ = "X.Y.Z"`. Nothing else holds the version: `MousePlus.spec` and the About card read it from there.

Files are CRLF on disk. Keep the line endings as they are.

### 3. Tests

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests
```

Use the venv: the system Python has no PyQt6. Every test must pass. If one fails, run it again a few times to find out whether it is the change or the test. A test that fails only now and then does not block the release, but name it in the report. (At 2.2.0, `tests.test_sound.PlayerTest.test_volume_zero_plays_nothing` failed about once in ten runs, a race in the test itself.)

### 4. Commit

Commit only `CHANGELOG.md` and `mouseplus/__init__.py`, with the message `release: X.Y.Z` and the session's usual attribution line.

### 5. Build

First see whether Mouse Plus is running from `dist`, which locks the file the build writes:

```powershell
Get-Process MousePlus -ErrorAction SilentlyContinue | Select-Object Id, Path
```

If nothing runs from `dist\MousePlus.exe`:

```powershell
powershell -ExecutionPolicy Bypass -File build.ps1
```

If it does, leave the user's app running and build next to it instead. These are the steps of `build.ps1` with another output folder (use a temp folder outside the repository):

```powershell
$out = "<temp folder>\release-X.Y.Z"
.\.venv\Scripts\python.exe -m pip install --disable-pip-version-check -q -r requirements.txt pyinstaller
.\.venv\Scripts\python.exe -m mouseplus.icons build\app.ico
.\.venv\Scripts\python.exe -m PyInstaller --noconfirm --clean --distpath $out MousePlus.spec
```

`dist\MousePlus.exe` then stays the old version. Say so in the report.

### 6. Check the exe

```powershell
$exe = Get-Item "<folder>\MousePlus.exe"
$exe.VersionInfo.FileVersion                                   # X.Y.Z
"{0:N1} MB" -f ($exe.Length / 1MB)                              # about 24 MB
(Get-FileHash $exe -Algorithm MD5).Hash.ToLower()              # goes into the notes
.\.venv\Scripts\pyi-archive_viewer.exe -l $exe.FullName | Select-String 'libcrypto|libssl|qopensslbackend|qschannelbackend'
```

The last line must show `qschannelbackend.dll` and nothing else. OpenSSL files in the exe mean the build picked them up from `PATH` and the spec's drop list needs a look before releasing.

If the user's Mouse Plus is running, `& $exe.FullName --tray` hands over to it and exits with 0, which is enough to show that the exe starts. If none is running, start it only with `APPDATA` set to a scratch folder and `MOUSEPLUS_RUN_KEY` set to `Software\MousePlusTest\Run`, so the real settings and autostart entry stay untouched, and afterwards stop the process you started by its id.

### 7. Push and publish

Write the notes to a file in the temp folder, not in the repository. They are the body of the new changelog section, without its `## [X.Y.Z]` heading, then one more line:

```markdown
### Added

- ...

MD5: `<md5 of the exe, lowercase>`
```

Then:

```powershell
git push origin main
gh release create vX.Y.Z "<folder>\MousePlus.exe" `
  --target (git rev-parse HEAD) `
  --title "vX.Y.Z — Nickname 🙂" `
  --notes-file "<temp folder>\notes.md" `
  --latest
```

The title has an em dash between the version and the nickname. The asset is always named `MousePlus.exe`.

### 8. Verify

```powershell
gh release view vX.Y.Z --json name,tagName,isDraft,isPrerelease,assets,url
git rev-parse "vX.Y.Z^{commit}" HEAD origin/main                # three times the same commit
gh release download vX.Y.Z --pattern MousePlus.exe --dir "<temp folder>\check"
(Get-FileHash "<temp folder>\check\MousePlus.exe" -Algorithm MD5).Hash.ToLower()
git status -sb
```

The downloaded file's MD5 must equal the one in the notes, and `gh release list` must mark the new release as Latest.

### 9. Report

Tell the user:

- the release link, the version and the nickname you chose, and that the title can be renamed on the release page;
- where the exe was built, and that `dist\MousePlus.exe` is still the old build if it was locked;
- how far the exe was tested;
- any test that failed along the way;
- a merged feature branch that still exists, as an offer to delete it.

## If something goes wrong

- **The build or a check fails before the push:** nothing is public yet. Fix it, amend or add to the local release commit, and start again from step 3.
- **After the push, before the release:** fix forward with a new commit and release from that one. Do not rewrite `main`.
- **After the release is public:** do not replace the asset or move the tag on your own. Tell the user what is wrong and propose a patch release.
