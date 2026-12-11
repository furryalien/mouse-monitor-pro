"""Opt-in, memory-only system ETW flight recorder for suspected input stalls."""
import atexit
import ctypes
from ctypes import wintypes
from contextlib import contextmanager
import logging
import os
import threading
import time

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


# Process/thread/image identity, CSwitch/ReadyThread, DPC/ISR, disk start/end,
# and hard faults. No sampled profiling, stack walking, network or file-name I/O.
ENABLE_FLAGS = 0x00002D77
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
        self.memory_bytes = BUFFER_KIB * BUFFER_COUNT * 1024

    def _failed(self, operation, error):
        self.status = operation + "_failed"
        self.error = str(error)
        logging.error("ETW %s failed: %s", operation, error)

    def start(self):
        with self.lock:
            if self.handle.value:
                return
            try:
                buf = properties(starting=True)
                handle = ctypes.c_ulonglong()
                with profiling_privilege():
                    check(_advapi.StartTraceW(
                        ctypes.byref(handle), SESSION_NAME, ctypes.byref(buf.properties)))
                    self.handle = handle
                    atexit.register(self.stop)
                self.started = time.perf_counter()
                self.memory_bytes = (buf.properties.BufferSize *
                                     buf.properties.NumberOfBuffers * 1024)
                self.status, self.error = "recording", None
            except (OSError, pywintypes.error) as error:
                self._failed("start", error)

    def report(self):
        return {"status": self.status, "error": self.error, "session_name": SESSION_NAME,
                "profile": "light-scheduling-v1", "enable_flags": ENABLE_FLAGS,
                "clock": "QPC", "buffer_bytes": self.memory_bytes,
                "session_start_perf_counter_s": self.started,
                "history": "Memory ring; oldest events overwritten. Duration is not guaranteed."}

    def snapshot(self, path, event_time, cutoff=None):
        with self.lock:
            report = self.report()
            report["trigger_perf_counter_s"] = event_time
            report["requested_end_perf_counter_s"] = cutoff
            if not self.handle.value:
                return report
            try:
                # FLUSH accepts the destination for a buffering-mode session.
                # Keep the session running so overlapping incidents retain history.
                with profiling_privilege():
                    buf = properties(os.path.abspath(path))
                    began = time.perf_counter()
                    check(_advapi.ControlTraceW(
                        self.handle, None, ctypes.byref(buf.properties), 3))
                finished = time.perf_counter()
                size = os.path.getsize(path)
                if size == 0:
                    raise OSError("ETW flush produced an empty trace")
                p = buf.properties
                report.update(status="saved", error=None, file=os.path.basename(path),
                              size_bytes=size, snapshot_begin_perf_counter_s=began,
                              snapshot_end_perf_counter_s=finished,
                              snapshot_delay_ms=round((began - event_time) * 1000, 1),
                              events_lost=p.EventsLost, log_buffers_lost=p.LogBuffersLost,
                              buffers_written=p.BuffersWritten,
                              buffer_bytes=p.BufferSize * p.NumberOfBuffers * 1024)
                self.status, self.error = "recording", None
            except (OSError, pywintypes.error) as error:
                self._failed("snapshot", error)
                report.update(status=self.status, error=self.error)
            return report

    def stop(self):
        with self.lock:
            if not self.handle.value:
                return
            try:
                buf = properties()
                with profiling_privilege():
                    code = _advapi.ControlTraceW(
                        self.handle, None, ctypes.byref(buf.properties), 1)
                    if code != 4201:  # Session already gone.
                        check(code)
                self.handle.value = 0
                atexit.unregister(self.stop)
                if self.error is None:
                    self.status = "stopped"
            except (OSError, pywintypes.error) as error:
                self._failed("stop", error)
