"""Opt-in, memory-only system ETW wait-stack recorder for suspected input stalls."""
import atexit
import ctypes
from ctypes import wintypes
from contextlib import contextmanager
from datetime import datetime, timezone
import json
import logging
import math
import os
import shutil
import threading
import time
import uuid

import pywintypes
import win32api
import win32con
import win32security


class WnodeHeader(ctypes.Structure):
    _fields_ = [
        ("BufferSize", wintypes.ULONG), ("ProviderId", wintypes.ULONG),
        ("HistoricalContext", ctypes.c_ulonglong), ("TimeStamp", ctypes.c_longlong),
        ("Guid", ctypes.c_ubyte * 16), ("ClientContext", wintypes.ULONG),
        ("Flags", wintypes.ULONG),
    ]


class TraceProperties(ctypes.Structure):
    _fields_ = [("Wnode", WnodeHeader)] + [
        (name, wintypes.ULONG) for name in (
            "BufferSize", "MinimumBuffers", "MaximumBuffers", "MaximumFileSize",
            "LogFileMode", "FlushTimer", "EnableFlags", "AgeLimit", "NumberOfBuffers",
            "FreeBuffers", "EventsLost", "BuffersWritten", "LogBuffersLost",
            "RealTimeBuffersLost")
    ] + [
        ("LoggerThreadId", wintypes.HANDLE),
        ("LogFileNameOffset", wintypes.ULONG), ("LoggerNameOffset", wintypes.ULONG),
    ]


class TraceBuffer(ctypes.Structure):
    _fields_ = [("properties", TraceProperties),
                ("logger_name", ctypes.c_wchar * 1024),
                ("file_name", ctypes.c_wchar * 1024)]


class Guid(ctypes.Structure):
    _fields_ = [("Data1", wintypes.ULONG), ("Data2", wintypes.USHORT),
                ("Data3", wintypes.USHORT), ("Data4", ctypes.c_ubyte * 8)]

    @classmethod
    def parse(cls, value):
        return cls.from_buffer_copy(uuid.UUID(value).bytes_le)


class ClassicEventId(ctypes.Structure):
    _fields_ = [("EventGuid", Guid), ("Type", ctypes.c_ubyte),
                ("Reserved", ctypes.c_ubyte * 7)]


class EventFilterDescriptor(ctypes.Structure):
    _fields_ = [("Ptr", ctypes.c_ulonglong), ("Size", wintypes.ULONG),
                ("Type", wintypes.ULONG)]


class EnableTraceParameters(ctypes.Structure):
    _fields_ = [("Version", wintypes.ULONG), ("EnableProperty", wintypes.ULONG),
                ("ControlFlags", wintypes.ULONG), ("SourceId", Guid),
                ("EnableFilterDesc", ctypes.POINTER(EventFilterDescriptor)),
                ("FilterDescCount", wintypes.ULONG)]


# Process/thread/image identity, CSwitch/ReadyThread, DPC/ISR, disk start/end,
# disk filename mappings and hard faults. No sampled profiling or verbose file I/O.
ENABLE_FLAGS = 0x00002F77
PROFILE = "wait-stacks-v3"
THREAD_GUID = Guid.parse("3d6fa8d1-fe05-11d0-9dda-00c04fd7ba7c")
SYSTEM_TRACE_GUID = Guid.parse("9e814aad-3204-11d2-9a82-006008a86939")
STACK_EVENTS = (("Thread/CSwitch", 36), ("Dispatcher/ReadyThread", 50))
LOG_MODE = 0x02000400  # SYSTEM_LOGGER_MODE | BUFFERING_MODE
SESSION_NAME = "MouseMonitorPro.StallTrace"
BUFFER_KIB = 64
BUFFER_COUNT = 2048
TRACE_BUDGET_BYTES = 1024 * 1024 * 1024
MIN_FREE_BYTES = 512 * 1024 * 1024

_advapi = ctypes.WinDLL("advapi32", use_last_error=True)
_advapi.StartTraceW.argtypes = [
    ctypes.POINTER(ctypes.c_ulonglong), wintypes.LPCWSTR, ctypes.POINTER(TraceProperties)]
_advapi.StartTraceW.restype = wintypes.ULONG
_advapi.ControlTraceW.argtypes = [
    ctypes.c_ulonglong, wintypes.LPCWSTR, ctypes.POINTER(TraceProperties), wintypes.ULONG]
