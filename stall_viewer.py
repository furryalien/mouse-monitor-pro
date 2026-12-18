"""Render a Mouse Monitor Pro stall snapshot locally, without running the monitor."""
import argparse
import json
import sys
import webbrowser
from datetime import datetime
from html import escape
from pathlib import Path
from string import Template


LIMIT = 2 * 1024 * 1024
MIB = 1024 ** 2
DISK_ACTIVITY_BPS = 50 * MIB


def number(value):
    if type(value) not in (float, int) or not -1e19 <= value <= 1e19:
        return None
    return value


def fmt(value, unit="", divisor=1, digits=1):
    n = number(value)
    if n is None:
        return "n/a"
    result = f"{n / divisor:,.{digits}f}"
    return (result.rstrip("0").rstrip(".") if digits else result) + unit


def text(value):
    return "".join(c if c.isprintable() else " " for c in str(value))[:256]


def rows(obj, key):
    values = obj.get(key, [])
    if not isinstance(values, list) or any(not isinstance(v, dict) for v in values):
        raise ValueError(f"{key} must be an array of objects")
    return values


def load(path):
    with path.open("rb") as src:
        raw = src.read(LIMIT + 1)
    if len(raw) > LIMIT:
        raise ValueError("Snapshot exceeds 2 MiB")
    data = json.loads(raw.decode("utf-8-sig"))
    if not isinstance(data, dict) or type(data.get("format")) is not int or data["format"] != 1:
        raise ValueError("Expected a Mouse Monitor Pro format 1 snapshot")
    if not isinstance(data.get("event_utc"), str):
        raise ValueError("Missing event_utc timestamp")
    if datetime.fromisoformat(data["event_utc"]).utcoffset() is None:
        raise ValueError("event_utc must include a timezone")
    if not rows(data, "evidence") or any(number(e.get("duration_ms")) is None or e["duration_ms"] < 0
                                          for e in data["evidence"]):
        raise ValueError("Missing or invalid stall duration in evidence")
    if number(data.get("threshold_ms")) is None or data["threshold_ms"] <= 0:
        raise ValueError("Invalid threshold_ms")
    bins = rows(data, "timing_bins")
    if bins and (not number(data.get("bin_width_ms")) or data["bin_width_ms"] <= 0 or
                 any(number(b.get("offset_ms")) is None for b in bins)):
        raise ValueError("Invalid timing bin width or offset")
    perf = data.get("performance", {})
    if not isinstance(perf, dict):
        raise ValueError("performance must be an object")
    for s in rows(perf, "samples"):
        if not isinstance(s.get("system", {}), dict) or number(s.get("offset_from_stall_ms")) is None:
            raise ValueError("Invalid performance sample")
        rows(s, "processes")
        rows(s, "monitor_threads")
        if not isinstance(s.get("system", {}).get("per_core_cpu_percent", {}), dict):
            raise ValueError("per_core_cpu_percent must be an object")
    for key in ("clock", "capture_window", "monitor", "session_context", "etw", "raw_input"):
        if not isinstance(data.get(key, {}), dict):
            raise ValueError(f"{key} must be an object")
    trace = data.get("etw", {})
    for key in ("quality", "identity_trace", "post_trace"):
        if not isinstance(trace.get(key, {}), dict):
            raise ValueError(f"{key} must be an object")
    for label, item in (("primary", trace), ("identity_trace", trace.get("identity_trace", {})),
                        ("post_trace", trace.get("post_trace", {}))):
        quality = item.get("quality", {})
        if not isinstance(quality, dict):
            raise ValueError(f"{label} quality must be an object")
        rows(quality, "per_cpu")
        scheduling = quality.get("scheduling", {})
        if not isinstance(scheduling, dict) or not isinstance(scheduling.get("continuity", {}), dict):
            raise ValueError("scheduling and continuity must be objects")
        rows(scheduling, "ready_stack_context_candidates")
        for thread in rows(scheduling, "monitored_threads"):
            for event in rows(thread, "events"):
                for stack in rows(event, "correlated_stacks"):
                    if not isinstance(stack.get("addresses", []), list):
                        raise ValueError("stack addresses must be a list")
    assessment = data.get("capture_assessment", {})
    if not isinstance(assessment, dict):
        raise ValueError("capture_assessment must be an object")
    for key in ("gaps", "next_steps", "incident_trace_candidates"):
        if not isinstance(assessment.get(key, []), list) or any(
                not isinstance(item, str) for item in assessment.get(key, [])):
            raise ValueError(f"capture_assessment {key} must contain strings")
    for sample in rows(trace, "python_stacks"):
        for thread in rows(sample, "threads"):
            rows(thread, "frames")
    raw_input = data.get("raw_input", {})
    rows(raw_input, "devices")
    rows(raw_input, "errors")
    if not isinstance(raw_input.get("limitations", []), list) or any(
            not isinstance(item, str) for item in raw_input.get("limitations", [])):
        raise ValueError("Raw Input limitations must be strings")
    merge = raw_input.get("merge", {})
    if not isinstance(merge, dict):
        raise ValueError("Raw Input merge must be an object")
    rows(merge, "gaps")
    for row in rows(raw_input, "bins"):
        if number(row.get("offset_ms")) is None:
            raise ValueError("Invalid Raw Input bin offset")
        devices = row.get("devices", {})
        if not isinstance(devices, dict) or any(not isinstance(value, dict) for value in devices.values()):
            raise ValueError("Raw Input bin devices must contain objects")
    for key in ("identities", "recovery_identities"):
        identities = trace.get(key, {})
        if not isinstance(identities, dict):
            raise ValueError(f"{key} must be an object")
        for process in rows(identities, "processes"):
            for item in [process, *rows(process, "threads")]:
                if not isinstance(item.get("scheduling", {}), dict):
                    raise ValueError("scheduling must be an object")
    if not isinstance(data.get("clock", {}).get("capture_anchor", {}), dict):
        raise ValueError("capture_anchor must be an object")
    monitor = data.get("monitor", {})
    rows(monitor, "health_samples")
    rows(monitor, "coverage_changes")
    rows(data, "event_timings")
    if not isinstance(monitor.get("thread_ids", {}), dict) or not isinstance(
            data.get("session_context", {}).get("settings", {}), dict):
        raise ValueError("Invalid monitor threads or session settings")
    return data


