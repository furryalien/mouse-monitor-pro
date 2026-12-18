"""Opt-in, memory-only system ETW wait-stack recorder for suspected input stalls."""
import atexit
from collections import Counter, deque
import ctypes
from ctypes import wintypes
from contextlib import contextmanager
from datetime import datetime, timezone
import json
import hashlib
import logging
import math
import os
from pathlib import Path
import re
import shutil
import struct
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
STACK_GUID = Guid.parse("def2fe46-7bd6-4b80-bd94-f57fe20d0ce3")
SYSTEM_TRACE_GUID = Guid.parse("9e814aad-3204-11d2-9a82-006008a86939")
STACK_EVENTS = (("Thread/CSwitch", 36), ("Dispatcher/ReadyThread", 50))
LOG_MODE = 0x02000400  # SYSTEM_LOGGER_MODE | BUFFERING_MODE
SESSION_NAME = "MouseMonitorPro.StallTrace"
BUFFER_KIB = 64
BUFFER_COUNT = 2048
TRACE_BUDGET_BYTES = 1024 * 1024 * 1024
MIN_FREE_BYTES = 512 * 1024 * 1024


class IncidentStorage:
    """Rotate only completed, unchanged bundles with explicit ownership receipts."""

    def __init__(self, mode="rotate"):
        if mode not in ("rotate", "preserve"):
            raise ValueError("invalid ETW retention mode")
        self.mode = mode
        self.lock = threading.Lock()
        self.pending = {}
        self.rotated = 0

    @staticmethod
    def _regular(path):
        info = path.lstat()
        return (path.is_file() and not path.is_symlink() and
                not getattr(info, "st_file_attributes", 0) & 0x400)

    @staticmethod
    def _hash(path):
        with path.open("rb") as source:
            return hashlib.file_digest(source, "sha256").hexdigest()

    def _bundle(self, manifest, verify_hashes=False):
        if not self._regular(manifest) or manifest.stat().st_size > 8192:
            raise ValueError("invalid ownership receipt")
        data = json.loads(manifest.read_text(encoding="utf-8"))
        stem = manifest.name.removesuffix(".capture.json")
        if (not isinstance(data, dict) or
                not re.fullmatch(r"stall_\d{8}_\d{6}_\d{6}Z(?:_\d+)?", stem) or
                data.get("schema") != "MouseMonitorPro.capture/v1" or
                not isinstance(data.get("files"), list) or not 1 <= len(data["files"]) <= 4):
            raise ValueError("invalid bundle")
        allowed = {stem + suffix for suffix in (".etl", ".post.etl", ".identity.etl", ".json")}
        seen, files = set(), []
        for row in data["files"]:
            name = row["file"]
            if name not in allowed or name in seen:
                raise ValueError("invalid bundle member")
            seen.add(name)
            path = manifest.parent / name
            if (not self._regular(path) or path.stat().st_size != row["size_bytes"] or
                    (verify_hashes and self._hash(path) != row["sha256"])):
                raise ValueError("bundle changed since capture")
            files.append(path)
        if stem + ".json" not in seen:
            raise ValueError("unfinished bundle")
        return files

    def prepare(self, path, reservation, *, allow_rotation=True):
        path = Path(path).absolute()
        with self.lock:
            if (path.parent.is_symlink() or getattr(path.parent.stat(), "st_file_attributes", 0) & 0x400 or
                    os.path.normcase(str(path.parent.resolve())) != os.path.normcase(str(path.parent))):
                raise OSError("Refusing ETW storage through a reparse directory")
            if str(path) in self.pending:
                raise OSError("Incident bundle already reserved")
            candidates, used = [], 0
            for manifest in sorted(path.parent.glob("stall_*.capture.json") if self.mode == "rotate" else [],
                                   key=lambda p: p.stat().st_mtime_ns):
                try:
                    files = self._bundle(manifest)
                except (OSError, ValueError, KeyError, TypeError) as error:
                    logging.warning("Retaining unverified ETW bundle %s: %s", manifest.name, error)
                    # Unverified files are never deleted or treated as free budget.
                    used += TRACE_BUDGET_BYTES
                    continue
                size = sum(p.stat().st_size for p in [*files, manifest])
                used += size
                candidates.append((manifest, files, size))
            needed = reservation + sum(self.pending.values())
            free = shutil.disk_usage(path.parent).free
            if self.mode == "rotate":
                if used - sum(size for _, _, size in candidates) + needed > TRACE_BUDGET_BYTES:
                    raise OSError("Unverified or pending bundles exhaust ETW rotation budget")
                while allow_rotation and candidates and (used + needed > TRACE_BUDGET_BYTES or
                                      free < MIN_FREE_BYTES + needed):
                    manifest, files, size = candidates.pop(0)
                    try:
                        self.lock.release()
                        try:
                            self._bundle(manifest, verify_hashes=True)
                        finally:
                            self.lock.acquire()
                            needed = max(needed, reservation + sum(self.pending.values()))
                        self._bundle(manifest)
                    except (OSError, ValueError, KeyError, TypeError) as error:
                        logging.warning("Retaining changed ETW bundle %s: %s", manifest.name, error)
                        continue
                    for member in files:
                        member.unlink()
                    manifest.unlink()
                    used -= size
                    free = shutil.disk_usage(path.parent).free
                    self.rotated += 1
                if used + needed > TRACE_BUDGET_BYTES:
                    raise OSError("ETW rotation budget unavailable; JSON and Raw Input continue")
            if free < MIN_FREE_BYTES + needed:
                raise OSError("Insufficient disk space for complete ETW bundle; JSON and Raw Input continue")
            self.pending[str(path)] = reservation

    def maintain(self, directory, reservation):
        path = Path(directory).absolute() / ".next-incident-reservation"
        self.prepare(path, reservation)
        with self.lock:
            del self.pending[str(path)]

    def complete(self, path, json_path):
        path, json_path = Path(path).absolute(), Path(json_path).absolute()
        with self.lock:
            if str(path) not in self.pending:
                return
            if json_path != path.with_suffix(".json"):
                raise OSError("Incident JSON/ETL names do not match; bundle retained without rotation")
            if not self._regular(json_path):
                raise OSError("Incident JSON is missing or not a regular file")
        members = [path, path.with_suffix(".post.etl"), path.with_suffix(".identity.etl"), json_path]
        rows, fingerprints = [], {}
        for member in members:
            if os.path.lexists(member):
                if not self._regular(member):
                    raise OSError("Refusing non-regular incident member")
                info = member.stat()
                fingerprints[member] = (info.st_size, info.st_mtime_ns, info.st_ino)
                rows.append({"file": member.name, "size_bytes": info.st_size,
                             "sha256": self._hash(member)})
        with self.lock:
            if str(path) not in self.pending:
                return
            for member, fingerprint in fingerprints.items():
                info = member.stat()
                if not self._regular(member) or fingerprint != (info.st_size, info.st_mtime_ns, info.st_ino):
                    raise OSError("Incident member changed during finalization")
            manifest = path.with_suffix(".capture.json")
            with manifest.open("x", encoding="utf-8") as out:
                json.dump({"schema": "MouseMonitorPro.capture/v1", "files": rows}, out)
                out.flush()
                os.fsync(out.fileno())
            del self.pending[str(path)]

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
_kernel.GetPriorityClass.argtypes = [wintypes.HANDLE]
_kernel.GetPriorityClass.restype = wintypes.DWORD
_kernel.GetThreadPriority.argtypes = [wintypes.HANDLE]
_kernel.GetThreadPriority.restype = ctypes.c_int