_advapi.ControlTraceW.restype = wintypes.ULONG
_advapi.TraceSetInformation.argtypes = [
    ctypes.c_ulonglong, wintypes.ULONG, ctypes.c_void_p, wintypes.ULONG]
_advapi.TraceSetInformation.restype = wintypes.ULONG
_advapi.EnableTraceEx2.argtypes = [
    ctypes.c_ulonglong, ctypes.POINTER(Guid), wintypes.ULONG, ctypes.c_ubyte,
    ctypes.c_ulonglong, ctypes.c_ulonglong, wintypes.ULONG,
    ctypes.POINTER(EnableTraceParameters)]
_advapi.EnableTraceEx2.restype = wintypes.ULONG


_kernel = ctypes.WinDLL("kernel32", use_last_error=True)
_kernel.QueryPerformanceFrequency.argtypes = [ctypes.POINTER(ctypes.c_longlong)]
_kernel.QueryPerformanceFrequency.restype = wintypes.BOOL
for _name in ("GetProcessTimes", "GetThreadTimes"):
    _function = getattr(_kernel, _name)
    _function.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
    _function.restype = wintypes.BOOL


def clock_snapshot():
    before = time.perf_counter()
    utc = datetime.now(timezone.utc).isoformat()
    after = time.perf_counter()
    anchor = (before + after) / 2
    frequency = ctypes.c_longlong()
    available = _kernel.QueryPerformanceFrequency(ctypes.byref(frequency)) and frequency.value > 0
    valid = math.isfinite(anchor) and math.isfinite(after - before) and after >= before
    return {"utc_anchor": utc, "perf_counter_anchor_s": anchor if valid else None,
            "anchor_uncertainty_ms": (after - before) * 500 if valid else None,
            "qpc_frequency_hz": frequency.value if available else None,
            "qpc_ticks": round(anchor * frequency.value) if available and valid else None,
            "status": "available" if available and valid else "clock_unavailable"}


def _native_times(handle, function):
    values = [wintypes.FILETIME() for _ in range(4)]
    if not function(int(handle), *(ctypes.byref(value) for value in values)):
        raise ctypes.WinError(ctypes.get_last_error())
    return tuple(value.dwHighDateTime << 32 | value.dwLowDateTime for value in values)


def process_creation_time(handle):
    return _native_times(handle, _kernel.GetProcessTimes)[0]


