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
PROFILE = "wait-stacks-v2"
THREAD_GUID = Guid.parse("3d6fa8d1-fe05-11d0-9dda-00c04fd7ba7c")
SYSTEM_TRACE_GUID = Guid.parse("9e814aad-3204-11d2-9a82-006008a86939")
STACK_EVENTS = (("Thread/CSwitch", 36), ("Dispatcher/ReadyThread", 50))
LOG_MODE = 0x02000400  # SYSTEM_LOGGER_MODE | BUFFERING_MODE
SESSION_NAME = "MouseMonitorPro.StallTrace"
BUFFER_KIB = 64
BUFFER_COUNT = 1024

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
                "rundown": "Process/thread/image/file identity requested before each flush",
                "clock": "QPC", "buffer_bytes": self.memory_bytes,
                "session_start_perf_counter_s": self.started,
                "history": "Memory ring; stacks and rundown shorten history. Duration is not guaranteed."}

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
                # FLUSH accepts the destination for a buffering-mode session.
                # Keep the session running so overlapping incidents retain history.
                with profiling_privilege():
                    buf = properties(os.path.abspath(path))
                    report["clock_anchor"] = clock_snapshot()
                    began = time.perf_counter()
                    rundown_error = None
                    try:
                        self._capture_rundown()
                        report["rundown_status"] = "requested"
                    except (OSError, pywintypes.error) as error:
                        rundown_error = "ETW rundown failed: " + str(error)
                        logging.error("%s", rundown_error)
                        report.update(rundown_status="failed", rundown_error=str(error))
                    flush_began = time.perf_counter()
                    report["rundown_duration_ms"] = round((flush_began - began) * 1000, 1)
                    check(_advapi.ControlTraceW(
                        self.handle, None, ctypes.byref(buf.properties), 3))
                finished = time.perf_counter()
                size = os.path.getsize(path)
                if size == 0:
                    raise OSError("ETW flush produced an empty trace")
                p = buf.properties
                report.update(status="saved_with_warnings" if rundown_error else "saved",
                              error=rundown_error, file=os.path.basename(path),
                              size_bytes=size, snapshot_begin_perf_counter_s=began,
                              flush_begin_perf_counter_s=flush_began,
                              snapshot_end_perf_counter_s=finished,
                              snapshot_delay_ms=round((began - event_time) * 1000, 1),
                              events_lost=p.EventsLost, log_buffers_lost=p.LogBuffersLost,
                              buffers_written=p.BuffersWritten,
                              buffer_bytes=p.BufferSize * p.NumberOfBuffers * 1024)
                self.status, self.error = "recording", rundown_error
            except (OSError, pywintypes.error) as error:
                self._failed("snapshot", error)
                report.update(status=self.status, error=self.error)
            return report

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