def signal(e):
    kind = e.get("kind")
    if kind == "delayed_windows_input":
        return f"Delayed Windows input ({text(e.get('input_type', 'unknown'))}): {fmt(e['duration_ms'], ' ms')}"
    if kind == "motion_gap_with_catch_up":
        return (f"Motion gap with catch-up: {fmt(e['duration_ms'], ' ms')}; baseline "
                f"{fmt(e.get('baseline_interval_ms'), ' ms')}, jump {fmt(e.get('catch_up_distance_px'), ' px')}")
    return f"{text(kind)}: {fmt(e['duration_ms'], ' ms')}"


def overlaps(s):
    end, width = s["offset_from_stall_ms"], number(s.get("interval_ms"))
    return width is not None and width > 0 and end - width <= 0 <= end


def trigger_bin(d):
    return next((b for b in d.get("timing_bins", [])
                 if b["offset_ms"] <= 0 < b["offset_ms"] + d["bin_width_ms"]), {})


def covering_cpu_sample(d):
    samples = [s for s in d.get("performance", {}).get("samples", []) if overlaps(s)
               and (cpu := number(s.get("system", {}).get("cpu_percent"))) is not None
               and 0 <= cpu <= 100]
    return min(samples, key=lambda s: abs(s["offset_from_stall_ms"]), default=None)


def investigation(d):
    """Return heuristic leads with their evidence limits and a discriminating next step."""
    ideas = []
    sample = covering_cpu_sample(d)
    cpu_pressure = sample is not None and sample["system"]["cpu_percent"] >= 90
    if cpu_pressure:
        ideas.append(("Possible CPU contention",
            f"System CPU averaged {fmt(sample['system']['cpu_percent'], '%')} over a "
            f"{fmt(sample['interval_ms'], ' ms')} interval containing the trigger; "
            "the interval may cover only part of the stall. "
            "This supports investigating scheduling pressure, not blaming the highest-CPU process.",
            "Compare the highest recorded CPU processes across multiple stalls. Capture Windows Performance "
            "Recorder (WPR) CPU usage and inspect execution, runnable delays and thread waits in Windows "
            "Performance Analyzer (WPA) at the saved UTC trigger time."))

    samples = d.get("performance", {}).get("samples", [])
    memory_samples = [s for s in samples if abs(s["offset_from_stall_ms"]) <= 2000
                      and (used := number(s.get("system", {}).get("memory_used_percent"))) is not None
                      and 0 <= used <= 100
                      and (available := number(s["system"].get("memory_available_bytes"))) is not None
                      and available >= 0]
    memory = min(memory_samples, key=lambda s: abs(s["offset_from_stall_ms"]), default=None)
    memory_pressure = (memory is not None and memory["system"]["memory_used_percent"] >= 90
                       and memory["system"]["memory_available_bytes"] <= 512 * MIB)
    if memory_pressure:
        ideas.append(("Possible memory pressure / paging",
            f"RAM was {fmt(memory['system']['memory_used_percent'], '%')} used with "
            f"{fmt(memory['system']['memory_available_bytes'], ' MiB', MIB)} available at "
            f"{fmt(memory['offset_from_stall_ms'], ' ms')} relative to the trigger. This is a nearby "
            "point measurement, not an average at the trigger; this alone does not establish paging or a leak.",
            "Inspect recorded committed memory and page-in counters where available, and check hard faults "
            "in Resource Monitor while reproducing. In a WPR/WPA trace, "
            "correlate hard faults and storage latency with the stall. Compare working sets over time; "
            "the largest recorded working set alone does not identify a leak or culprit."))

    wait = number(trigger_bin(d).get("max_monitor_queue_ms"))
    if wait is not None and wait >= d["threshold_ms"]:
        ideas.append(("Possible monitor processing backlog",
            f"The monitor queue peaked at {fmt(wait, ' ms')} in the trigger bin. This wait is after hook "
            "delivery and may reflect monitor work or scheduling; it does not measure another app's responsiveness.",
            "Repeat with optional CSV and heatmap exports disabled, changing one setting at a time. "
            "Use WPR/WPA CPU scheduling and thread stacks to distinguish monitor processing work from "
            "time its processing thread could not run. Do not add queue and delivery bin maxima."))

    delayed = [e for e in d["evidence"] if e.get("kind") == "delayed_windows_input"]
    if delayed:
        ideas.append(("Windows input delivery / scheduling lead",
            f"Windows input arrived up to {fmt(max(e['duration_ms'] for e in delayed), ' ms')} late "
            "according to its timestamp. This is approximate delivery delay, not hardware latency "
            "or proof that the app under the pointer froze.",
            "Reproduce while recording WPR CPU activity; in WPA inspect thread scheduling and driver "
            "DPC/ISR execution around the UTC trigger. Check whether other apps and input devices pause "
            "at the same time. If only one app freezes, investigate that app's UI/rendering thread separately."))

    motion = [e for e in d["evidence"] if e.get("kind") == "motion_gap_with_catch_up"]
    if motion:
        ideas.append(("Interrupted input stream: connection or scheduling lead",
            f"Movement had a {fmt(max(e['duration_ms'] for e in motion), ' ms')} gap followed by catch-up. "
            "The snapshot cannot distinguish mouse/USB/wireless interruption from host or hook scheduling delay.",
            "Compare another mouse, a direct USB port instead of a hub, and a wired connection if applicable, "
            "changing one variable at a time. If the problem persists, collect WPR/WPA CPU and DPC/ISR "
            "evidence before attributing it to a device or driver."))

    disk_samples = [s for s in samples if overlaps(s) and sum(
        rate for key in ("disk_read_Bps", "disk_write_Bps")
        if (rate := number(s.get("system", {}).get(key))) is not None and rate >= 0) >= DISK_ACTIVITY_BPS]
    disk = min(disk_samples, key=lambda s: abs(s["offset_from_stall_ms"]), default=None)
    if disk is not None:
        ideas.append(("Storage I/O correlation lead (not proven saturation)",
            f"Physical disk read/write averaged {fmt(disk['system'].get('disk_read_Bps'), ' MiB/s', MIB)} / "
            f"{fmt(disk['system'].get('disk_write_Bps'), ' MiB/s', MIB)} over a "
            f"{fmt(disk['interval_ms'], ' ms')} interval containing the trigger; the interval may cover "
            "only part of the stall. Recorded throughput met a 50 MiB/s workload heuristic to filter "
            "small background I/O, not a saturation threshold. Throughput alone "
            "does not establish storage latency, a queue or a bottleneck; process I/O can include non-disk activity.",
            "Check disk response times and queue lengths in Resource Monitor. Capture disk/file I/O in WPR "
            "and inspect service times and the affected process/thread in WPA at the stall. Correlate "
            "per-process disk rates only with their own sampling intervals, not general I/O rankings."))

    if not cpu_pressure and not memory_pressure:
        if sample is None:
            evidence = ("No measured system CPU averaging interval covers the trigger. Nearby or missing "
                        "samples cannot establish the resource state at that instant.")
            steps = ("Enable stall recording before reproducing, allow the sampler to warm up, and leave "
                     "monitoring on through the post-trigger window. If samples remain unavailable, "
                     "capture a WPR trace while reproducing.")
        else:
            evidence = ("The recorded averages do not establish high system-wide CPU use or nearby low "
                        "available RAM. Low total CPU does not rule out a busy core, a short spike, "
                        "a blocked thread, driver delays or a rendering-only freeze.")
            steps = ("Compare several stalls and note whether all apps or only one app pause. Capture a "
                     "WPR trace with CPU scheduling and DPC/ISR activity; inspect per-core load and "
                     "the affected app's thread waits in WPA rather than ruling out contention from total CPU.")
        ideas.append(("Resource cause remains undetermined", evidence, steps))
    return ideas


