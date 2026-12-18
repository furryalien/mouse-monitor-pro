# Mouse Monitor Pro v3.1.2

A high-performance hardware monitoring utility for mouse diagnostics, performance tracking, and hardware fault detection. This tool provides real-time overlays for polling rate, acceleration, and physical button health.

## Privacy on a work or shared PC

**Start** monitors mouse activity across applications on your interactive desktop;
**Stop** or **Exit** ends capture. Stop before handing a shared login to anyone
else. Hiding overlay fields does not change what an enabled export contains.
With the defaults, you can use the live graphs and tray Hz without saving a CSV,
heatmap, summary, or diagnostic log. Choose CSV, heatmap, and summary **before**
starting a session. Stall recording can be switched on or off while monitoring.

| Export | What it records | Location under `%LOCALAPPDATA%\MouseMonitorPro` |
|--------|-----------------|-----------------------------------------------|
| CSV | Timestamps, exact desktop coordinates, button/wheel events and rates | `logs\` |
| Heatmap | Movement density across monitors, not a screenshot | `heatmaps\` |
| Summary | Session time, activity counts, pointing-device details and pointer settings | `logs\` |
| Suspected stalls | UTC time, input timing, and system/process resource samples near the incident | `stalls\` |
| ETW wait stacks (separate opt-in) | System-wide scheduling/wakeup stacks, DPC/ISR, disk I/O with filenames, hard faults and identity rundown | Companion `.etl` in `stalls\` |

Each export is off by default. Exports stay on disk until you delete them.
The app no longer tries the EXE folder or current directory if saving fails.
It checks the Windows Local AppData known folder and requires a fixed drive.
It refuses redirected export directories and known OneDrive roots; keep the
Windows profile private. It does not relocate or delete older versions' files.
Check the old EXE/script folder (and synced copies) if you previously ran v3.1.
The app does not install a driver. Normal monitoring does not require administrator
privileges; optional system ETW tracing requires elevation and the Windows system
profiling privilege.

### Record a suspected input stall

Check **Save stalls + process usage (.json)** before **Start** or at any time while
monitoring. Switching it on starts detection and process sampling from that point,
not retroactively. Uncheck it to stop sampling and finish any pending snapshot
without stopping the Hz monitor. The default threshold is **100 ms**; choose
50–250 ms at any time to change the threshold for new incidents. Use **Open stall snapshots**
to review previous incidents. No file is created for an uneventful session.

- **Delayed input:** a non-injected mouse movement, click, or wheel event reached the
  Windows hook at least the threshold after the event's Windows timestamp. This is
  an approximate delivery delay, not the latency of the app under the cursor.
- **Interrupted motion:** after sustained movement, a gap of up to 500 ms exceeds
  the selected threshold and is at least four times the usual interval. The cursor
  must jump forward by a distance consistent with continued movement, then keep
  moving in that direction. Simply stopping the mouse, starting again normally,
  or seeing Hz fall to zero does not trigger a snapshot.

Each JSON groups triggers within 250 ms and retains up to **30 seconds before
and 5 seconds after** the trigger in 50 ms buckets: event counts, maximum Windows
delivery delay, maximum wait in this monitor's queue, and the session's dropped-event
count. Missing event bins do not mean zero input latency or prove an input interruption.
The export worker waits for the post-window without blocking input or the UI;
stopping capture saves available history immediately and marks incomplete windows.
Threshold/coverage changes freeze incidents still being grouped at that boundary;
changes during an already queued post-window are recorded as coverage boundaries.
Completion requires the
UI to have processed input through the post-window, not just elapsed wall time;
an unresponsive UI or an export retention gap is reported as incomplete.
Snapshots are compact JSON with a 2 MiB limit, compatible with the standalone viewer.
Snapshots contain **no screenshot, absolute coordinates, window titles, or typed
text**. A one-second cooldown and 100-snapshot session limit bound recording.
Detection skips unavailable input coverage. A rendering-only freeze can go unseen;
a snapshot records evidence of a possible hitch, not proof of a visible freeze.

The JSON's **`performance.samples`** contains all retained samples in the incident
window, plus the first available rate interval spanning its end. Sampling runs
roughly once per second, off the input and UI threads, only while stall recording is enabled.
`offset_from_stall_ms` locates each sample relative to the event; `interval_ms` is
the averaging window for PDH rates, **not per-process disk rates**. These averages can dilute a short spike and do
not establish which process caused a stall.

- `system`: total and per-logical-processor CPU utilization (bounded to 256 cores),
  used/available physical memory, committed memory and its limit, page-in read
  operations and pages per second, physical-disk throughput, average read/write
  latency and average disk queue length. Page-in operations are not a count of
  hard faults. Unavailable counters stay `null`; latency alone does not identify a culprit.
- `processes`: process name and PID, CPU percentage of the whole machine,
  resident memory (`working_set_bytes`), and read/write rates. `top_pids` ranks
  the five busiest processes by each metric, not just by CPU. No command
  lines, user names or executable paths are saved.
- `io_*_Bps` is general process I/O and can include network or device traffic.
  `disk_*_Bps` uses the separate Windows process disk-usage report. To limit
  overhead, disk rates are measured for the top CPU, memory and I/O
  candidates; `sampled_disk_Bps` ranks only that measured subset. A new or
  inaccessible process may have `null` rates. Missing data is not zero, and
  the original input incident is still saved if performance data is unavailable.
  Disk queries run no more than once every two seconds; intervening samples have
  `process_disk_status=skipped_cadence`, `null` rates and no disk ranking, not stale
  values or false idle readings. Each row retains its own `disk_interval_ms` and
  `disk_sample_perf_counter_s` (probe end); intervals over five seconds are rejected.
  The bounded process-diagnostic cache is pruned after each disk pass, not during
  skipped samples. Reuse is checked against exact native process creation time
  under an open process handle; objects are released before COM shutdown.

Samples also record sampler wall/CPU self-cost, PDH collection time, and disk
probe count/total/maximum time, so diagnostic overhead is visible in the capture.
These are collection costs, not continuous monitor CPU percentages.

New recordings always include the **monitor process**, even when it is outside
the top rankings. `monitor_threads` records its UI, hook, sampler and export
native thread IDs and CPU rates where available, including both whole-machine
and single-core percentages with their own sampling intervals.

**`monitor.health_samples`** retains UI timer lateness, elapsed wall time in the UI
callback, input queue depth and oldest-event age, input-coverage state and listener
liveness, sampled up to four times per second. Coverage changes are retained
instead of erasing the preceding history. These measurements distinguish monitor
backlog from an otherwise idle input stream, but do not replace a scheduling trace.
The existing `ui_work_ms` field is **wall time**, including time the callback could
not run; it must not be interpreted as CPU execution. `ui_cpu_ms` belongs to the same
maximum-wall callback, not an independently selected CPU maximum. Windows thread CPU
accounting can be coarse (about 15.6 ms); a zero value does not prove no CPU work.
Coverage intervals include detector/configuration resets as well as unavailable
input; a boundary alone is not evidence that Windows or the device lost input.

**`event_timings`** correlates the strongest triggering event of each evidence
kind using an event ID, original Windows tick timestamp, hook receipt, enqueue and
dequeue monotonic timestamps. The `clock` object provides a UTC/monotonic anchor
and its measurement uncertainty. Windows tick timestamps wrap; they are not UTC.
These records do not contain coordinates, button names or typed input.
An additional capture-time anchor, native QPC frequency and trigger ticks support
raw ETL alignment. `utc_anchor_difference_ms` exposes UTC drift from the initial
anchor; viewer drift warnings account for both anchors' bracket uncertainty.
`capture_anchor.source` distinguishes `etw_preflush` from `export_fallback`
(JSON-write time when no pre-flush anchor exists).
Original UTC event timestamps and filenames are never rewritten.

**`session_context`** records the app version and source/executable SHA-256,
Windows build, Python version/architecture, logical processor count and settings
at recording start (exports, display mode, skin, opacity and click-through).
It does not retain source paths, usernames, window contents or command lines.
ETW wait stacks supplement these measurements when separately enabled, along with
bounded post-detection Python frames. Verbose input/GPU tracing still requires
targeted follow-up investigations.

### Optional ETW wait-stack flight recorder

Select **ETW wait stacks with stalls (admin; system-wide)** **before** enabling stall
recording, then enable **Save stalls + process usage (.json)** and start monitoring.
Choose an ETW storage sub-option: **Automatic rotation (1 GiB; default)** or
**Preserve all (stop ETW exports at disk safety floor)**. These controls are
locked until stall recording stops. ETW itself is off by default,
does not auto-elevate, and does nothing without stall recording. When needed, launch
the app explicitly as administrator; the usual `run_as_user.ps1` launcher deliberately
runs it unelevated. Failure to acquire ETW permissions or an available system-logger
slot is shown in the panel and in each incident's `etw` object; JSON sampling continues.

The `wait-stacks-v3` profile uses a **128 MiB circular memory ring** (2048 ×
64 KiB buffers, subject to Windows' buffer adjustments), with no continuous disk
logging, polling consumer or sampled CPU profiling:

- Process/thread lifetime and image loads provide PID/TID/module identity.
- Context switches and ready-thread events distinguish running, waiting and
  runnable-but-not-scheduled monitor threads in WPA's **CPU Usage (Precise)** view.
  Stack walks on **CSwitch (36)** show resumed continuations, not the outgoing
  blocking call. **ReadyThread (50)** stacks show waking context, not proven
  resource ownership. They are system-wide, not PID-filtered.
- DPC and ISR events expose interrupt/driver execution that one-second averages miss.
- Disk I/O initiation/completion, disk filename mappings and hard faults help
  correlate storage/paging waits and identify the affected file.
- The primary ring is flushed **before** a session-scoped capture-state request.
  The subsequent rundown is saved separately as `stall_<UTC>.identity.etl` for
  process/thread/image/file identity and module resolution. A failed identity
  capture does not discard the primary ETL.

This supersedes `light-scheduling-v1`: a captured 1.422-second delivery stall had
long waits rather than long runnable delays, but no stacks to identify the wait,
and an unidentifiable slow disk read. **Stack walks add overhead and shorten the
history retained in a bounded ring.** The earlier v2 rundown-before-flush sequence
could overwrite incident history before saving it. V3 saves first and doubles the
ring, but does not guarantee a particular retained duration. Use this opt-in profile when investigating a repro, rather
than assuming it has the same cost as the older stack-free profile.

These signals do **not** establish a particular driver, device or process as the
cause on their own. Verbose HID/USB/Bluetooth, Win32k, GPU, registry, networking,
syscall tracing and full file-operation tracing remain disabled. If the
trace shows no scheduling/interrupt/storage explanation, reproduce with a
targeted WPR device/input or GPU profile rather than enabling everything continuously.

At first detection, a dedicated worker flushes the ring to `stall_<UTC>.etl`,
without waiting for 250 ms incident grouping, rundown, or the JSON post-window.
After the identity export, a separate worker waits until trigger +5 seconds and
flushes again to `stall_<UTC>.post.etl`. Subsequent primary captures do not queue
behind that wait. The primary is not delayed to gather post-history;
the separate files may overlap, and ring retention still depends on event volume.
JSON sampling collects its usual post-window. Overlapping incidents can
therefore include overlapping events. Stop/uncheck finishes queued captures before
releasing ETW; an uneventful session creates no ETL. Normal exit also releases the
session. The existing cooldown and 100-incident session limit apply to ETL snapshots
too. Each incident reserves three rings plus header allowances and 2 MiB for JSON
above a **512 MiB free-space safety floor** before exporting:

- **Automatic rotation (default):** evicts the oldest completed recorder-owned
  bundles when needed to fit the 1 GiB managed-bundle budget or disk safety floor.
  Maintenance prepares headroom before recording starts and after bundle
  completion, never hashing or evicting on the primary-flush path. If headroom
  is unavailable, an incident reports an explicit refusal instead of waiting
  for eviction while its ring history is overwritten.
  A bundle comprises JSON, primary/identity/post ETLs that were actually saved, and
  a `.capture.json` ownership receipt with member sizes and SHA-256 hashes.
  Rotation verifies hashes before deleting the listed files. It never deletes
  legacy files without receipts, unrelated files, changed/unverified bundles or
  pending captures. Unverified receipts can block exports rather than risk data.
- **Preserve all:** never rotates; exports continue while there is sufficient
  space to reserve another bundle above the safety floor.

The managed budget is not a quota on legacy/unrelated folder contents. These
still consume disk free space. On refusal, JSON and Raw Input continue with an
explicit ETW error. Failed/incomplete exports without a completed receipt remain
protected and may require manual cleanup; failed finalization is reported. The
lifetime bytes-written counter is diagnostic, not a reason to reject a later bundle.

After capture, a bounded offline reader checks **primary, identity and post**
ETLs separately. The identity ring can retain incident events missing from the
primary, as well as later rundown; bounds are never unioned into a continuous
history claim. Each `quality` includes per-CPU first/last switches, adjacent-TID
continuity checks, schema versions/lengths and ETL loss counters. The incident
interval includes the triggering event's dequeue and grouped evidence; post
bounds are checked through +5 seconds. Missing history remains explicit even
with zero reported losses. Bounds and continuity are not causal proof; idle
CPUs may not switch and some missing events cannot be detected this way.

The reader retains bounded raw CSwitch/ReadyThread records for up to 16 monitor
TIDs, correlating stacks by original event QPC and CPU. State/reason bytes remain
raw for schema-aware analysis. It caps records at 64 per TID, retaining at most
two events after the incident so later activity cannot displace the incident.
A recent stack index has 4096 entries; stacks already matched to retained monitor
events are preserved separately. Timestamp/CPU collisions with differing scheduler
records are marked ambiguous rather than assigned a wake context. Frames are capped
at 64 and output stacks at two per event. The JSON summary
is reduced if it exceeds 128 KiB per trace, with explicit truncation flags;
complete retained events remain in the ETL. Unknown schemas, pointer widths,
partial scans and absent stack matches are not success evidence.

Post-flush identities prefer supplied monitor TIDs before lifetime CPU ranking.
Thread-selected CPU sets and process/thread power-throttling masks supplement
priority and affinity; access/query failures are explicit. Empty selected CPU
sets inherit defaults, and CPU-set IDs are not processor indexes. These snapshots
do not reconstruct historical effective QoS or eligibility. ReadyThread stack
context selects a separate late identity/policy snapshot (up to six PIDs);
exited contexts may already be unavailable and exact lifetimes must be checked
before attributing reused IDs. The post-window worker is queued before live
identity probes, so those queries do not postpone its requested +5-second flush.

Every new incident has `capture_assessment`, visible in the viewer, listing
evidence gaps, candidate incident ETLs and follow-up analysis/capture. It never
declares a root cause. Matching symbols and hypothesis-specific Win32k/wait-owner,
scheduler-policy or device tracing may still be necessary; those broader
providers and dumps are **not** enabled automatically. Scanning is limited to
20 seconds/five million events **per trace** (up to three scans), with explicit
partial/error states and elapsed time. It runs after the traces are safe but can
contend for the Python GIL.

### Independent Raw Input context

Stall recording also starts a dedicated message-only-window Raw Input mouse
receiver, without requiring elevation. It records bounded 50 ms packet,
movement, button and wheel counts, per-session device pseudonyms, receipt bounds,
message ages, native receiver thread ID and retention/error metadata in
`raw_input`. No device paths, serial numbers, coordinates, button identities or
keyboard input are exported. The viewer displays this separately from hook/UI
timings; ordinary timing bins now separate movement, click and scroll events.
The export preserves the initial pre-stall snapshot when later collection would
evict it, replaces overlapping bins rather than adding them, and marks missing
coverage explicitly. Per-bin device detail retains the two busiest devices;
aggregate packet counts remain exact and omitted device packets are reported.
The receiver now runs for the recording session instead of automatically stopping
after five minutes. Its memory remains bounded to 40 seconds, 65,536 packets and
16 devices; coverage gaps and truncation remain explicit.

Raw Input is a second **user-mode receipt stream**, not a hardware timestamp or
HID/USB/Bluetooth trace. It shares this process and Python GIL with the hook and
can also be delayed. Compare per-device activity, message ages, hook delivery
and ETW scheduling together; neither an empty bin nor matching gaps alone
proves device failure. Registration failure leaves existing diagnostics enabled
and is explicit in the recorded status/error.

**ETL contains more information than JSON:** system-wide process/image events can
include executable paths, command lines, security identifiers and system configuration.
The new profile additionally retains disk filenames and native stack addresses.
It is not restricted to the monitor's process. Review traces before sharing them.
There is no keyboard, screenshot or network-payload provider in this profile.

After a successful ETW flush, the same background worker captures bounded identity
evidence for the monitor and up to five recent top-CPU candidates. `etw.identities`
retains process basenames, exact process/thread creation FILETIME ticks, lifetime
thread CPU and up to three parent levels, with lifetime checks against reused parent
PIDs. Changed thread owners, exited/inaccessible records and truncation are explicit.
At most 256 threads are probed per selected process; supplied monitor/recovery TIDs
take precedence over lifetime-CPU ranking in the 64-thread output, within a 128 KiB
identity budget. Ranking is not stall-time CPU.
The snapshot also records process priority class/default CPU set IDs and thread
relative priority/group affinity when accessible, with native errors otherwise.
These are post-flush observations, not the policy in force during the stall;
default CPU sets are not effective per-thread placement, and selected thread
CPU sets and QoS remain uncaptured.
No executable paths, command lines or arbitrary thread descriptions are read or saved
by this supplemental snapshot. It runs only after a saved ETL, not in the hook/UI
or the continuous sampling loop. This is post-flush evidence, not historical
rundown: validate creation times before associating IDs with retained ETW events.

Two bounded Python stack snapshots surround the post-window wait, retaining at
most 32 threads and 32 frames per thread (file basenames, function names and line
numbers only; no locals or source text). They can identify monitor-side work but
share the GIL and are taken after detection, not at the original physical delay.
The JSON and viewer expose missing/truncated trace coverage rather than certifying
that every incident has a conclusive root cause.

Open the ETL in **Windows Performance Analyzer**, using the JSON raw QPC trigger,
fresh pre-flush UTC/QPC anchor and monitor PID/native thread IDs to correlate the incident.
ETL header end times can disagree with retained event timestamps; use raw event QPC
rather than the header's wall-clock bounds when clocks disagree. The
offline HTML report and `--summary` show the companion filename and ETW status.
JSON metadata includes the profile, configured stack events, rundown status/error
and duration, allocated buffer size, snapshot/flush timing, file size and
session-total event/buffer loss counters. A stack-configuration failure releases
the owned session and is reported as a start failure, rather than silently saving
a stack-free trace. A rundown failure still saves the ring with
`status=saved_with_warnings` and an explicit error. The ETL is not trimmed to
the JSON's 30-second-before/5-second-after window or a coverage boundary.
Retention depends on event volume: a busy machine or a delayed export can overwrite
the trigger. Rundown improves identity coverage but cannot recover an already-exited
process or closed file whose events have aged out. Zero lost-event counters do not
prove complete history. Stack capture can be incomplete because of OS/unwinding
restrictions, and native symbols are needed to resolve addresses; Python frames
are not reconstructed by native ETW stacks. No registry/boot settings are changed.
No fixed duration or root cause is promised; use WPR or Python stack instrumentation
when richer/longer evidence is needed.

The recorder owns only **`MouseMonitorPro.StallTrace`** and never stops/reconfigures
WPR or a pre-existing session. A second instance reports a conflict. After a forced
process termination, Windows may retain this memory-only session until reboot.
If the owning app is no longer running, an administrator can inspect it with
`logman query MouseMonitorPro.StallTrace -ets` and release it with
`logman stop MouseMonitorPro.StallTrace -ets`.

The implementation uses the Windows
[buffering-mode system logger](https://learn.microsoft.com/en-us/windows/win32/etw/logging-mode-constants)
and [ControlTrace flush](https://learn.microsoft.com/en-us/windows/win32/api/evntrace/nf-evntrace-controltracew)
APIs, with [TraceSetInformation](https://learn.microsoft.com/en-us/windows/win32/api/evntrace/nf-evntrace-tracesetinformation)
for stack events and a [TRACEHANDLE-filtered capture-state request](https://learn.microsoft.com/en-us/windows/win32/api/evntprov/ns-evntprov-event_filter_descriptor)
for rundown. No additional package or WPR installation is required to record.

### View and triage a recording

From this checkout, run `py -3 stall_viewer.py "C:\path\to\stall_recording.json"`.
The standalone viewer uses only Python's standard library. It opens an offline
HTML report next to the JSON, without changing the original or starting the
monitor. The chart separates Windows delivery from the monitor's queue and
marks the trigger at 0 ms. The resource section shows each sample's offset,
averaging window, system counters and selected processes. High CPU is a lead,
not a root-cause verdict.

Both the report and `--summary` include **possible causes and next steps** for
CPU contention, memory pressure/paging, monitor queue backlog, Windows input
delivery, device/connection interruptions and storage activity. Each lead shows
its evidence and limits, with targeted WPR/WPA, Resource Monitor or device
comparison steps. These are heuristics, not confirmed diagnoses: CPU must average
at least 90% in an interval containing the trigger; memory needs at least 90%
used and at most 512 MiB available in a sample within two seconds. A 50 MiB/s
physical-disk activity floor filters incidental I/O, not slow-storage failures
or saturation. Missing samples prompt capture guidance instead of a guessed cause.

Use `--summary` for text-only triage without creating a file or `--no-open` to
generate a report without launching the browser. Reports contain process names
and PIDs, just like the source snapshot. Existing reports are never overwritten.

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
- The third side-panel chart shows the last 15 seconds of cursor Hz as bars.
  Each bar averages the live Hz readings in a 250 ms interval; blank means no
  reading, not zero Hz. With **Save stalls + process usage** enabled, red
  triangles and dashed lines mark suspected stalls at the trigger time. The
  legend shows the duration of the most recent marked stall in milliseconds.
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

To launch as a normal desktop user even from an administrator terminal, run
`.\run_as_user.ps1`. It uses the signed-in desktop's Explorer process to start
the GUI unelevated and returns immediately. On first run it creates `.venv`
using Windows x64 Python 3.12 (`py -3.12`) and installs the hash-checked runtime
requirements in a visible, unelevated setup window. Setup retries after a
failure and runs again if `requirements.txt` changes; simultaneous setup attempts
wait for each other. Setup errors stay visible until dismissed. Successful subsequent
launches do not run pip. An already prepared environment using another supported
Python version can also be used. It requires a running, non-elevated Explorer
desktop and does not change execution policy. If the terminal was opened with
another administrator account, the app runs as the desktop user, who must
have access to this checkout and its virtual environment.

To start the app automatically when Explorer processes your Startup folder at
sign-in, run `.\enable_autostart.ps1` once as your normal account. No administrator
rights are needed. It creates (or updates) **Mouse Monitor Pro.lnk** in your
per-user Startup folder, pointing to `run_as_user.ps1` in this checkout. Keep
the checkout in place; first-run setup also works at sign-in. Rerun the installer if you move
them. To disable autostart, open `shell:startup` in Explorer and delete that
shortcut. Restarting Explorer does not necessarily process Startup items again.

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
