# Mouse Monitor Pro v3.1.1

A high-performance hardware monitoring utility for mouse diagnostics, performance tracking, and hardware fault detection. This tool provides real-time overlays for polling rate, acceleration, and physical button health.

## Privacy on a work or shared PC

**Start** monitors mouse activity across applications on your interactive desktop;
**Stop** or **Exit** ends capture. Stop before handing a shared login to anyone
else. Hiding overlay fields does not change what an enabled export contains.
With the defaults, you can use the live graphs and tray Hz without saving a CSV,
heatmap, summary, or diagnostic log. Choose exports **before** starting a session:

| Export | What it records | Location under `%LOCALAPPDATA%\MouseMonitorPro` |
|--------|-----------------|-----------------------------------------------|
| CSV | Timestamps, exact desktop coordinates, button/wheel events and rates | `logs\` |
| Heatmap | Movement density across monitors, not a screenshot | `heatmaps\` |
| Summary | Session time, activity counts, pointing-device details and pointer settings | `logs\` |

Each export is off by default. Exports stay on disk until you delete them.
The app no longer tries the EXE folder or current directory if saving fails.
It checks the Windows Local AppData known folder and requires a fixed drive.
It refuses redirected export directories and known OneDrive roots; keep the
Windows profile private. It does not relocate or delete older versions' files.
Check the old EXE/script folder (and synced copies) if you previously ran v3.1.
The app does not install a driver or require administrator privileges.

## Features

- **Taskbar button (default):** press **Start**, then minimize the control panel.
  The button icon shows live Hz (or `--` when unavailable); its label shows the
  selected readouts when Windows taskbar labels are enabled. Drag the button
  toward the notification area to place it where you prefer. Windows controls
  its exact position; the app does not insert a toolbar beside the clock.
- Choose **Display location** in the panel or the tray icon's right-click menu to
  switch to a floating overlay without restarting monitoring.
- Optional floating overlay: coordinates, cursor-speed-change index, cursor event rate, CPS,
  button-fault counters. Position follows the cursor or pins to the top of the monitor
  the cursor is on (left / centre / right).
- Skin, transparency, click-through and overlay position all apply live, without
  restarting the session.
- Session logging to CSV and movement heatmaps across the full virtual desktop.
- Scroll wheel telemetry with an encoder-wear detector, which reports that it cannot
  count rather than counting wrong on a high-resolution wheel.
- A window that survives being resized: content lives in a fixed-width column pinned
  to the left edge, and the window will not shrink below its content.
- Live graphs of cursor event rate and dV, drawn on a plain Tk canvas with no plotting
  dependency. They appear in the free space on the right **only when there is room for
  them** — below that width there are no graphs and no reserved empty area — and a line
  in the panel says so, because the window opens at its minimum size.
- An optional plain-text session summary written on stop: totals, peak rates,
  fault episodes, wheel health, pointer settings, and the report-period estimate with
  its full harmonic ladder and the conditions it was measured under. It opens with the
  app, CSV and summary format versions so a file attached to a bug report identifies
  its own build, and it **checks itself for contradictions** — a peak rate of zero
  next to thousands of events, a file reported as disabled that exists on disk — and
  prints them at the end rather than presenting impossible numbers as fact.
- Tray icon showing the live event rate; minimise to tray.
- English and Russian interface.

## 🚀 Key Features (v3.1 Update)


- **Live graphs.** Cursor event rate and `dV` over time, drawn next to the panel. They
  appear when the window is wide enough for the axis and its labels to be readable, and
  there are none at all below that width — no empty reserved space. A line in the panel
  tells you they exist, because the window opens at its minimum size.
  - A **gap in the line means there was no reading**, not a reading of zero. Nothing is
    drawn for time when no session was running, and the line is never interpolated
    across a gap.
  - The graphs and the panel lines are fed from the same place, so they cannot drift
    apart. The `dV` graph is labelled "relative index (no units)" and carries no
    coloured zones — there is no good or bad value to shade.
- **The version is visible in the program.** The window title now reads
  `Mouse Monitor Pro v3.1`, and the tray tooltip carries it too. Previously the version
  appeared only in the session summary — that is, only in a file, only after you had
  run and stopped a session.
- **A report-period estimate.** When you move the mouse fast enough for long enough,
  the panel reports the measured interval between device reports and names the standard
  step it lands on (125 / 250 / 500 / 1000 / 2000 Hz). When the conditions are not met
  it says so instead of guessing — see *Refused to guess* below.
- **An opt-in session summary** written when you stop: totals, peak rates,
  fault episodes, wheel health, pointer settings, and the report-period estimate with
  the conditions it was measured under. It checks itself for contradictions and prints
  them rather than presenting impossible numbers as fact.
- **Scroll wheel telemetry** with an encoder-wear indicator, which reports that it
  cannot count rather than counting wrong on a high-resolution wheel.
- **The window survives being resized.** Content sits in a fixed-width column pinned to
  the left edge; the window will not shrink below its content, and there is no longer a
  hard-coded height ceiling.
- **Russian interface** alongside English, switchable while running.



<img width="688" height="1381" alt="ui-narrow" src="https://github.com/user-attachments/assets/e2b60194-5eb6-4430-a887-3764a02f2883" />

<img width="1522" height="1381" alt="ui-main" src="https://github.com/user-attachments/assets/2e5f5c68-45e6-415e-b380-f439627719b0" />


# Mouse Monitor Pro 🖱️ (v2.0)

A high-performance Windows utility designed for gamers, developers, and hardware enthusiasts to analyze mouse sensor behavior and cursor precision in real-time.

## Key Features
- **📊 Session Analytics & Logging**: Record all mouse telemetry (coordinates, acceleration, polling rate, clicks) into CSV files for post-session analysis.
- **⚡ Click Frequency (CPS)**: Real-time Clicks Per Second display on the HUD overlay.
- **🔥 Cursor Heatmap**: Saves a movement-density PNG on stop when enabled.
- **🎨 Advanced Overlay Styling**: 
  - **Transparency**: Adjustable alpha levels via slider.
  - **Click-through Mode**: HUD becomes non-interactive, allowing you to click on windows behind the overlay.
- **🧵 Thread-Safe & Low Latency**: Refactored queue-based architecture to ensure zero input lag and high stability even at 1000Hz+ polling rates.

![scr](https://github.com/user-attachments/assets/d7ccab12-0381-40c7-beaf-4eac62ae4977)

### Anti-cheat

The monitor uses a desktop-wide mouse hook. Stop it before running games or
other software that prohibits input hooks; do not bypass those controls.

### Antivirus

Older upstream v3.1 binaries are unsigned; these fixes do not apply to them.
Do not bypass SmartScreen or endpoint controls. Use an approved build.



## Technical Highlights
- **High-Precision Timing**: Uses `time.perf_counter()` for sub-millisecond accuracy in Hz and Acceleration calculation.
- **Hardware Detection**: Identifies mouse manufacturer and Windows sensitivity (DPI) settings.
- **Dynamic Tray Icon**: The current polling rate (Hz) is displayed directly on the system tray icon.
- **Visual Skins**: Multiple themes including Dark (Default), Cyberpunk, and Matrix.

## Installation & Usage
For an approved source checkout on Windows x64, use a clean virtual environment:

```powershell
py -3.12 -I -m venv .venv
.\.venv\Scripts\python -m pip install --require-hashes --only-binary=:all: -r requirements.txt
.\run_tracker.bat
```

The launcher starts the GUI independently of the terminal and returns the prompt.
The overlay is click-through by default; clicks go to the app underneath without
giving the overlay keyboard focus. To see startup errors, use
`.\run_tracker.bat --console` (this mode stays attached to the terminal).
Both modes use this checkout's virtual environment in Python isolated mode;
neither installs anything or falls back to a global interpreter. For the
hook-free regression tests, run `.\.venv\Scripts\python tests\run_all.py`.
Only use `--interactive` or the standalone hardware probes on a dedicated test
desktop: they can capture real input or move the pointer.

**Administrator terminals:** Windows may withhold mouse-hook events when the
foreground app has a higher integrity level than the monitor. In Follow cursor
mode the HUD still follows the system pointer on the same desktop, but displays
**Elevated: no Hz**. The tray shows `--` and the live graphs leave a gap. Cursor
positions sampled to move the HUD are not logged or counted as input. If the
foreground privilege level cannot be checked, the HUD says **Hz unavailable**.
Normal readings resume automatically when you return to an ordinary window.

For a local **unsigned** build, install `requirements-build.txt` in the clean
environment instead and run `.\.venv\Scripts\python -m PyInstaller MouseMonitorPro.spec`.
Runtime and build requirements include exact versions and wheel SHA-256 hashes.
When updating them, resolve the Windows transitive dependencies, review the new
wheels and hashes, and run the tests and packaging job before tagging.

### Signed releases from this fork

The [release workflow](.github/workflows/release.yml) builds the tagged source on a
GitHub-hosted Windows runner. A separate job signs the EXE, checks its publisher and
timestamp, attests the resulting ZIP and only then creates a release. PRs cannot
run the signing job. An unsigned intermediate Actions artifact is **not** a release.

Before the first release, protect the `v*` tag namespace and the `release` GitHub
environment (restrict deployment to release tags and require a reviewer). Configure
[Azure Artifact Signing with OIDC](https://github.com/Azure/artifact-signing-action/blob/main/docs/OIDC.md)
for that repository and environment, with signer access only to the intended
certificate profile. Set environment variables `AZURE_CLIENT_ID`, `AZURE_TENANT_ID`,
`AZURE_SUBSCRIPTION_ID`, `SIGNING_ENDPOINT`, `SIGNING_ACCOUNT`, `SIGNING_PROFILE`
and `SIGNING_SUBJECT` (the exact expected certificate subject). Never put signing
keys in the repo. Push a **new** reviewed version tag; do not replace old assets.

Before running a fork release, verify the ZIP against the expected workflow and
source tag (replace `vX.Y.Z` with the release you chose):

```powershell
gh attestation verify MouseMonitorPro.zip --repo furryalien/mouse-monitor-pro --signer-workflow furryalien/mouse-monitor-pro/.github/workflows/release.yml --source-ref refs/tags/vX.Y.Z
```

Only proceed if verification succeeds. Extract into a new folder, then run
`Get-AuthenticodeSignature .\MouseMonitorPro.exe | Format-List Status,SignerCertificate`
and confirm `Valid` and the expected publisher with your administrator.

## Requirements
- **OS**: Windows 10 / 11
- **Python (source)**: x64 CPython 3.11, 3.12 or 3.14 (wheel hashes provided).

## License
This project is open-source. Feel free to contribute or modify for personal use.