def triage(d):
    notes = [signal(e) for e in d["evidence"]]
    wait = number(trigger_bin(d).get("max_monitor_queue_ms"))
    if wait is not None:
        notes.append(f"The monitor's own queue peaked at {fmt(wait, ' ms')} in the trigger bin. "
                     "This is measured after hook delivery; do not add the two bin maxima as end-to-end latency.")
    s = covering_cpu_sample(d)
    if s is not None:
        cpu = s["system"]["cpu_percent"]
        note = (f"System CPU averaged {fmt(cpu, '%')} over the {fmt(s['interval_ms'], ' ms')} "
                f"interval containing the trigger.")
        procs = [p for p in s.get("processes", []) if number(p.get("cpu_percent")) is not None]
        if procs:
            p = max(procs, key=lambda v: v["cpu_percent"])
            note += (f" Highest recorded CPU: {text(p.get('name', 'unknown'))} "
                     f"(PID {fmt(p.get('pid'), digits=0)}), {fmt(p['cpu_percent'], '%', digits=2)} of the machine.")
        notes.append(note)
        if cpu >= 90:
            notes.append("CPU contention is worth investigating. Compare matching processes across other stalls; "
                         "a sample average does not identify the cause of one delayed event.")
    else:
        notes.append("No system CPU averaging interval with a measured value covers the trigger. "
                     "Nearby or missing samples cannot establish CPU pressure at that instant.")
    if d.get("post_window_complete") is False:
        notes.append("Capture ended before the full post-trigger window was collected.")
    if number(d.get("monitor_drops_session_total")):
        notes.append("The monitor dropped events during this session; the counter is not specific to this stall.")
    window = d.get("capture_window", {})
    if window:
        if window.get("input_coverage_complete") is False:
            notes.append("Input coverage gaps intersect this capture; see the coverage intervals. "
                         "A later UI recovery does not restore discarded input history.")
        notes.append(f"Captured window: {fmt(window.get('available_start_ms'), ' ms')} to "
                     f"{fmt(window.get('available_end_ms'), ' ms')} relative to trigger; requested "
                     f"{fmt(window.get('pre_ms'), ' ms')} before and {fmt(window.get('post_ms'), ' ms')} after.")
        if window.get("history_truncated"):
            notes.append("Some post-trigger history aged out before export. The early history was retained, "
                         "but later fragments must not be treated as a continuous complete window.")
    if d.get("performance", {}).get("history_truncated"):
        notes.append("Resource history has a retention gap; early saved samples were preserved, "
                     "but resource coverage is incomplete.")
    monitor = d.get("monitor", {})
    health = monitor.get("health_samples", [])
    if health:
        peaks = {key: max((n for h in health if (n := number(h.get(key))) is not None), default=None)
                 for key in ("ui_lateness_ms", "ui_work_ms", "queue_depth", "oldest_queued_age_ms")}
        notes.append(f"Monitor PID {fmt(monitor.get('pid'), digits=0)}: UI scheduling lateness peaked at "
                     f"{fmt(peaks['ui_lateness_ms'], ' ms')}, UI callback wall time at {fmt(peaks['ui_work_ms'], ' ms')}; "
                     f"queue depth {fmt(peaks['queue_depth'], digits=0)}, oldest queued event "
                     f"{fmt(peaks['oldest_queued_age_ms'], ' ms')}. These peaks span the capture window, "
                     "not necessarily the trigger. A heartbeat gap is not proof of missing hardware input.")
    clock = d.get("clock", {})
    skew = number(clock.get("utc_anchor_difference_ms"))
    uncertainty = sum(max(0, number(value) or 0) for value in (
        clock.get("anchor_uncertainty_ms"), clock.get("capture_anchor", {}).get("anchor_uncertainty_ms")))
    if skew is not None and abs(skew) >= 50 and abs(skew) > uncertainty:
        notes.append(f"UTC anchor drift estimate: {fmt(skew, ' ms')} from session start to capture "
                     f"(combined anchor uncertainty {fmt(uncertainty, ' ms')}). "
                     "Use raw QPC/monotonic timestamps to align the ETL; the original UTC trigger is unchanged.")
    for event in d.get("event_timings", []):
        notes.append(f"Correlated event {fmt(event.get('event_id'), digits=0)} "
                     f"({text(event.get('input_type', 'unknown'))}): Windows delivery "
                     f"{fmt(event.get('delivery_ms'), ' ms')}; enqueue-to-dequeue wait "
                     f"{fmt(event.get('queue_wait_ms'), ' ms')}. Raw timestamps are retained for correlation.")
    return notes


