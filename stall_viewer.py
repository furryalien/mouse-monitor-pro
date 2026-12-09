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


def triage(d):
    notes = [signal(e) for e in d["evidence"]]
    bins = d.get("timing_bins", [])
    trigger = next((b for b in bins if b["offset_ms"] <= 0 < b["offset_ms"] + d["bin_width_ms"]), {})
    wait = number(trigger.get("max_monitor_queue_ms"))
    if wait is not None:
        notes.append(f"The monitor's own queue peaked at {fmt(wait, ' ms')} in the trigger bin. "
                     "This is measured after hook delivery; do not add the two bin maxima as end-to-end latency.")
    perf = d.get("performance", {})
    samples = perf.get("samples", [])
    covering = [s for s in samples if overlaps(s) and number(s.get("system", {}).get("cpu_percent")) is not None]
    if covering:
        s = min(covering, key=lambda v: abs(v["offset_from_stall_ms"]))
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
        window = (f"Rates averaged from {fmt(end-interval, ' ms')} to {fmt(end, ' ms')} relative to trigger"
                  if interval and interval > 0 else "Rate averaging interval unavailable")
        blocks.append(f"<section><h3>{position}</h3><p>{window}. Collection: {fmt(s.get('collection_ms'), ' ms')}. "
                      f"{'This interval includes the trigger.' if overlaps(s) else ''}</p>")
        blocks.append(table(["System CPU", "RAM used", "RAM available", "Disk read", "Disk write"],
                            [[fmt(system.get("cpu_percent"), "%"), fmt(system.get("memory_used_percent"), "%"),
                              fmt(system.get("memory_available_bytes"), " GiB", MIB*1024),
                              fmt(system.get("disk_read_Bps"), " MiB/s", MIB, 2),
                              fmt(system.get("disk_write_Bps"), " MiB/s", MIB, 2)]]))
        procs = sorted(s.get("processes", []), key=lambda p: (number(p.get("cpu_percent")) is None,
                       -(number(p.get("cpu_percent")) or 0)))
        blocks.append(f"<h4>Selected processes &middot; {len(procs)} shown / {fmt(s.get('observed_process_count'), digits=0)} observed</h4>")
        blocks.append(table(["Process", "PID", "CPU %", "RAM MiB", "Disk read MiB/s", "Disk write MiB/s",
                             "I/O read MiB/s", "I/O write MiB/s"],
                            [[text(p.get("name", "unknown")), fmt(p.get("pid"), digits=0),
                              fmt(p.get("cpu_percent"), digits=2), fmt(p.get("working_set_bytes"), divisor=MIB),
                              *[fmt(p.get(k), divisor=MIB, digits=3) for k in
                                ("disk_read_Bps", "disk_write_Bps", "io_read_Bps", "io_write_Bps")]]
                             for p in procs]) if procs else "<p>No per-process counters available.</p>")
        blocks.append("</section>")
    return "".join(blocks)


def render(d, source):
    bins = sorted(d.get("timing_bins", []), key=lambda b: b["offset_ms"])
    template = Template(Path(__file__).with_name("stall_report.html").read_text(encoding="utf-8"))
    return template.substitute(source=escape(source), timestamp=escape(d["event_utc"]),
        peak=fmt(max(e["duration_ms"] for e in d["evidence"]), " ms"),
        threshold=fmt(d["threshold_ms"], " ms"), drops=fmt(d.get("monitor_drops_session_total"), digits=0),
        findings="".join(f"<li>{escape(n)}</li>" for n in triage(d)), chart=timeline(d),
        bins=table(["Bin start (ms)", "Events", "Windows delivery (ms)", "Monitor queue (ms)"],
                   [[fmt(b["offset_ms"]), fmt(b.get("events"), digits=0), fmt(b.get("max_delivery_ms")),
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
        else:
            path = save_report(args.snapshot, render(d, args.snapshot.name)).resolve()
            print(path)
            if not args.no_open and not webbrowser.open(path.as_uri()):
                print("No browser opened. Open the report path above.", file=sys.stderr)
    except (ValueError, OSError, RecursionError) as error:
        parser.exit(1, f"Stall viewer: {error}\n")


if __name__ == "__main__":
    main()