class GroupAffinity(ctypes.Structure):
    _fields_ = [("mask", ctypes.c_size_t), ("group", wintypes.WORD), ("reserved", wintypes.WORD * 3)]


_kernel.GetThreadGroupAffinity.argtypes = [wintypes.HANDLE, ctypes.POINTER(GroupAffinity)]
_kernel.GetThreadGroupAffinity.restype = wintypes.BOOL
_kernel.GetProcessDefaultCpuSets.argtypes = [
    wintypes.HANDLE, ctypes.POINTER(wintypes.ULONG), wintypes.ULONG, ctypes.POINTER(wintypes.ULONG)]
_kernel.GetProcessDefaultCpuSets.restype = wintypes.BOOL
_kernel.GetThreadSelectedCpuSets.argtypes = _kernel.GetProcessDefaultCpuSets.argtypes
_kernel.GetThreadSelectedCpuSets.restype = wintypes.BOOL


class PowerThrottlingState(ctypes.Structure):
    _fields_ = [(name, wintypes.ULONG) for name in ("Version", "ControlMask", "StateMask")]


for _name in ("GetProcessInformation", "GetThreadInformation"):
    _function = getattr(_kernel, _name)
    _function.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    _function.restype = wintypes.BOOL


def scheduling_policy(handle, *, thread=False):
    """Post-flush policy, not historical scheduling or effective CPU placement."""
    result = {"observed_perf_counter_s": time.perf_counter(), "errors": {}}
    native = int(handle)
    if thread:
        priority = _kernel.GetThreadPriority(native)
        if priority == 0x7fffffff:
            result["errors"]["priority"] = ctypes.get_last_error()
        else:
            result["relative_priority"] = priority
        affinity = GroupAffinity()
        if _kernel.GetThreadGroupAffinity(native, ctypes.byref(affinity)):
            result.update(group=affinity.group, affinity_mask=affinity.mask)
        else:
            result["errors"]["group_affinity"] = ctypes.get_last_error()
    else:
        priority = _kernel.GetPriorityClass(native)
        if priority:
            result["priority_class"] = priority
        else:
            result["errors"]["priority_class"] = ctypes.get_last_error()
    cpus, count = (wintypes.ULONG * 256)(), wintypes.ULONG()
    cpu_query = _kernel.GetThreadSelectedCpuSets if thread else _kernel.GetProcessDefaultCpuSets
    key = "selected_cpu_sets" if thread else "default_cpu_sets"
    if cpu_query(native, cpus, len(cpus), ctypes.byref(count)):
        if count.value <= len(cpus):
            result[key.removesuffix("s") + "_ids"] = list(cpus)[:count.value]
        else:
            result["errors"][key] = "Native count exceeds 256-ID capture limit"
    else:
        result["errors"][key] = ctypes.get_last_error()
        result["required_cpu_set_count"] = count.value
    power = PowerThrottlingState(1, 0, 0)
    query = _kernel.GetThreadInformation if thread else _kernel.GetProcessInformation
    # THREAD_INFORMATION_CLASS.ThreadPowerThrottling=3; ProcessPowerThrottling=4.
    if query(native, 3 if thread else 4, ctypes.byref(power), ctypes.sizeof(power)):
        result["power_throttling"] = {
            "version": power.Version, "control_mask": power.ControlMask, "state_mask": power.StateMask}
    else:
        result["errors"]["power_throttling"] = ctypes.get_last_error()
    result["limitation"] = ("Post-flush requested policy only, not stall-time effective eligibility/QoS. "
                            "CPU-set IDs are not processor indexes; empty selected sets inherit defaults. "
                            "ControlMask/StateMask are raw policy, not measured execution speed.")
    return result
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