def timeline(d):
    bins = sorted(d.get("timing_bins", []), key=lambda b: b["offset_ms"])
    if not bins:
        return "<p>No timing bins were recorded.</p>"
    width, threshold = d["bin_width_ms"], d["threshold_ms"]
    first = min(0, bins[0]["offset_ms"])
    last = max(0, bins[-1]["offset_ms"] + width)
    top = max([threshold, 1] + [number(b.get(k)) or 0 for b in bins
                               for k in ("max_delivery_ms", "max_monitor_queue_ms")])
    def x(t):
        return 48 + (t - first) / (last - first) * 654
    def y(t):
        return 160 - 130 * t / top
    svg = ['<svg viewBox="0 0 720 194" role="img" aria-label="Input delay and monitor queue delay in milliseconds, relative to the trigger">',
           '<path class="axis" d="M48 24 V160 H702"/>',
           f'<text x="2" y="31">{fmt(top)}</text><text x="18" y="160">0</text>',
           f'<path class="limit" d="M48 {y(threshold):.2f} H702"><title>Threshold: {threshold} ms</title></path>']
    dx = x(first + width) - x(first)
    for b in bins:
        for idx, (key, css) in enumerate((("max_delivery_ms", "delivery"), ("max_monitor_queue_ms", "queue"))):
            v = number(b.get(key))
            if v is not None and v >= 0:
                h = max(1, 160 - y(v))
                svg.append(f'<rect class="{css}" x="{x(b["offset_ms"]) + dx * (.05 + .45 * idx):.2f}" '
                           f'y="{160-h:.2f}" width="{dx*.40:.2f}" height="{h:.2f}">'
                           f'<title>{key}: {v} ms; bin starts at {b["offset_ms"]} ms</title></rect>')
    svg.extend([f'<path class="trigger" d="M{x(0):.2f} 22 V160"/>',
                f'<text x="{x(0):.2f}" y="15" text-anchor="middle">trigger</text>',
                f'<text x="48" y="182">{fmt(first, " ms")}</text>',
                f'<text x="702" y="182" text-anchor="end">+{fmt(last, " ms")}</text></svg>'])
    return "".join(svg)


def table(headers, records):
    return ('<div class="scroll"><table><thead><tr>' +
            "".join(f'<th scope="col">{escape(h)}</th>' for h in headers) + '</tr></thead><tbody>' +
            "".join("<tr>" + "".join("<td>" + escape(cell) + "</td>" for cell in row) + "</tr>" for row in records) +
            "</tbody></table></div>")


def raw_input_section(raw):
    if not raw:
        return ""
    merge = raw.get("merge", {})
    blocks = ["<h3>Independent Raw Input receipts</h3>", table(["Raw Input detail", "Recorded value"], [
        ["Status / native thread ID", text(raw.get("status", "unknown")) + " / " +
         fmt(raw.get("native_thread_id"), digits=0)],
        ["Export error", text(raw.get("export_error", "none"))],
        ["Cleanup confirmed / capture may be active", text(raw.get("cleanup_confirmed", "unknown")) +
         " / " + text(raw.get("capture_may_be_active", "unknown"))],
        ["Pre-window truncated / post-window incomplete", text(raw.get("pre_window_truncated", "unknown")) +
         " / " + text(raw.get("post_window_incomplete", "unknown"))],
        ["Capacity / device-limit dropped packets", fmt(raw.get("capacity_dropped_packets"), digits=0) +
         " / " + fmt(raw.get("device_limit_dropped_packets"), digits=0)],
        ["Merged bin coverage complete", text(merge.get("coverage_complete", "not recorded"))],
        ["Current snapshot available start / end (perf seconds)", fmt(raw.get("available_start"), digits=6) +
         " / " + fmt(raw.get("available_end"), digits=6)],
    ])]
    blocks.append("<p>Independent user-mode receipt stream, not hardware timestamps or exact hook-event pairing. "
                  "Both Python threads share the GIL. Missing packets or matching gaps do not prove a "
                  "hardware fault. Device sample rates are declared metadata, not measured polling rates. "
                  "Per-bin device detail retains only the busiest devices; aggregate packet counts remain exact. "
                  "Merged bins retain their own coverage and source; top-level retention describes the current snapshot.</p>")
    blocks.extend("<p>" + escape(item) + "</p>" for item in raw.get("limitations", []))
    if raw.get("errors"):
        blocks.append(table(["Phase", "Operation", "Windows error"], [
            [text(e.get("phase")), text(e.get("operation")), text(e.get("winerror"))]
            for e in raw["errors"]]))
    blocks.append(table(["Device pseudonym", "Transport", "Buttons", "Declared sample rate (Hz)"], [
        [text(device.get("device_id")), text(device.get("transport")),
         fmt(device.get("button_count"), digits=0), fmt(device.get("sample_rate_hz"), digits=0)]
        for device in raw.get("devices", [])]))
    if merge.get("gaps"):
        blocks.append(table(["Missing coverage start (ms)", "End (ms)"], [
            [fmt(gap.get("start_offset_ms")), fmt(gap.get("end_offset_ms"))] for gap in merge["gaps"]]))
    bins = raw.get("bins", [])
    blocks.append("<details><summary>Raw Input receipt timeline and device counts</summary>" +
        table(["Offset (ms)", "Packets", "Movement", "Buttons", "Wheel", "Message age max (ms)",
               "Coverage / source", "Per-device packet/movement/button/wheel counts", "Omitted device packets"], [
            [fmt(row.get("offset_ms")), *[fmt(row.get(key), digits=0) for key in
             ("packets", "movement_packets", "button_packets", "wheel_packets")],
             fmt(row.get("message_age_max_ms")), text(row.get("coverage", "unknown")) + " / " +
             text(row.get("source", "snapshot")),
             "; ".join(text(device) + ": " + "/".join(fmt(counts.get(key), digits=0) for key in
                       ("packets", "movement_packets", "button_packets", "wheel_packets"))
                       for device, counts in row.get("devices", {}).items()) or "none",
             fmt(row.get("omitted_device_packets", 0), digits=0)] for row in bins]) + "</details>")
    return "".join(blocks)