class ProcessEntry(ctypes.Structure):
    _fields_ = [(name, kind) for name, kind in (
        ("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD),
        ("pid", wintypes.DWORD), ("heap", ctypes.c_size_t),
        ("module", wintypes.DWORD), ("threads", wintypes.DWORD),
        ("parent_pid", wintypes.DWORD), ("priority", wintypes.LONG),
        ("flags", wintypes.DWORD), ("name", ctypes.c_wchar * 260))]


class ThreadEntry(ctypes.Structure):
    _fields_ = [(name, kind) for name, kind in (
        ("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD),
        ("tid", wintypes.DWORD), ("pid", wintypes.DWORD),
        ("priority", wintypes.LONG), ("delta", wintypes.LONG),
        ("flags", wintypes.DWORD))]


_kernel.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
_kernel.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
_kernel.CloseHandle.argtypes = [wintypes.HANDLE]
_kernel.CloseHandle.restype = wintypes.BOOL
_kernel.GetProcessIdOfThread.argtypes = [wintypes.HANDLE]
_kernel.GetProcessIdOfThread.restype = wintypes.DWORD
for _prefix, _entry in (("Process", ProcessEntry), ("Thread", ThreadEntry)):
    for _suffix in ("First", "Next"):
        _function = getattr(_kernel, _prefix + "32" + _suffix + ("W" if _prefix == "Process" else ""))
        _function.argtypes = [wintypes.HANDLE, ctypes.POINTER(_entry)]
        _function.restype = wintypes.BOOL


def _snapshot_entries(handle, entry_type, prefix):
    entry = entry_type()
    entry.dwSize = ctypes.sizeof(entry)
    suffix = "W" if prefix == "Process" else ""
    first = getattr(_kernel, prefix + "32First" + suffix)
    following = getattr(_kernel, prefix + "32Next" + suffix)
    success = first(handle, ctypes.byref(entry))
    while success:
        yield {name: getattr(entry, name) for name, _ in entry_type._fields_}
        success = following(handle, ctypes.byref(entry))
    error = ctypes.get_last_error()
    if error != 18:  # ERROR_NO_MORE_FILES
        raise ctypes.WinError(error)


def capture_identities(process_ids):
    """Bounded, post-flush identity evidence; never read paths or thread descriptions."""
    selected = list(dict.fromkeys(pid for pid in process_ids if type(pid) is int and pid > 0))[:6]
    began = time.perf_counter()
    result = {"status": "available", "clock": clock_snapshot(), "processes": [], "selected_pids": selected,
              "max_threads_per_process": 64, "max_thread_probes_per_process": 256}
    handle = _kernel.CreateToolhelp32Snapshot(0x6, 0)
    if handle == ctypes.c_void_p(-1).value:
        error = ctypes.get_last_error()
        logging.warning("Stall identity snapshot unavailable: %s", error)
        return dict(result, status="snapshot_unavailable", error=error)
    try:
        processes = {row["pid"]: row for row in _snapshot_entries(handle, ProcessEntry, "Process")}
        threads = {pid: [] for pid in selected}
        counts = {pid: 0 for pid in selected}
        for row in _snapshot_entries(handle, ThreadEntry, "Thread"):
            pid = row["pid"]
            if pid in threads:
                counts[pid] += 1
                if len(threads[pid]) < 256:
                    threads[pid].append(row["tid"])
    except OSError as error:
        logging.warning("Stall identity enumeration failed: %s", error)
        return dict(result, status="snapshot_failed", error=str(error))
    finally:
        _kernel.CloseHandle(handle)

    identities = {}

    def process(pid):
        if pid in identities:
            return identities[pid]
        entry = processes.get(pid)
        row = {"pid": pid, "status": "exited" if entry is None else "unavailable"}
        identities[pid] = row
        if entry is not None:
            row.update(name=os.path.basename(entry["name"]), parent_pid=entry["parent_pid"])
            try:
                native = win32api.OpenProcess(0x1000, False, pid)
                try:
                    row.update(status="available", created_filetime_100ns=process_creation_time(native))
                finally:
                    native.Close()
            except (OSError, pywintypes.error) as error:
                row["error"] = getattr(error, "winerror", None) or str(error)[:64]
        return row

    for pid in selected:
        row = process(pid)
        captured = []
        for tid in threads[pid]:
            thread = {"tid": tid, "status": "unavailable"}
            try:
                native = win32api.OpenThread(0x0800, False, tid)
                try:
                    owner = _kernel.GetProcessIdOfThread(int(native))
                    if not owner:
                        raise ctypes.WinError(ctypes.get_last_error())
                    if owner != pid:
                        thread["status"] = "owner_changed"
                    else:
                        created, _, kernel, user = _native_times(native, _kernel.GetThreadTimes)
                        thread.update(status="available", created_filetime_100ns=created,
                                      lifetime_cpu_100ns=kernel + user)
                finally:
                    native.Close()
            except (OSError, pywintypes.error) as error:
                thread["error"] = getattr(error, "winerror", None) or str(error)[:64]
            captured.append(thread)
        captured.sort(key=lambda t: (-t.get("lifetime_cpu_100ns", 0), t["tid"]))
        row.update(threads=captured[:64], observed_thread_count=counts[pid],
                   threads_truncated=counts[pid] > 64, thread_scan_truncated=counts[pid] > 256)
        child = row
        for _ in range(3):
            parent_pid = child.get("parent_pid")
            if not parent_pid or parent_pid == child["pid"]:
                break
            parent = process(parent_pid)
            if ("created_filetime_100ns" not in parent or "created_filetime_100ns" not in child):
                child["parent_status"] = "unverified"
                break
            if parent["created_filetime_100ns"] > child["created_filetime_100ns"]:
                child["parent_status"] = "reused_pid"
                break
            child["parent_status"] = "verified_lifetime"
            child = parent
    result["processes"] = list(identities.values())
    result["capture_wall_ms"] = round((time.perf_counter() - began) * 1000, 2)
    for row in sorted(result["processes"], key=lambda r: len(r.get("threads", [])), reverse=True):
        if len(json.dumps(result, separators=(",", ":")).encode("utf-8")) <= 128 * 1024:
            break
        row["threads"] = []
        row["threads_truncated"] = True
        result["size_truncated"] = True
    return result


def properties(path=None, *, starting=False):
    buf = TraceBuffer()
    p = buf.properties
    p.Wnode.BufferSize = ctypes.sizeof(buf)
    p.Wnode.Flags = 0x00020000  # WNODE_FLAG_TRACED_GUID
    p.LoggerNameOffset = TraceBuffer.logger_name.offset
    if path is not None:
        if len(path) >= 1024:
            raise OSError("ETW output path exceeds 1023 characters")
        p.LogFileNameOffset = TraceBuffer.file_name.offset
        buf.file_name = path
    if starting:
        p.Wnode.ClientContext = 1  # QPC, like Python's perf_counter on Windows
        p.BufferSize = BUFFER_KIB
        p.MinimumBuffers = p.MaximumBuffers = BUFFER_COUNT
        p.LogFileMode = LOG_MODE
        p.EnableFlags = ENABLE_FLAGS
    return buf


@contextmanager
def profiling_privilege():
    token = win32security.OpenProcessToken(
        win32api.GetCurrentProcess(), win32con.TOKEN_QUERY | win32con.TOKEN_ADJUST_PRIVILEGES)
    previous = None
    try:
        luid = win32security.LookupPrivilegeValue(None, "SeSystemProfilePrivilege")
        previous = win32security.AdjustTokenPrivileges(
            token, False, [(luid, win32con.SE_PRIVILEGE_ENABLED)])
        yield
    finally:
        try:
            if previous is not None:
                win32security.AdjustTokenPrivileges(token, False, previous)
        finally:
            token.Close()


def check(code):
    if code:
        raise ctypes.WinError(code)


class EventDescriptor(ctypes.Structure):
    _fields_ = [("Id", wintypes.USHORT), ("Version", ctypes.c_ubyte),
                ("Channel", ctypes.c_ubyte), ("Level", ctypes.c_ubyte),
                ("Opcode", ctypes.c_ubyte), ("Task", wintypes.USHORT),
                ("Keyword", ctypes.c_ulonglong)]


class EventHeader(ctypes.Structure):
    _fields_ = [("Size", wintypes.USHORT), ("HeaderType", wintypes.USHORT),
                ("Flags", wintypes.USHORT), ("EventProperty", wintypes.USHORT),
                ("ThreadId", wintypes.ULONG), ("ProcessId", wintypes.ULONG),
                ("TimeStamp", ctypes.c_longlong), ("ProviderId", Guid),
                ("EventDescriptor", EventDescriptor), ("ProcessorTime", ctypes.c_ulonglong),
                ("ActivityId", Guid)]


class EventRecord(ctypes.Structure):
    _fields_ = [("EventHeader", EventHeader), ("BufferContext", ctypes.c_ubyte * 4),
                ("ExtendedDataCount", wintypes.USHORT), ("UserDataLength", wintypes.USHORT),
                ("ExtendedData", ctypes.c_void_p), ("UserData", ctypes.c_void_p),
                ("UserContext", ctypes.c_void_p)]


class TraceLogHeader(ctypes.Structure):
    _fields_ = [(name, wintypes.ULONG) for name in
                ("BufferSize", "Version", "ProviderVersion", "NumberOfProcessors")] + [
                ("EndTime", ctypes.c_longlong)] + [
                (name, wintypes.ULONG) for name in
                ("TimerResolution", "MaximumFileSize", "LogFileMode", "BuffersWritten")] + [
                ("Instance", ctypes.c_ubyte * 16), ("LoggerName", ctypes.c_void_p),
                ("LogFileName", ctypes.c_void_p), ("TimeZone", ctypes.c_ubyte * 172),
                ("BootTime", ctypes.c_longlong), ("PerfFreq", ctypes.c_longlong),
                ("StartTime", ctypes.c_longlong), ("ReservedFlags", wintypes.ULONG),
                ("BuffersLost", wintypes.ULONG)]


class TraceLogFile(ctypes.Structure):
    pass


_EventCallback = ctypes.WINFUNCTYPE(None, ctypes.POINTER(EventRecord))
_BufferCallback = ctypes.WINFUNCTYPE(wintypes.ULONG, ctypes.POINTER(TraceLogFile))
TraceLogFile._fields_ = [
    ("LogFileName", wintypes.LPWSTR), ("LoggerName", wintypes.LPWSTR),
    ("CurrentTime", ctypes.c_longlong), ("BuffersRead", wintypes.ULONG),
    ("ProcessTraceMode", wintypes.ULONG), ("CurrentEvent", ctypes.c_ubyte * 88),
    ("LogfileHeader", TraceLogHeader), ("BufferCallback", _BufferCallback),
    ("BufferSize", wintypes.ULONG), ("Filled", wintypes.ULONG), ("EventsLost", wintypes.ULONG),
    ("EventRecordCallback", _EventCallback), ("IsKernelTrace", wintypes.ULONG),
    ("Context", ctypes.c_void_p)]
_advapi.OpenTraceW.argtypes = [ctypes.POINTER(TraceLogFile)]
_advapi.OpenTraceW.restype = ctypes.c_ulonglong
_advapi.ProcessTrace.argtypes = [ctypes.POINTER(ctypes.c_ulonglong), wintypes.ULONG,
                               ctypes.c_void_p, ctypes.c_void_p]
_advapi.ProcessTrace.restype = wintypes.ULONG
_advapi.CloseTrace.argtypes = [ctypes.c_ulonglong]
_advapi.CloseTrace.restype = wintypes.ULONG


def trace_quality(path, event_time, duration_ms, hook_tid=None, required_end_s=None):
    """Bounded offline ETL scan. Event bounds are not proof of continuous coverage."""
    frequency = clock_snapshot().get("qpc_frequency_hz")
    if not frequency:
        return {"status": "unavailable", "error": "Native QPC frequency unavailable"}
    first = event_time - duration_ms / 1000
    last = event_time if required_end_s is None else required_end_s
    bounds = {}
    hook = {"switch_ins_before_trigger": 0, "ready_events_before_trigger": 0}
    count = 0
    interrupted = False
    callback_error = None
    began = time.perf_counter()

    @_EventCallback
    def consume(pointer):
        nonlocal count, interrupted, callback_error
        try:
            count += 1
            if count > 2_000_000 or time.perf_counter() - began > 5:
                interrupted = True
                return
            record = pointer.contents
            header = record.EventHeader
            if bytes(header.ProviderId) != bytes(THREAD_GUID):
                return
            opcode = header.EventDescriptor.Opcode
            at = header.TimeStamp / frequency
            if opcode == 36:
                cpu = record.BufferContext[0]
                if header.Flags & 0x200:  # EVENT_HEADER_FLAG_PROCESSOR_INDEX
                    cpu |= record.BufferContext[1] << 8
                span = bounds.setdefault(cpu, [at, at, 0])
                span[0], span[1], span[2] = min(span[0], at), max(span[1], at), span[2] + 1
            if hook_tid and at <= event_time and record.UserData and record.UserDataLength >= 4:
                tid = ctypes.cast(record.UserData, ctypes.POINTER(wintypes.ULONG))[0]
                if tid == hook_tid:
                    if opcode == 36:
                        hook["switch_ins_before_trigger"] += 1
                    elif opcode == 50:
                        hook["ready_events_before_trigger"] += 1
        except (ValueError, TypeError, OSError) as error:
            callback_error = type(error).__name__
            interrupted = True

    @_BufferCallback
    def progress(_pointer):
        nonlocal interrupted
        interrupted = interrupted or time.perf_counter() - began > 5
        return 0 if interrupted else 1

    log = TraceLogFile()
    log.LogFileName = os.path.abspath(path)
    log.ProcessTraceMode = 0x10001000  # EVENT_RECORD | RAW_TIMESTAMP (native QPC).
    log.EventRecordCallback = consume
    log.BufferCallback = progress
    handle = ctypes.c_ulonglong(_advapi.OpenTraceW(ctypes.byref(log)))
    if handle.value == 0xffffffffffffffff:
        return {"status": "unavailable", "error": str(ctypes.WinError(ctypes.get_last_error()))}
    try:
        if log.LogfileHeader.PerfFreq != frequency:
            return {"status": "unavailable", "error": "ETL QPC frequency does not match this host"}
        if log.LogfileHeader.ReservedFlags != 1:
            return {"status": "unavailable", "error": "ETL timestamps are not QPC"}
        code = _advapi.ProcessTrace(ctypes.byref(handle), 1, None, None)
        if code not in (0, 1223):
            check(code)
        processors = log.LogfileHeader.NumberOfProcessors
        # Older than the session start is not a retention failure, but remains
        # insufficient evidence for the requested incident interval.
        spans = [{"cpu": cpu, "first_switch_offset_ms": round((lo - event_time) * 1000, 3),
                  "last_switch_offset_ms": round((hi - event_time) * 1000, 3),
                  "switch_events": n, "bounds_cover_incident": lo <= first and hi >= last}
                 for cpu, (lo, hi, n) in sorted(bounds.items())]
        covering = sum(row["bounds_cover_incident"] for row in spans)
        return {"status": "partial_scan" if interrupted or code == 1223 else "scanned",
                "error": callback_error, "events_scanned": count,
                "scan_duration_ms": round((time.perf_counter() - began) * 1000, 1),
                "required_start_offset_ms": -duration_ms,
                "required_end_offset_ms": round((last - event_time) * 1000, 3),
                "processor_count": processors, "cpus_with_switches": len(spans),
                "cpus_with_incident_bounds": covering, "per_cpu": spans,
                "hook_thread": hook,
                "incident_bounds": ("unknown_partial_scan" if interrupted or code == 1223 else
                                    "all_cpu_bounds_cover" if processors > 0 and covering == processors
                                    else "insufficient"),
                "limitation": "Per-CPU first/last CSwitch bounds only; not continuous coverage or causality. "
                              "Idle CPUs may have no switches. Zero ETW losses do not prove retained history. "
                              "Partial scans leave incident coverage unknown."}
    except OSError as error:
        return {"status": "unavailable", "error": str(error)}
    finally:
        code = _advapi.CloseTrace(handle)
        if code:
            logging.error("ETL quality reader CloseTrace failed: %s", code)


class LightEtwRecorder:
    """Own only our named session; never take over WPR or another app instance."""

    def __init__(self):
        self.handle = ctypes.c_ulonglong()
        self.lock = threading.Lock()
        self.status = "not_started"
        self.error = None
        self.started = None
        self.stacks_enabled = False
        self.memory_bytes = BUFFER_KIB * BUFFER_COUNT * 1024
        self.bytes_written = 0

    def _failed(self, operation, error):
        self.status = operation + "_failed"
        self.error = str(error)
        logging.error("ETW %s failed: %s", operation, error)

    def start(self):
        with self.lock:
            if self.handle.value:
                return
            self.stacks_enabled = False
            self.started = None
            try:
                buf = properties(starting=True)
                handle = ctypes.c_ulonglong()
                with profiling_privilege():
                    check(_advapi.StartTraceW(
                        ctypes.byref(handle), SESSION_NAME, ctypes.byref(buf.properties)))
                    self.handle = handle
                    atexit.register(self.stop)
                    events = (ClassicEventId * len(STACK_EVENTS))(
                        *(ClassicEventId(THREAD_GUID, opcode) for _, opcode in STACK_EVENTS))
                    check(_advapi.TraceSetInformation(
                        self.handle, 3, ctypes.byref(events), ctypes.sizeof(events)))
                    self.stacks_enabled = True
                self.started = time.perf_counter()
                self.memory_bytes = (buf.properties.BufferSize *
                                     buf.properties.NumberOfBuffers * 1024)
                self.status, self.error = "recording", None
            except (OSError, pywintypes.error) as error:
                self._failed("start", error)
                try:
                    self._stop_owned_session()
                except (OSError, pywintypes.error) as cleanup_error:
                    logging.error("ETW start cleanup failed: %s", cleanup_error)
                    self.error += "; cleanup failed: " + str(cleanup_error)

    def report(self):
        return {"status": self.status, "error": self.error, "session_name": SESSION_NAME,
                "profile": PROFILE, "enable_flags": ENABLE_FLAGS,
                "stack_walk_events": [name for name, _ in STACK_EVENTS],
                "stack_walks_enabled": self.stacks_enabled,
                "filename_mappings": True,
                "rundown": "Primary ring saved first; identity rundown saved in a separate companion ETL",
                "clock": "QPC", "buffer_bytes": self.memory_bytes,
                "session_start_perf_counter_s": self.started,
                "trace_budget_bytes": TRACE_BUDGET_BYTES, "bytes_written": self.bytes_written,
                "history": "Memory ring; duration is not guaranteed. Zero losses do not prove retained prehistory.",
                "input_providers": "No HID/USB/Bluetooth ETW providers; see independent Raw Input evidence"}

    def _capture_rundown(self):
        # TRACEHANDLE routes system-provider capture-state to our session only.
        descriptor = EventFilterDescriptor(
            ctypes.addressof(self.handle), ctypes.sizeof(self.handle), 0x80000002)
        params = EnableTraceParameters(
            Version=2, EnableFilterDesc=ctypes.pointer(descriptor), FilterDescCount=1)
        # CAPTURE_STATE with keyword 2 requests DCEnd identity rundown.
        check(_advapi.EnableTraceEx2(
            self.handle, ctypes.byref(SYSTEM_TRACE_GUID), 2, 0, 2, 0, 5000,
            ctypes.byref(params)))

    def snapshot(self, path, event_time, cutoff=None):
        with self.lock:
            report = self.report()
            report["trigger_perf_counter_s"] = event_time
            report["requested_end_perf_counter_s"] = cutoff
            if not self.handle.value or not self.stacks_enabled:
                return report
            try:
                with profiling_privilege():
                    report["clock_anchor"] = clock_snapshot()
                    began = time.perf_counter()
                    primary = self._flush(path)
                    report.update(primary, status="saved", error=None,
                                  snapshot_begin_perf_counter_s=began,
                                  snapshot_delay_ms=round((began - event_time) * 1000, 1))
                    companion_path = os.path.splitext(path)[0] + ".identity.etl"
                    rundown_began = time.perf_counter()
                    try:
                        self._check_space(companion_path)
                        self._capture_rundown()
                        report["rundown_status"] = "requested"
                        report["identity_trace"] = self._flush(companion_path)
                    except (OSError, pywintypes.error) as error:
                        warning = "ETW identity companion failed: " + str(error)
                        logging.error("%s", warning)
                        report.update(rundown_status="failed", rundown_error=str(error))
                        report.update(status="saved_with_warnings", error=warning)
                    report["rundown_duration_ms"] = round((time.perf_counter() - rundown_began) * 1000, 1)
                report.update(snapshot_end_perf_counter_s=time.perf_counter(),
                              bytes_written=self.bytes_written)
                self.status, self.error = "recording", report["error"]
            except (OSError, pywintypes.error) as error:
                self._failed("snapshot", error)
                report.update(status=self.status, error=self.error)
            return report

    def _check_space(self, path):
        # Reserve one full ring plus a buffer for ETL headers and flush-time events.
        reservation = self.memory_bytes + 4 * 1024 * 1024
        if self.bytes_written + reservation > TRACE_BUDGET_BYTES:
            raise OSError("ETW session disk budget reached; JSON and Raw Input capture continue")
        if shutil.disk_usage(os.path.dirname(os.path.abspath(path))).free < MIN_FREE_BYTES + reservation:
            raise OSError("Insufficient free disk space for ETW; JSON and Raw Input capture continue")
        if os.path.exists(path):
            raise OSError("Refusing to overwrite an existing ETL")

    def _flush(self, path):
        self._check_space(path)
        buf = properties(os.path.abspath(path))
        began = time.perf_counter()
        try:
            check(_advapi.ControlTraceW(self.handle, None, ctypes.byref(buf.properties), 3))
        finally:
            if os.path.isfile(path):
                self.bytes_written += os.path.getsize(path)
        size = os.path.getsize(path)
        if not size:
            raise OSError("ETW flush produced an empty trace")
        p = buf.properties
        return {"file": os.path.basename(path), "size_bytes": size,
                "flush_begin_perf_counter_s": began, "flush_end_perf_counter_s": time.perf_counter(),
                "events_lost": p.EventsLost, "log_buffers_lost": p.LogBuffersLost,
                "buffers_written": p.BuffersWritten,
                "buffer_bytes": p.BufferSize * p.NumberOfBuffers * 1024}

    def _stop_owned_session(self):
        if not self.handle.value:
            return
        buf = properties()
        with profiling_privilege():
            code = _advapi.ControlTraceW(
                self.handle, None, ctypes.byref(buf.properties), 1)
            if code != 4201:  # Session already gone.
                check(code)
        self.handle.value = 0
        atexit.unregister(self.stop)

    def stop(self):
        with self.lock:
            if not self.handle.value:
                return
            try:
                self._stop_owned_session()
                if self.error is None:
                    self.status = "stopped"
            except (OSError, pywintypes.error) as error:
                self._failed("stop", error)