def capture_identities(process_ids, thread_ids=()):
    """Bounded, post-flush identity evidence; never read paths or thread descriptions."""
    selected = list(dict.fromkeys(pid for pid in process_ids if type(pid) is int and pid > 0))[:6]
    preferred = set(tid for tid in thread_ids if type(tid) is int and tid > 0)
    began = time.perf_counter()
    result = {"status": "available", "clock": clock_snapshot(), "processes": [], "selected_pids": selected,
              "max_threads_per_process": 64, "max_thread_probes_per_process": 256,
              "preferred_tids": sorted(preferred)[:64]}
    preferred = set(result["preferred_tids"])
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
                elif row["tid"] in preferred:
                    for index in range(len(threads[pid]) - 1, -1, -1):
                        if threads[pid][index] not in preferred:
                            threads[pid][index] = row["tid"]
                            break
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
                    row["scheduling"] = scheduling_policy(native)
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
                try:
                    native = win32api.OpenThread(0x0840, False, tid)
                except pywintypes.error as error:
                    thread["query_information_access_error"] = error.winerror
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
                        thread["scheduling"] = scheduling_policy(native, thread=True)
                finally:
                    native.Close()
            except (OSError, pywintypes.error) as error:
                thread["error"] = getattr(error, "winerror", None) or str(error)[:64]
            captured.append(thread)
        captured.sort(key=lambda t: (t["tid"] not in preferred, -t.get("lifetime_cpu_100ns", 0), t["tid"]))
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