def diagnostics_section(d):
    context, monitor, clock = (d.get(key, {}) for key in ("session_context", "monitor", "clock"))
    if not any((context, monitor, clock, d.get("event_timings"), d.get("etw"),
                d.get("raw_input"), d.get("capture_assessment"))):
        return "<p>No extended capture or monitor diagnostics were recorded.</p>"
    settings = context.get("settings", {})
    blocks = [table(["Session detail", "Recorded value"], [
        ["App version / artifact", text(context.get("app_version", "n/a")) + " / " + text(context.get("artifact_kind", "n/a"))],
        ["Artifact SHA-256", text(context.get("artifact_sha256") or "n/a")],
        ["Windows build", text(context.get("os_version", "n/a"))],
        ["Python version / machine / bits", " / ".join(text(context.get(k, "n/a"))
            for k in ("python_version", "python_machine", "python_bits"))],
        ["Logical CPUs / native architecture code", fmt(context.get("logical_cpu_count"), digits=0) + " / " +
            fmt(context.get("native_processor_architecture_code"), digits=0)],
        ["Settings at recording start", ", ".join(f"{text(k)}={text(v)}" for k, v in settings.items()) or "n/a"],
        ["Monitor PID / native thread IDs", fmt(monitor.get("pid"), digits=0) + " / " +
            ", ".join(f"{text(k)}={fmt(v, digits=0)}" for k, v in monitor.get("thread_ids", {}).items())],
        ["UTC / monotonic anchor (s)", text(clock.get("utc_anchor", "n/a")) + " / " +
            fmt(clock.get("perf_counter_anchor_s"), digits=6)],
        ["Clock anchor uncertainty", fmt(clock.get("anchor_uncertainty_ms"), " ms", digits=4)],
    ])]
    assessment = d.get("capture_assessment", {})
    if assessment:
        blocks.append("<h3>Capture evidence assessment</h3><p>" +
            escape(text(assessment.get("status", "unknown"))) + "; incident trace candidates: " +
            escape(", ".join(assessment.get("incident_trace_candidates", [])) or "none established") +
            "; monitor summary assessed: " + escape(text(assessment.get("assessed_trace", "not recorded"))) +
            ". " + escape(text(assessment.get("limitation", ""))) + "</p>" +
            table(["Evidence gaps"], [[item] for item in assessment.get("gaps", [])]) +
            table(["Follow-up analysis / capture"], [[item] for item in assessment.get("next_steps", [])]))
    blocks.append(raw_input_section(d.get("raw_input", {})))
    anchor = clock.get("capture_anchor", {})
    if anchor:
        blocks.append(table(["Capture clock detail", "Recorded value"], [
            ["Anchor source", text(anchor.get("source", "not recorded"))],
            ["Fresh UTC / monotonic anchor (s)", text(anchor.get("utc_anchor", "n/a")) + " / " +
                fmt(anchor.get("perf_counter_anchor_s"), digits=6)],
            ["Fresh anchor uncertainty", fmt(anchor.get("anchor_uncertainty_ms"), " ms", digits=4)],
            ["QPC frequency (Hz) / trigger ticks", text(clock.get("qpc_frequency_hz", "n/a")) + " / " +
                text(clock.get("trigger_qpc_ticks", "n/a"))],
            ["UTC anchor difference from session start", fmt(clock.get("utc_anchor_difference_ms"), " ms", digits=3)],
        ]))
    if clock.get("comparison_status") == "failed":
        blocks.append("<p>Supplemental clock comparison failed: " +
                      escape(text(clock.get("comparison_error", "unknown"))) + ".</p>")
    trace = d.get("etw")
    if trace:
        blocks.append("<h3>ETW flight recorder</h3>")
        blocks.append(table(["Trace detail", "Recorded value"], [
            ["Status / error", text(trace.get("status", "unknown")) + " / " + text(trace.get("error") or "none")],
            ["Companion ETL (same folder)", text(trace.get("file", "not saved"))],
            ["Separate identity ETL (same folder)", text(trace.get("identity_trace", {}).get("file", "not recorded"))],
            ["Separate post-window ETL (same folder)", text(trace.get("post_trace", {}).get("file", "not recorded"))],
            ["Post-window capture / coverage", text(trace.get("post_trace", {}).get("status", "not recorded")) +
                " / " + text(trace.get("post_trace", {}).get("quality", {}).get("incident_bounds", "unknown"))],
            ["Retention / bundles rotated", text(trace.get("retention_mode", "not recorded")) +
                " / " + fmt(trace.get("rotated_bundles"), digits=0)],
            ["Profile / clock", text(trace.get("profile", "n/a")) + " / " + text(trace.get("clock", "n/a"))],
            ["Wait stacks enabled / events", text(trace.get("stack_walks_enabled", "not recorded")) +
                " / " + text(trace.get("stack_walk_events", "not recorded"))],
            ["Identity rundown status / duration / error", text(trace.get("rundown_status", "not recorded")) +
                " / " + fmt(trace.get("rundown_duration_ms"), " ms") + " / " +
                text(trace.get("rundown_error") or "none")],
            ["Disk filename mappings enabled", text(trace.get("filename_mappings", "not recorded"))],
            ["Buffer memory / saved size", fmt(trace.get("buffer_bytes"), " MiB", MIB) + " / " +
                fmt(trace.get("size_bytes"), " MiB", MIB)],
            ["Snapshot delay from trigger", fmt(trace.get("snapshot_delay_ms"), " ms")],
            ["Events / log buffers lost (session totals)", fmt(trace.get("events_lost"), digits=0) + " / " +
                fmt(trace.get("log_buffers_lost"), digits=0)],
        ]))
        for label, item in (("primary", trace), ("identity", trace.get("identity_trace", {})),
                            ("post", trace.get("post_trace", {}))):
            quality = item.get("quality", {})
            if not quality:
                continue
            blocks.append(f"<h3>Retained scheduling history ({label})</h3>" + table(["Quality detail", "Recorded value"], [
                ["Scan / error", text(quality.get("status", "unknown")) + " / " + text(quality.get("error") or "none")],
                ["Incident interval bounds", text(quality.get("incident_bounds", "unknown"))],
                ["CPUs with full requested 30-second pre-window bounds",
                 fmt(quality.get("cpus_with_full_pre_window_bounds"), digits=0)],
                ["CPUs with incident bounds / header CPUs", fmt(quality.get("cpus_with_incident_bounds"), digits=0) +
                 " / " + fmt(quality.get("processor_count"), digits=0)],
                ["Required start / end offsets", fmt(quality.get("required_start_offset_ms"), " ms") +
                 " / " + fmt(quality.get("required_end_offset_ms"), " ms")],
                ["ETL events / buffers lost", fmt(quality.get("events_lost"), digits=0) +
                 " / " + fmt(quality.get("buffers_lost"), digits=0)],
                ["Offline scan overhead", fmt(quality.get("scan_duration_ms"), " ms")]]))
            blocks.append("<p>" + escape(text(quality.get("limitation", ""))) + "</p>")
            blocks.append("<details><summary>Per-CPU retained event bounds</summary>" +
                table(["CPU", "First switch (ms)", "Last switch (ms)", "Switches", "Bounds cover interval"], [
                    [fmt(r.get("cpu"), digits=0), fmt(r.get("first_switch_offset_ms")),
                     fmt(r.get("last_switch_offset_ms")), fmt(r.get("switch_events"), digits=0),
                     text(r.get("bounds_cover_incident"))] for r in quality.get("per_cpu", [])]) + "</details>")
            scheduling = quality.get("scheduling", {})
            if scheduling:
                blocks.append("<details><summary>Monitor scheduler / wake-stack evidence</summary>" +
                    table(["Continuity / schema / limits", "Recorded value"], [
                        ["Continuity", json.dumps(scheduling.get("continuity", {}), sort_keys=True)],
                        ["Schemas (opcode:version:bytes)", json.dumps(scheduling.get("event_schemas", {}), sort_keys=True)],
                        ["Omitted schema events / ambiguous timestamp+CPU keys",
                         text(scheduling.get("schema_events_omitted", 0)) + " / " +
                         text(scheduling.get("ambiguous_timestamp_cpu_keys", 0))],
                        ["Malformed or unknown-width stack records",
                         text(scheduling.get("malformed_or_unknown_width_stacks", 0))],
                        ["Stack index / output truncated", text(scheduling.get("stack_index_truncated")) +
                         " / " + text(scheduling.get("output_truncated"))],
                        ["Ready stack-context candidates (not resource owners)",
                         json.dumps(scheduling.get("ready_stack_context_candidates", []))]]) +
                    "<p>" + escape(text(scheduling.get("limitation", ""))) + "</p>" +
                    table(["Monitor TID", "Observed / retained", "Truncated", "Raw scheduler events / correlated stacks"], [
                        [fmt(thread.get("tid"), digits=0),
                         fmt(thread.get("observed_events"), digits=0) + " / " + str(len(thread.get("events", []))),
                         text(thread.get("events_truncated")), json.dumps(thread.get("events", []), sort_keys=True)]
                        for thread in scheduling.get("monitored_threads", [])]) + "</details>")
        for sample in trace.get("python_stacks", []):
            blocks.append("<details><summary>Post-detection Python stacks</summary><p>" +
                escape(text(sample.get("limitation", ""))) + "</p>" +
                table(["Native TID", "File", "Function", "Line"], [
                    [fmt(thread.get("native_thread_id"), digits=0), text(frame.get("file")),
                     text(frame.get("function")), fmt(frame.get("line"), digits=0)]
                    for thread in sample.get("threads", []) for frame in thread.get("frames", [])]) + "</details>")
        clock_label = ("fresh pre-flush UTC/QPC anchor" if anchor.get("source") == "etw_preflush"
                       else "UTC/QPC anchor (see recorded source)")
        blocks.append("<p>Open the companion ETL in Windows Performance Analyzer. Align raw QPC "
                      f"timestamps with trigger ticks and the {clock_label} where available; "
                      "ETL header end times can disagree with retained event timestamps. Use monitor PID/thread IDs. Inspect CPU Usage "
                      "(Precise), DPC/ISR, disk I/O and hard faults. When wait stacks are enabled, "
                      "inspect CSwitch stacks as resumed continuations, not outgoing blocking calls; "
                      "ready-thread stacks show waking context, not proven resource ownership. "
                      "Matching native symbols may be needed. No sampled CPU profiling is enabled. "
                      "Older light-scheduling-v1 captures have no wait stacks or per-snapshot rundown. "
                      "The ring overwrites old events: zero reported loss does not guarantee the "
                      "trigger survived, a complete pre/post window, or complete process/image identity. "
                      "In wait-stacks-v3 the primary flush precedes rundown; the separate identity ETL "
                      "can retain incident events as well as later rundown; check its own bounds and "
                      "lifetimes rather than assuming it recovers missing primary history. "
                      "Stop/coverage boundaries do not trim the ETL.</p>")
        for identity_key, title in (("identities", "Post-flush process and thread identities"),
                                    ("recovery_identities", "Late recovery-context identity snapshot")):
            identities = trace.get(identity_key, {})
            if not identities:
                continue
            blocks.append(f"<h3>{title}</h3><p>Status: "
                f"{escape(text(identities.get('status', 'unknown')))}; capture wall time "
                f"{fmt(identities.get('capture_wall_ms'), ' ms')}. Observed after the ETW flush, not "
                "historical rundown: match exact creation times before attributing a reused PID/TID. "
                "Parent links marked reused or unverified must not establish ownership. "
                "Preferred monitor/recovery TIDs precede lifetime CPU ranking; neither proves CPU "
                "use during the stall. " + escape(text(identities.get("selection", ""))) + "</p>")
            blocks.append(table(["PID", "Name", "Creation FILETIME (100 ns UTC)", "Parent PID", "Parent validation",
                                 "Status", "Threads shown / observed", "Truncated"], [[
                fmt(p.get("pid"), digits=0), text(p.get("name", "unknown")),
                text(p.get("created_filetime_100ns", "n/a")), fmt(p.get("parent_pid"), digits=0),
                text(p.get("parent_status", "not followed")), text(p.get("status", "unknown")),
                str(len(p.get("threads", []))) + " / " + fmt(p.get("observed_thread_count"), digits=0),
                text(bool(p.get("threads_truncated") or p.get("thread_scan_truncated")))]
                for p in identities.get("processes", [])]))
            thread_rows = [[fmt(p.get("pid"), digits=0), fmt(t.get("tid"), digits=0),
                text(t.get("created_filetime_100ns", "n/a")),
                fmt(t.get("lifetime_cpu_100ns"), divisor=10000), text(t.get("status", "unknown"))]
                for p in identities.get("processes", []) for t in p.get("threads", [])]
            if thread_rows:
                blocks.append("<details><summary>Thread lifetime evidence</summary>" +
                    table(["PID", "TID", "Creation FILETIME (100 ns UTC)", "Lifetime CPU (ms)", "Status"],
                          thread_rows) + "</details>")
            policies = [[kind, fmt(p.get("pid"), digits=0), fmt(item.get("tid"), digits=0),
                         json.dumps(item["scheduling"], sort_keys=True)]
                        for p in identities.get("processes", [])
                        for kind, item in [("process", p), *(("thread", t) for t in p.get("threads", []))]
                        if item.get("scheduling")]
            if policies:
                blocks.append("<details><summary>Post-flush scheduling policy</summary><p>"
                    "Requested CPU sets and power-throttling masks are post-flush observations, not "
                    "historical policy, effective QoS or CPU placement. Native failures remain explicit.</p>" +
                    table(["Kind", "PID", "TID", "Policy / native errors"],
                                                   policies) + "</details>")
            if identities.get("size_truncated"):
                blocks.append("<p>Identity evidence exceeded its byte budget; thread lists were truncated.</p>")
    events = d.get("event_timings", [])
    trigger = number(clock.get("trigger_perf_counter_s"))
    def relative(value):
        n = number(value)
        return fmt((n - trigger) * 1000, " ms", digits=3) if n is not None and trigger is not None else "n/a"
    if events:
        blocks.append("<h3>Correlated triggering events</h3><p>Hook, enqueue and dequeue offsets use the same "
                      "monotonic clock relative to the trigger. Windows tick values are wrapping DWORD "
                      "milliseconds, not UTC. Event IDs identify events within this listener session.</p>")
        blocks.append(table(["Event / type", "Windows tick", "Hook tick", "Hook offset", "Enqueue offset",
                             "Dequeue offset", "Delivery (ms)", "Queue (ms)", "Batch queue depth"], [
            [fmt(e.get("event_id"), digits=0) + " / " + text(e.get("input_type", "unknown")),
             fmt(e.get("windows_event_tick_ms"), digits=0), fmt(e.get("hook_tick_ms"), digits=0),
             *[relative(e.get(k)) for k in ("hook_perf_counter_s", "enqueue_perf_counter_s", "dequeue_perf_counter_s")],
             fmt(e.get("delivery_ms")), fmt(e.get("queue_wait_ms")), fmt(e.get("queue_depth_at_batch_start"), digits=0)]
            for e in events]))
    health = monitor.get("health_samples", [])
    if health:
        blocks.append("<details><summary>UI heartbeat and input queue history</summary><p>Sampled up to four "
                      "times per second. Lateness is timer scheduling delay; callback wall time "
                      "(legacy ui_work_ms) includes time not scheduled and is not CPU execution time. "
                      "Paired CPU belongs to the same maximum-wall callback. Windows thread CPU accounting "
                      "can be coarse (about 15.6 ms); a zero CPU reading does not prove no work. "
                      "Peaks cover the preceding sampling interval. Queue measurements are "
                      "taken at loop entry. No input events does not imply a broken input stream.</p>")
        blocks.append(table(["Offset (ms)", "UI late (ms)", "Callback wall (ms)", "Paired CPU (ms)", "Queue depth", "Oldest age (ms)",
                             "Coverage", "Listener alive"], [[fmt(h.get("offset_from_stall_ms")),
            fmt(h.get("ui_lateness_ms")), fmt(h.get("ui_work_ms")), fmt(h.get("ui_cpu_ms")),
            fmt(h.get("queue_depth"), digits=0),
            fmt(h.get("oldest_queued_age_ms")), text(h.get("input_coverage", "unknown")),
            text(h.get("listener_alive") if h.get("listener_alive") is not None else "unknown")] for h in health]))
        blocks.append("</details>")
    coverage = monitor.get("coverage_changes", [])
    if coverage:
        blocks.append(table(["Coverage gap start (ms)", "Change / gap end (ms)", "Reason", "Ongoing"],
                            [[fmt(c.get("gap_start_offset_ms")), fmt(c.get("offset_from_stall_ms")),
                              text(c.get("reason", "unknown")), text(c.get("ongoing", False))] for c in coverage]))
    return "".join(blocks)


