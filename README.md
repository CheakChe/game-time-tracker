# Game Time Tracker

A desktop game launcher and real-gameplay time tracker for Windows 10/11 and macOS. Built with `pywebview`, it runs completely offline and stores your library, session history, and settings locally.

## Features

- **Real gameplay time tracking:** Breaks sessions down into active gameplay, menus, inventory, cutscenes, loading screens, pause, AFK, and unfocused time, with an activity calendar and detailed per-game and per-period analytics.
- **Visual session track editor and session management:** Edit completed sessions on an interactive timeline (zoom, drag segment boundaries, split, delete, and insert segments, Undo with `Ctrl+Z`), as well as delete or merge sessions.
- **Library and store scanners:** Automatically discovers installed games from Steam, Epic Games, GOG Galaxy, Xbox, Ubisoft Connect, EA App, itch.io, Minecraft Launcher, Horizon Launcher, and emulators; supports manual additions, merging duplicate or demo entries, favorites, hiding games, and custom covers and icons.
- **Game launching and OS integration:** Launches games via store URIs or local executables (including Windows UAC elevation prompts when administrator privileges are required), with login autostart and system tray (Windows) or menu bar (macOS) integration.
- **Backups and security:** Full `.zip` backups and portable settings export/import, secret storage via Windows DPAPI or Apple Keychain, and a strict UI Content Security Policy (CSP).

## Windows vs. macOS

| Capability | Windows 10/11 | macOS |
| --- | --- | --- |
| Live tracking | Screen capture (`dxcam`, OpenCV) + WinRT OCR and all gameplay states | No screen capture or OCR: foreground window is tracked as `GAMEPLAY`, idle (keyboard/mouse/gamepad) as `AFK`, and running unfocused process as `UNFOCUSED` |
| System integration | System tray and autostart | Menu bar item and Login Item |
| Secret storage | Windows DPAPI | Apple Keychain |
| Data directory (release build) | Folder next to `GameTimeTracker.exe` (portable) | `~/Library/Application Support/GameTimeTracker` |

## Installing a Release

Download the archive or disk image from the [Releases](https://www.google.com/search?q=https%3A%2F%2Fgithub.com%2FCheakChe%2Fgame-time-tracker%2Freleases) page:

- **Windows:** Extract `GameTimeTracker-vX.Y.Z-win64-portable.zip` to any folder and run `GameTimeTracker.exe`. All user data (`games/`, `logs/`, `app_config.json`) is stored alongside the executable.
- **macOS:** Open `GameTimeTracker-vX.Y.Z-macos-x86_64.dmg` and drag `GameTimeTracker.app` to `/Applications`. The release build targets `x86_64` and runs on Apple Silicon via Rosetta. Because the app is not signed with an Apple Developer certificate or notarized, right-click the app and select **Open** on first launch.

## Running from Source

Requires Python 3.10+.

```bash
python -m pip install -e .
python launcher.pyw
```

Run the headless self-check without opening a window (verifies paths, local HTTP server, CSP headers, and core runtime dependencies):

```bash
python launcher.pyw --self-check
```

## Building Releases

The `--version` flag verifies that the given tag matches both `pyproject.toml` and `src/launcher/runtime.py` (`APP_VERSION`), which must stay in sync. If omitted, the version is read from those files automatically. Use `--skip-self-check` to skip the post-build smoke test, or `--check-version-only` to validate versions without building.

### Portable Windows Build (`.zip`)

Run on Windows from the repository root:

```bash
python -m pip install -r requirements-build.txt
python packaging/build_release.py --version vX.Y.Z
```

Outputs:

- `dist/GameTimeTracker-vX.Y.Z-win64-portable.zip`
- `dist/SHA256SUMS.txt`
- `dist/GameTimeTracker/`

### macOS DMG Build (`.dmg`)

Must be built on macOS. Requires Python 3.10+ and the built-in macOS tools `sips`, `iconutil`, and `hdiutil`. From the repository root, in an environment with the project dependencies installed:

```bash
python -m pip install -r requirements-build-macos.txt
python packaging/build_macos_dmg.py --version vX.Y.Z
```

Outputs:

- `dist/GameTimeTracker-vX.Y.Z-macos-<arch>.dmg`
- `dist/SHA256SUMS-macos.txt`
- `dist/GameTimeTracker.app`

Re-running overwrites an existing image with the same name. Local builds target the host machine's architecture, while the `build-macos` release workflow runs on `macos-15-intel` and publishes `x86_64`. OpenCV and `dxcam` are excluded from the macOS build.

## Development and Checks

Install development tools:

```bash
python -m pip install -e ".[dev]"
```

Run the full verification suite (matching CI):

```bash
# Python test suite with strict syntax warnings
python -W error::SyntaxWarning -m unittest discover -s tests -v

# Python linter
ruff check src tests launcher.pyw packaging

# Frontend ES module syntax check (requires Node.js)
for f in src/ui/js/*.js; do node --input-type=module --check < "$f"; done
```