class SchedulingEvidence:
    """Bounded raw-event index; timestamps/CPU correlation do not prove lock ownership."""

    def __init__(self, first, last, frequency, thread_ids):
        self.first, self.last, self.frequency = first, last, frequency
        self.roles = {}
        for role, tid in list(thread_ids.items())[:16]:
            if type(tid) is int and tid > 0:
                self.roles.setdefault(tid, []).append(str(role)[:32])
        self.events = {tid: deque(maxlen=64) for tid in self.roles}
        self.retained_keys = Counter()
        self.matched_stacks = {}
        self.post_events = Counter()
        self.last_scheduler = {}
        self.ambiguous_keys = set()
        self.observed = Counter()
        self.schemas = Counter()
        self.schemas_omitted = 0
        self.previous = {}
        self.checked = self.mismatches = self.malformed = self.out_of_order = 0
        self.stacks = deque(maxlen=4096)
        self.stack_count = self.malformed_stacks = 0

    def consume(self, record, cpu):
        header = record.EventHeader
        provider, opcode = bytes(header.ProviderId), header.EventDescriptor.Opcode
        ticks = header.TimeStamp
        at = ticks / self.frequency
        if provider == bytes(STACK_GUID) and opcode == 32:
            if record.UserData and record.UserDataLength >= 16:
                prefix = ctypes.string_at(record.UserData, 16)
                event_ticks, pid, tid = struct.unpack("<QII", prefix)
                if self.first - .25 <= event_ticks / self.frequency <= self.last + .25:
                    width = 4 if header.Flags & 0x20 else 8 if header.Flags & 0x40 else 0
                    if not width or record.UserDataLength == 16 or (record.UserDataLength - 16) % width:
                        self.malformed_stacks += 1
                        return
                    self.stack_count += 1
                    payload = ctypes.string_at(record.UserData + 16,
                                               min(record.UserDataLength - 16, 64 * width))
                    stack = (event_ticks, cpu, pid, tid, width, payload,
                             record.UserDataLength - 16 > len(payload))
                    self.stacks.append(stack)
                    key = (event_ticks, cpu)
                    if self.retained_keys[key]:
                        matches = self.matched_stacks.setdefault(key, [])
                        if len(matches) < 3:
                            matches.append(stack)
            else:
                self.malformed_stacks += 1
            return
        if provider != bytes(THREAD_GUID) or opcode not in (36, 50):
            return
        length = record.UserDataLength
        version = header.EventDescriptor.Version
        schema = f"{opcode}:v{version}:bytes{length}"
        if schema in self.schemas or len(self.schemas) < 64:
            self.schemas[schema] += 1
        else:
            self.schemas_omitted += 1
        # Version 2 has a published MOF. Later versions retain these observed
        # prefix bytes, but state/reason bytes remain raw rather than guessed enums.
        if not record.UserData or length < (24 if opcode == 36 else 8) or version not in (2, 3, 4, 5):
            if self.first <= at <= self.last:
                self.malformed += 1
            return
        payload = ctypes.string_at(record.UserData, min(length, 24))
        key = (ticks, cpu)
        signature = (opcode, version, payload)
        previous_event = self.last_scheduler.get(cpu)
        ambiguous = previous_event is not None and previous_event[0] == ticks and previous_event[1] != signature
        self.last_scheduler[cpu] = (ticks, signature)
        if ambiguous and self.retained_keys[key]:
            self.ambiguous_keys.add(key)
        incoming = struct.unpack_from("<I", payload)[0]
        outgoing = struct.unpack_from("<I", payload, 4)[0] if opcode == 36 else None
        if opcode == 36:
            previous = self.previous.get(cpu)
            if previous and self.first <= at <= self.last:
                if ticks < previous[0]:
                    self.out_of_order += 1
                else:
                    self.checked += 1
                    self.mismatches += previous[1] != outgoing
            self.previous[cpu] = (ticks, incoming)
        if not self.first - .25 <= at <= self.last + .25:
            return
        for tid in {incoming, outgoing} & self.roles.keys():
            row = {"qpc_ticks": ticks, "cpu": cpu, "offset_ms": round((at - self.last) * 1000, 3),
                   "opcode": opcode, "version": version, "payload_prefix_hex": payload.hex(),
                   "new_tid" if opcode == 36 else "readied_tid": incoming}
            if opcode == 36:
                row["old_tid"] = outgoing
                if length >= 16:
                    row.update(new_priority=struct.unpack_from("<b", payload, 8)[0],
                               old_priority=struct.unpack_from("<b", payload, 9)[0],
                               old_wait_reason_byte=payload[12], old_state_byte=payload[14])
            self.observed[tid] += 1
            events = self.events[tid]
            if at > self.last:
                self.post_events[tid] += 1
                if self.post_events[tid] > 2:
                    continue
            limit = 2 if at < self.first else 64
            if len(events) >= limit:
                removed = events.popleft()
                key = (removed["qpc_ticks"], removed["cpu"])
                self.retained_keys[key] -= 1
                if not self.retained_keys[key]:
                    del self.retained_keys[key]
                    self.matched_stacks.pop(key, None)
                    self.ambiguous_keys.discard(key)
            events.append(row)
            self.retained_keys[(ticks, cpu)] += 1
            if ambiguous:
                self.ambiguous_keys.add((ticks, cpu))

    def report(self, event_time, partial):
        indexed = {}
        for events in self.events.values():
            for event in events:
                event["offset_ms"] = round(
                    (event["qpc_ticks"] / self.frequency - event_time) * 1000, 3)
                indexed.setdefault((event["qpc_ticks"], event["cpu"]), []).append(event)
        candidates = set()
        ambiguous = self.ambiguous_keys | {
            key for key, events in indexed.items()
            if len({(event["opcode"], event["version"], event["payload_prefix_hex"]) for event in events}) > 1}
        # Include the recent index for stacks delivered before their scheduler event.
        stacks = list(dict.fromkeys(
            [stack for matches in self.matched_stacks.values() for stack in matches] + list(self.stacks)))
        for ticks, cpu, pid, tid, width, payload, truncated in stacks:
            if (ticks, cpu) in ambiguous:
                continue
            for event in indexed.get((ticks, cpu), []):
                matches = event.setdefault("correlated_stacks", [])
                if len(matches) >= 2:
                    event["stacks_truncated"] = True
                    continue
                matches.append({"pid": pid, "tid": tid, "pointer_bits": width * 8,
                                "addresses": [hex(value[0]) for value in struct.iter_unpack(
                                    "<I" if width == 4 else "<Q", payload)],
                                "frames_truncated": truncated})
                if event["opcode"] == 50 and pid > 0 and tid > 0:
                    candidates.add((pid, tid))
        unknown = partial or self.malformed or self.out_of_order or not self.checked
        result = {
            "continuity": {"status": "partial_scan" if partial else "inconsistent" if self.mismatches
                           else "unknown" if unknown else "consistent",
                           "checked_transitions": self.checked, "tid_mismatches": self.mismatches,
                           "unsupported_or_short_events": self.malformed,
                           "out_of_order_events": self.out_of_order},
            "event_schemas": dict(self.schemas),
            "schema_events_omitted": self.schemas_omitted,
            "ambiguous_timestamp_cpu_keys": len(ambiguous),
            "stack_events_in_window": self.stack_count,
            "malformed_or_unknown_width_stacks": self.malformed_stacks,
            "stack_index_truncated": self.stack_count > len(self.stacks),
            "monitored_threads": [
                {"tid": tid, "roles": self.roles[tid], "observed_events": self.observed[tid],
                 "events_truncated": self.observed[tid] > len(events), "events": list(events)}
                for tid, events in self.events.items()],
            "ready_stack_context_candidates": [{"pid": pid, "tid": tid}
                                               for pid, tid in sorted(candidates)[:32]],
            "limitation": "Raw versioned scheduler prefixes; state/reason bytes need schema validation. "
                          "Stacks correlate by original event QPC and CPU, not proven ownership. "
                          "CSwitch stacks are resumed continuations, not outgoing blocking calls. "
                          "Continuity checks detect some missing records, not all event loss or PID/TID reuse."}
        result["output_truncated"] = False
        if len(json.dumps(result).encode("utf-8")) > 128 * 1024:
            result["output_truncated"] = True
            for thread in result["monitored_threads"]:
                thread["events"] = thread["events"][-8:]
                thread["events_truncated"] = thread["observed_events"] > len(thread["events"])
                for event in thread["events"]:
                    for stack in event.get("correlated_stacks", []):
                        stack["frames_truncated"] |= len(stack["addresses"]) > 16
                        stack["addresses"] = stack["addresses"][:16]
            while len(json.dumps(result).encode("utf-8")) > 128 * 1024:
                for thread in result["monitored_threads"]:
                    thread["events"] = thread["events"][len(thread["events"]) // 2 + 1:]
                    thread["events_truncated"] = thread["observed_events"] > len(thread["events"])
        return result


def trace_quality(path, event_time, duration_ms, hook_tid=None, required_end_s=None, *, thread_ids=None):
    """Bounded offline ETL scan. Event bounds are not proof of continuous coverage."""
    frequency = clock_snapshot().get("qpc_frequency_hz")
    if not frequency:
        return {"status": "unavailable", "error": "Native QPC frequency unavailable"}
    first = event_time - duration_ms / 1000
    last = event_time if required_end_s is None else required_end_s
    targets = dict(thread_ids or {})
    if hook_tid:
        targets.setdefault("hook", hook_tid)
    evidence = SchedulingEvidence(first, last, frequency, targets)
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
            if count > 5_000_000 or (count % 4096 == 0 and time.perf_counter() - began > 20):
                interrupted = True
                return
            record = pointer.contents
            header = record.EventHeader
            cpu = record.BufferContext[0]
            if header.Flags & 0x200:  # EVENT_HEADER_FLAG_PROCESSOR_INDEX
                cpu |= record.BufferContext[1] << 8
            evidence.consume(record, cpu)
            if bytes(header.ProviderId) != bytes(THREAD_GUID):
                return
            opcode = header.EventDescriptor.Opcode
            at = header.TimeStamp / frequency
            if opcode == 36:
                span = bounds.setdefault(cpu, [at, at, 0])
                span[0], span[1], span[2] = min(span[0], at), max(span[1], at), span[2] + 1
            if hook_tid and first <= at <= event_time and record.UserData and record.UserDataLength >= 4:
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
        interrupted = interrupted or time.perf_counter() - began > 20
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
                "requested_pre_window_ms": 30000,
                "cpus_with_full_pre_window_bounds": sum(
                    lo <= event_time - 30 and hi >= event_time for lo, hi, _ in bounds.values()),
                "processor_count": processors, "cpus_with_switches": len(spans),
                "cpus_with_incident_bounds": covering, "per_cpu": spans,
                "hook_thread": hook,
                "events_lost": log.EventsLost, "buffers_lost": log.LogfileHeader.BuffersLost,
                "scheduling": evidence.report(event_time, interrupted or code == 1223),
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

    def __init__(self, retention="rotate"):
        self.handle = ctypes.c_ulonglong()
        self.lock = threading.Lock()
        self.status = "not_started"
        self.error = None
        self.started = None
        self.stacks_enabled = False
        self.memory_bytes = BUFFER_KIB * BUFFER_COUNT * 1024
        self.bytes_written = 0
        self.storage = IncidentStorage(retention)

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
                "retention_mode": self.storage.mode, "rotated_bundles": self.storage.rotated,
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
                for suffix in (".etl", ".identity.etl", ".post.etl", ".json", ".capture.json"):
                    if os.path.lexists(os.path.splitext(path)[0] + suffix):
                        raise OSError("Refusing to overwrite an existing incident bundle")
                # Reserve primary, identity, post-window and JSON together.
                self.storage.prepare(path, self.bundle_reservation(), allow_rotation=False)
                report["bundle_file"] = os.path.basename(path)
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
                              bytes_written=self.bytes_written, rotated_bundles=self.storage.rotated)
                self.status, self.error = "recording", report["error"]
            except (OSError, pywintypes.error) as error:
                self._failed("snapshot", error)
                report.update(status=self.status, error=self.error)
            return report

    def snapshot_post(self, path, event_time):
        deadline = event_time + 5
        time.sleep(max(0, deadline - time.perf_counter()))
        with self.lock:
            report = {"requested_end_perf_counter_s": deadline}
            try:
                if not self.handle.value or not self.stacks_enabled:
                    raise OSError("ETW session stopped before post-window flush")
                with profiling_privilege():
                    report.update(self._flush(os.path.splitext(path)[0] + ".post.etl"), status="saved")
            except (OSError, pywintypes.error) as error:
                self._failed("post_capture", error)
                report.update(status="post_capture_failed", error=str(error))
            return report

    def complete_bundle(self, path, json_path):
        self.storage.complete(path, json_path)
        self.maintain_storage(os.path.dirname(os.path.abspath(path)))

    def bundle_reservation(self):
        return 3 * (self.memory_bytes + 4 * 1024 * 1024) + 2 * 1024 * 1024

    def maintain_storage(self, directory):
        try:
            self.storage.maintain(directory, self.bundle_reservation())
        except OSError as error:
            logging.warning("ETW storage headroom unavailable: %s", error)

    def _check_space(self, path):
        # Reserve one full ring plus a buffer for ETL headers and flush-time events.
        reservation = self.memory_bytes + 4 * 1024 * 1024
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