def resource_section(d):
    perf = d.get("performance", {})
    samples = sorted(perf.get("samples", []), key=lambda s: s["offset_from_stall_ms"])
    blocks = [f"<p>Sampler status: {escape(text(perf.get('status', 'not recorded')))}. "
              "Missing values are shown as n/a.</p>"]
    if not samples:
        return "<p>No resource samples available in this snapshot.</p>" + blocks[0]
    for s in samples:
        system, end, interval = s.get("system", {}), s["offset_from_stall_ms"], number(s.get("interval_ms"))
        position = f"{fmt(abs(end), ' ms')} {'before' if end < 0 else 'after'} trigger" if end else "At trigger"
        window = (f"PDH rates averaged from {fmt(end-interval, ' ms')} to {fmt(end, ' ms')} relative to trigger"
                  if interval and interval > 0 else "Rate averaging interval unavailable")
        tag = "section" if overlaps(s) else "details"
        heading = f"<h3>{position}</h3>" if tag == "section" else f"<summary>{position}</summary>"
        blocks.append(f"<{tag}>{heading}<p>{window}. Collection: {fmt(s.get('collection_ms'), ' ms')}. "
                      f"{'This interval includes the trigger.' if overlaps(s) else ''}</p>")
        if "sampler_wall_ms" in s:
            blocks.append(f"<p>Sampler self-cost: {fmt(s.get('sampler_wall_ms'), ' ms')} wall / "
                f"{fmt(s.get('sampler_cpu_ms'), ' ms')} CPU; PDH collection "
                f"{fmt(s.get('pdh_collection_ms'), ' ms')}; disk probes "
                f"{fmt(s.get('process_disk_probes'), digits=0)}, total "
                f"{fmt(s.get('process_disk_collection_ms'), ' ms')}, slowest "
                f"{fmt(s.get('process_disk_probe_max_ms'), ' ms')}. CPU accounting can be quantized.</p>")
        blocks.append(table(["System CPU", "RAM used", "RAM available", "Disk read", "Disk write"],
                            [[fmt(system.get("cpu_percent"), "%"), fmt(system.get("memory_used_percent"), "%"),
                              fmt(system.get("memory_available_bytes"), " GiB", MIB*1024),
                              fmt(system.get("disk_read_Bps"), " MiB/s", MIB, 2),
                              fmt(system.get("disk_write_Bps"), " MiB/s", MIB, 2)]]))
        if any(k in system for k in ("committed_bytes", "disk_read_latency_ms", "page_reads_per_sec")):
            blocks.append(table(["Committed / limit GiB", "Page reads /s", "Pages input /s", "Disk read latency (ms)",
                                 "Disk write latency (ms)", "Avg disk queue"], [[
                fmt(system.get("committed_bytes"), divisor=MIB*1024) + " / " + fmt(system.get("commit_limit_bytes"), divisor=MIB*1024),
                fmt(system.get("page_reads_per_sec")), fmt(system.get("pages_input_per_sec")),
                fmt(system.get("disk_read_latency_ms")), fmt(system.get("disk_write_latency_ms")),
                fmt(system.get("disk_queue_length"), digits=2)]]))
            blocks.append("<p>Page reads are storage operations used to resolve hard page faults, not the "
                          "number of faults. Latency and queue values are interval averages.</p>")
        cores = system.get("per_core_cpu_percent", {})
        if cores:
            blocks.append("<details><summary>Per-logical-processor CPU</summary>" + table(["Processor group, index", "CPU %"],
                [[text(name), fmt(cpu, "%")] for name, cpu in cores.items()]) + "</details>")
        if system.get("per_core_truncated"):
            blocks.append("<p>Per-core counters were truncated to the recorder's bounded limit.</p>")
        threads = s.get("monitor_threads", [])
        if threads:
            blocks.append(f"<h4>Monitor thread CPU</h4><p>Collected {fmt(s.get('monitor_threads_collection_offset_ms'), ' ms')} "
                          "after the sample timestamp. Each thread has its own rate interval.</p>")
            blocks.append(table(["Role", "Native TID", "CPU % machine", "CPU % one core", "Interval (ms)", "Status"], [[
                text(t.get("role", "unknown")), fmt(t.get("tid"), digits=0), fmt(t.get("cpu_percent")),
                fmt(t.get("cpu_percent_one_core")), fmt(t.get("interval_ms")), text(t.get("status", "unknown"))] for t in threads]))
        procs = sorted(s.get("processes", []), key=lambda p: (number(p.get("cpu_percent")) is None,
                       -(number(p.get("cpu_percent")) or 0)))
        blocks.append(f"<h4>Selected processes &middot; {len(procs)} shown / {fmt(s.get('observed_process_count'), digits=0)} observed</h4>")
        blocks.append(f"<p>Process disk status: {escape(text(s.get('process_disk_status', 'not recorded')))}. "
                      "Disk rates use their own interval ending at each disk probe, not the PDH interval "
                      "above. Skipped or unavailable disk readings are n/a, not zero. Probe end offset "
                      "is relative to this sample timestamp.</p>")
        trigger = number(d.get("clock", {}).get("trigger_perf_counter_s"))
        def disk_offset(p):
            probe = number(p.get("disk_sample_perf_counter_s"))
            return fmt((probe - trigger) * 1000 - end) if probe is not None and trigger is not None else "n/a"
        blocks.append(table(["Process", "PID", "CPU %", "RAM MiB", "Disk read MiB/s", "Disk write MiB/s",
                             "Disk interval (ms)", "Disk probe end offset (ms)", "Disk status",
                             "I/O read MiB/s", "I/O write MiB/s", "Counter status"],
                            [[text(p.get("name", "unknown")) + (" (monitor)" if p.get("is_monitor") else ""), fmt(p.get("pid"), digits=0),
                              fmt(p.get("cpu_percent"), digits=2), fmt(p.get("working_set_bytes"), divisor=MIB),
                              *[fmt(p.get(k), divisor=MIB, digits=3) for k in ("disk_read_Bps", "disk_write_Bps")],
                              fmt(p.get("disk_interval_ms")), disk_offset(p), text(p.get("disk_status", "not recorded")),
                              *[fmt(p.get(k), divisor=MIB, digits=3) for k in
                                ("io_read_Bps", "io_write_Bps")],
                              text(p.get("status", "sampled; n/a fields unavailable"))]
                             for p in procs]) if procs else "<p>No per-process counters available.</p>")
        blocks.append(f"</{tag}>")
    return "".join(blocks)


def render(d, source):
    bins = sorted(d.get("timing_bins", []), key=lambda b: b["offset_ms"])
    template = Template(Path(__file__).with_name("stall_report.html").read_text(encoding="utf-8"))
    return template.substitute(source=escape(source), timestamp=escape(d["event_utc"]),
        peak=fmt(max(e["duration_ms"] for e in d["evidence"]), " ms"),
        threshold=fmt(d["threshold_ms"], " ms"), drops=fmt(d.get("monitor_drops_session_total"), digits=0),
        findings="".join(f"<li>{escape(n)}</li>" for n in triage(d)),
        investigation=table(["Possible cause / lead", "Evidence and limits", "Next investigation steps"], investigation(d)),
        diagnostics=diagnostics_section(d),
        chart=timeline(d),
        bins=table(["Bin start (ms)", "All events", "Moves", "Clicks", "Scrolls",
                    "Windows delivery (ms)", "Monitor queue (ms)"],
                   [[fmt(b["offset_ms"]), *[fmt(b.get(k), digits=0) for k in
                     ("events", "move_events", "click_events", "scroll_events")], fmt(b.get("max_delivery_ms")),
                     fmt(b.get("max_monitor_queue_ms"))] for b in bins]),
        resources=resource_section(d))


def save_report(source, html):
    for i in range(1, 1001):
        suffix = "" if i == 1 else f"-{i}"
        path = source.with_name(f"{source.stem}-report{suffix}.html")
        try:
            with path.open("x", encoding="utf-8") as out:
                out.write(html)
        except FileExistsError:
            continue
        return path
    raise FileExistsError("No unused report filename available")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("snapshot", type=Path, help="Path to a format 1 stall JSON file")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--summary", action="store_true", help="Print triage only; write nothing")
    mode.add_argument("--no-open", action="store_true", help="Write the HTML without opening a browser")
    args = parser.parse_args()
    try:
        d = load(args.snapshot)
        if args.summary:
            print(d["event_utc"], *triage(d), sep="\n")
            if trace := d.get("etw"):
                print("ETW:", text(trace.get("status", "unknown")),
                      text(trace.get("file") or trace.get("error") or "no trace saved"),
                      "| snapshot delay:", fmt(trace.get("snapshot_delay_ms"), " ms"),
                      "| profile:", text(trace.get("profile", "unknown")),
                      "| wait stacks:", text(trace.get("stack_walks_enabled", "not recorded")),
                      "| rundown:", text(trace.get("rundown_status", "not recorded")),
                      "| lost events:", fmt(trace.get("events_lost"), digits=0))
                if trace.get("error"):
                    print("ETW error:", text(trace["error"]))
                if quality := trace.get("quality"):
                    print("ETW incident history:", text(quality.get("incident_bounds", "unknown")),
                          "| scan:", text(quality.get("status", "unknown")),
                          "| covering CPUs:", fmt(quality.get("cpus_with_incident_bounds"), digits=0),
                          "/", fmt(quality.get("processor_count"), digits=0))
            if raw := d.get("raw_input"):
                print("Raw Input:", text(raw.get("status", "unknown")),
                      "| coverage complete:", text(raw.get("merge", {}).get("coverage_complete", "unknown")),
                      "| errors:", len(raw.get("errors", [])))
            print("\nInvestigation ideas (heuristic leads, not confirmed root causes):")
            for idea, evidence, steps in investigation(d):
                print(f"\n{idea}\n  Evidence and limits: {evidence}\n  Next steps: {steps}")
        else:
            path = save_report(args.snapshot, render(d, args.snapshot.name)).resolve()
            print(path)
            if not args.no_open and not webbrowser.open(path.as_uri()):
                print("No browser opened. Open the report path above.", file=sys.stderr)
    except (ValueError, OSError, RecursionError) as error:
        parser.exit(1, f"Stall viewer: {error}\n")


if __name__ == "__main__":
    main()
