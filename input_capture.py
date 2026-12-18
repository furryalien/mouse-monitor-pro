"""Opt-in mouse Raw Input diagnostics. Importing this module never starts capture.

RawMouseRecorder.start()/stop() return JSON-safe report snapshots. for_incident()
accepts perf_counter seconds (not wall time), exporting 700 trigger-aligned 50 ms
bins over [event_time - 30, event_time + 5). ``end`` clips available evidence,
not the requested window. No waiting for post-trigger input is performed.
Exports keep aggregate counts intact but limit device detail to the two busiest
IDs per bin, with explicit omitted-device totals. report() exports at most the
latest 35 seconds; retention storage and incident queries remain independent.
report(include_bins=False) avoids copying packets or aggregating bins for polling.
merge_incident(initial, current) preserves attributed initial bins evicted before
the current retention boundary. Overlapping bins are replaced, NEVER summed.
Snapshots are cumulative re-queries, not deltas; uncovered intervals stay visible.

This is a same-process Python message thread: the GIL, scheduling, message queue,
coalescing and capture overhead affect observations. Receipt times are Windows
perf_counter/QPC-compatible, NOT hardware timestamps. Message age uses the
32-bit Windows message/tick clock, not the receipt clock. No application hooks,
legacy suppression, device names, paths, serials or position history are used.
"""

from collections import deque
from copy import deepcopy
import ctypes
from ctypes import wintypes as w
import hashlib
import hmac
import math
import secrets
import threading
import time


_WM_INPUT = 0x00FF
_INVALID = 0xFFFFFFFF
_MAX_EXPORT_BINS = 700
_MAX_BIN_DEVICES = 2
_lease = threading.Lock()


class _Device(ctypes.Structure):
    _fields_ = [("page", w.USHORT), ("usage", w.USHORT),
                ("flags", w.DWORD), ("target", w.HWND)]


class _Header(ctypes.Structure):
    _fields_ = [("kind", w.DWORD), ("size", w.DWORD),
                ("device", w.HANDLE), ("wparam", w.WPARAM)]


class _Buttons(ctypes.Structure):
    _fields_ = [("flags", w.USHORT), ("data", w.USHORT)]


class _ButtonUnion(ctypes.Union):
    _fields_ = [("raw", w.ULONG), ("buttons", _Buttons)]


class _Mouse(ctypes.Structure):
    _fields_ = [("flags", w.USHORT), ("buttons", _ButtonUnion),
                ("raw_buttons", w.ULONG), ("x", w.LONG), ("y", w.LONG),
                ("extra", w.ULONG)]


class _Raw(ctypes.Structure):
    _fields_ = [("header", _Header), ("mouse", _Mouse)]


class _MouseInfo(ctypes.Structure):
    _fields_ = [("id", w.DWORD), ("buttons", w.DWORD),
                ("rate", w.DWORD), ("horizontal_wheel", w.BOOL)]


class _InfoUnion(ctypes.Union):
    _fields_ = [("mouse", _MouseInfo), ("padding", w.DWORD * 6)]


class _Info(ctypes.Structure):
    _fields_ = [("size", w.DWORD), ("kind", w.DWORD), ("data", _InfoUnion)]


_WndProc = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, w.HWND, w.UINT, w.WPARAM, w.LPARAM)


class _WindowClass(ctypes.Structure):
    _fields_ = [("size", w.UINT), ("style", w.UINT), ("proc", _WndProc),
                ("class_extra", ctypes.c_int), ("window_extra", ctypes.c_int),
                ("instance", w.HINSTANCE), ("icon", w.HICON), ("cursor", w.HANDLE),
                ("background", w.HBRUSH), ("menu", w.LPCWSTR),
                ("name", w.LPCWSTR), ("small_icon", w.HICON)]


class _NativeError(Exception):
    def __init__(self, operation):
        self.operation = operation
        self.code = ctypes.get_last_error()


class _Native:
    """All window creation, pumping and destruction run on the owning thread."""

    def __init__(self):
        self.u = ctypes.WinDLL("user32", use_last_error=True)
        self.k = ctypes.WinDLL("kernel32", use_last_error=True)
        signatures = {
            "RegisterClassExW": (w.ATOM, [ctypes.POINTER(_WindowClass)]),
            "UnregisterClassW": (w.BOOL, [w.LPCWSTR, w.HINSTANCE]),
            "CreateWindowExW": (w.HWND, [w.DWORD, w.LPCWSTR, w.LPCWSTR, w.DWORD,
                ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                w.HWND, w.HMENU, w.HINSTANCE, w.LPVOID]),
            "DestroyWindow": (w.BOOL, [w.HWND]),
            "DefWindowProcW": (ctypes.c_ssize_t, [w.HWND, w.UINT, w.WPARAM, w.LPARAM]),
            "RegisterRawInputDevices": (w.BOOL, [ctypes.POINTER(_Device), w.UINT, w.UINT]),
            "GetRegisteredRawInputDevices": (w.UINT, [ctypes.POINTER(_Device),
                ctypes.POINTER(w.UINT), w.UINT]),
            "GetRawInputData": (w.UINT, [w.HANDLE, w.UINT, w.LPVOID,
                ctypes.POINTER(w.UINT), w.UINT]),
            "GetRawInputDeviceInfoW": (w.UINT, [w.HANDLE, w.UINT, w.LPVOID,
                ctypes.POINTER(w.UINT)]),
            "GetMessageTime": (w.LONG, []),
            "PeekMessageW": (w.BOOL, [ctypes.POINTER(w.MSG), w.HWND,
                w.UINT, w.UINT, w.UINT]),
            "TranslateMessage": (w.BOOL, [ctypes.POINTER(w.MSG)]),
            "DispatchMessageW": (ctypes.c_ssize_t, [ctypes.POINTER(w.MSG)]),
            "MsgWaitForMultipleObjects": (w.DWORD, [w.DWORD, w.LPVOID,
                w.BOOL, w.DWORD, w.DWORD]),
        }
        for name, (result, args) in signatures.items():
            fn = getattr(self.u, name)
            fn.restype, fn.argtypes = result, args
        self.k.GetModuleHandleW.restype = w.HMODULE
        self.k.GetModuleHandleW.argtypes = [w.LPCWSTR]
        self.k.GetTickCount.restype = w.DWORD
        self.k.GetTickCount.argtypes = []
        self.hwnd = None
        self.atom = 0
        self.registered = False
        self.instance = self.k.GetModuleHandleW(None)
        self.name = "MouseDiagnostics_" + secrets.token_hex(16)

    def registrations(self):
        count = w.UINT(256)
        devices = (_Device * 256)()
        got = self.u.GetRegisteredRawInputDevices(devices, ctypes.byref(count),
                                                 ctypes.sizeof(_Device))
        if got == _INVALID or got > 256:
            raise _NativeError("registration_inventory")
        return [d for d in devices[:got] if (d.page, d.usage) == (1, 2)]

    def open(self, consume, error, cancelled):
        if self.registrations():
            raise _NativeError("mouse_registration_already_exists")

        def callback(hwnd, message, wp, lp):
            if message == _WM_INPUT and not cancelled.is_set():
                try:
                    receipt = time.perf_counter()
                    stamp = self.u.GetMessageTime() & _INVALID
                    age = (self.k.GetTickCount() - stamp) & _INVALID
                    raw = _Raw()
                    size = w.UINT(ctypes.sizeof(raw))
                    got = self.u.GetRawInputData(lp, 0x10000003, ctypes.byref(raw),
                                                ctypes.byref(size), ctypes.sizeof(_Header))
                    if got == _INVALID or got < ctypes.sizeof(_Raw):
                        raise _NativeError("read_mouse_packet")
                    if raw.header.kind == 0 and raw.header.size == got:
                        mouse = raw.mouse
                        flags = mouse.buttons.buttons.flags
                        consume(raw.header.device or 0, receipt,
                                bool(mouse.x or mouse.y or mouse.flags & 1),
                                bool(flags & 0x03FF), bool(flags & 0x0C00),
                                age if age < 0x80000000 else None, self.metadata)
                except Exception as exc:
                    error("packet", exc)
                    cancelled.set()
            return self.u.DefWindowProcW(hwnd, message, wp, lp)

        self.proc = _WndProc(callback)
        wc = _WindowClass()
        wc.size, wc.proc = ctypes.sizeof(wc), self.proc
        wc.instance, wc.name = self.instance, self.name
        self.atom = self.u.RegisterClassExW(ctypes.byref(wc))
        if not self.atom:
            raise _NativeError("register_window_class")
        self.hwnd = self.u.CreateWindowExW(0, self.name, None, 0, 0, 0, 0, 0,
                                          w.HWND(-3), None, self.instance, None)
        if not self.hwnd:
            raise _NativeError("create_message_window")
        if cancelled.is_set():
            return
        device = _Device(1, 2, 0x100, self.hwnd)  # INPUTSINK only; legacy untouched.
        if not self.u.RegisterRawInputDevices(ctypes.byref(device), 1, ctypes.sizeof(device)):
            raise _NativeError("register_mouse")
        self.registered = True

    def metadata(self, handle):
        info = _Info()
        info.size = ctypes.sizeof(info)
        size = w.UINT(info.size)
        got = self.u.GetRawInputDeviceInfoW(handle, 0x2000000B, ctypes.byref(info),
                                           ctypes.byref(size))
        if got == _INVALID or got < ctypes.sizeof(info) or info.kind != 0:
            return {}
        return {"button_count": info.data.mouse.buttons,
                "sample_rate_hz": info.data.mouse.rate}

    def pump(self):
        msg = w.MSG()
        for _ in range(64):
            if not self.u.PeekMessageW(ctypes.byref(msg), None, 0, 0, 1):
                break
            if msg.message == 0x12:
                raise _NativeError("unexpected_thread_quit")
            self.u.TranslateMessage(ctypes.byref(msg))
            self.u.DispatchMessageW(ctypes.byref(msg))
        else:
            # PeekMessage marks queued input as seen: waiting here can sleep even
            # with a backlog. Return so the owner checks cancellation/duration.
            return
        if self.u.MsgWaitForMultipleObjects(0, None, False, 50, 0x04FF) == _INVALID:
            raise _NativeError("message_wait")

    def close(self):
        failures = []
        if self.registered:
            try:
                current = self.registrations()
                if any(d.target == self.hwnd for d in current):
                    device = _Device(1, 2, 1, None)
                    if not self.u.RegisterRawInputDevices(
                            ctypes.byref(device), 1, ctypes.sizeof(device)):
                        raise _NativeError("unregister_mouse")
                elif current:
                    raise _NativeError("mouse_registration_replaced")
            except Exception as exc:
                failures.append(exc)
        if self.hwnd:
            if not self.u.DestroyWindow(self.hwnd):
                failures.append(_NativeError("destroy_owned_window"))
            else:
                self.hwnd = None
        if self.atom:
            if not self.u.UnregisterClassW(self.name, self.instance):
                failures.append(_NativeError("unregister_owned_class"))
        if failures:
            raise failures[0]


class RawMouseRecorder:
    """Explicit, single-use capture session with bounded storage.

    Defaults: 40 seconds history, 65,536 packets, 16 device identities, no
    runtime limit, and 2 seconds per lifecycle wait. start() raises RuntimeError
    on startup failure/timeout or session reuse; stop() raises RuntimeError when
    timely shutdown/native cleanup cannot be confirmed. Earlier capture failures
    remain explicit statuses/errors even when stop() confirms cleanup successfully.
    report() remains available, including capture_may_be_active.
    No background thread exists until start() is explicitly called.
    """

    def __init__(self, *, retention_seconds=40, max_packets=65536, max_devices=16,
                 max_duration=None, wait_timeout=2, _native_factory=_Native):
        bounds = [(retention_seconds, 35, 120), (wait_timeout, .01, 10)]
        if max_duration is not None:
            bounds.append((max_duration, .05, 3600))
        for value, lower, upper in bounds:
            if isinstance(value, bool) or not math.isfinite(value) or not lower <= value <= upper:
                raise ValueError("invalid bounded capture configuration")
        if type(max_packets) is not int or not 1 <= max_packets <= 262144:
            raise ValueError("invalid packet capacity")
        if type(max_devices) is not int or not 1 <= max_devices <= 64:
            raise ValueError("invalid device capacity")
        self._retention, self._capacity, self._device_cap = retention_seconds, max_packets, max_devices
        self._duration, self._wait = max_duration, wait_timeout
        self._factory = _native_factory
        self._lock, self._control = threading.Lock(), threading.Lock()
        self._cancel, self._ready = threading.Event(), threading.Event()
        self._packets = deque()
        self._devices = {}
        self._secret = secrets.token_bytes(32)
        self._session_id = secrets.token_hex(16)
        self._thread = self._native = None
        self._native_thread_id = None
        self._started = self._stopped = None
        self._status = "not_started"
        self._errors = deque(maxlen=16)
        self._error_count = self._expired = self._overflow = self._device_dropped = 0
        self._lost_through = None
        self._reason = None

    def _error(self, phase, exc):
        # Never stringify exceptions: native/test errors may embed sensitive data.
        with self._lock:
            self._error_count += 1
            self._errors.append({"phase": phase,
                                 "operation": exc.operation if isinstance(exc, _NativeError) else "internal",
                                 "winerror": exc.code if isinstance(exc, _NativeError) else None})
            if phase == "packet":
                self._status = "capture_failed"

    def start(self):
        with self._control:
            if self._thread is not None or self._status != "not_started":
                raise RuntimeError("recorder sessions are single-use")
            with self._lock:
                self._status = "starting"
            self._thread = threading.Thread(target=self._run, name="MouseRawInput", daemon=True)
            self._thread.start()
            if not self._ready.wait(self._wait):
                self._cancel.set()
                self._thread.join(self._wait)
                with self._lock:
                    self._status = "startup_timeout"
                raise RuntimeError("Raw Input startup timed out; inspect report and call stop")
            if self._status != "running":
                self._thread.join(self._wait)
                raise RuntimeError("Raw Input startup failed; inspect report")
            return self.report()

    def _run(self):
        with self._lock:
            self._native_thread_id = threading.get_native_id()
        acquired = _lease.acquire(False)
        try:
            if not acquired:
                raise RuntimeError("capture already owned")
            self._native = self._factory()
            self._native.open(self._consume, self._error, self._cancel)
            with self._lock:
                if not self._cancel.is_set():
                    self._started = time.perf_counter()
                    self._status = "running"
            self._ready.set()
            while not self._cancel.is_set():
                if self._duration is not None and time.perf_counter() - self._started >= self._duration:
                    self._reason = "duration_limit"
                    break
                self._native.pump()
        except Exception as exc:
            self._error("startup" if self._started is None else "message_loop", exc)
            with self._lock:
                self._status = "startup_failed" if self._started is None else "capture_failed"
        finally:
            self._cancel.set()
            if self._native is not None:
                try:
                    self._native.close()
                except Exception as exc:
                    self._error("shutdown", exc)
                    with self._lock:
                        self._status = "shutdown_failed"
            with self._lock:
                self._stopped = time.perf_counter()
                if self._status in ("running", "starting", "stop_timeout", "stopping"):
                    self._status = "stopped"
            if acquired:
                _lease.release()
            self._ready.set()

    def stop(self):
        with self._control:
            if self._thread is None:
                return self.report()
            self._cancel.set()
            self._reason = self._reason or "requested"
            # The owned loop polls cancellation every <=50 ms when responsive.
            # Do not post to a HWND that could be concurrently destroyed/reused.
            self._thread.join(self._wait)
            if self._thread.is_alive():
                with self._lock:
                    self._status = "stop_timeout"
                raise RuntimeError("Raw Input thread still active; shutdown NOT confirmed")
            result = self.report()
            if result["status"] == "shutdown_failed":
                raise RuntimeError("Raw Input native cleanup failed; inspect report")
            return result


    def _prune(self, now):
        while self._packets and self._packets[0][0] < now - self._retention:
            self._packets.popleft()
            self._expired += 1

    def _consume(self, handle, receipt, movement, button, wheel, age, metadata):
        if self._cancel.is_set():
            return
        token = hmac.new(self._secret, str(handle).encode("ascii"), hashlib.sha256).digest()
        with self._lock:
            if self._status != "running":
                return
            device = self._devices.get(token)
            if device is None:
                if len(self._devices) >= self._device_cap:
                    self._device_dropped += 1
                    return
        if device is None:
            safe = metadata(handle) if handle else {}
            with self._lock:
                device = {"device_id": secrets.token_hex(8), "transport": "unknown",
                          "button_count": None, "sample_rate_hz": None}
                for key, limit in (("button_count", 128), ("sample_rate_hz", 100000)):
                    value = safe.get(key)
                    if type(value) is int and 0 < value <= limit:
                        device[key] = value
                self._devices[token] = device
        with self._lock:
            if self._cancel.is_set() or self._status != "running":
                return
            self._prune(receipt)
            if len(self._packets) == self._capacity:
                self._lost_through = self._packets.popleft()[0]
                self._overflow += 1
            self._packets.append((receipt, device["device_id"], bool(movement),
                                  bool(button), bool(wheel), age))

    @staticmethod
    def _bins(packets, origin, count, end):
        bins = [{"offset_ms": i * 50, "packets": 0, "movement_packets": 0,
                 "button_packets": 0, "wheel_packets": 0, "devices": {},
                 "first_receipt": None, "last_receipt": None,
                 "message_age_samples": 0, "message_age_sum_ms": 0,
                 "message_age_max_ms": None} for i in range(count)]
        for receipt, device, movement, button, wheel, age in packets:
            index = math.floor(round((receipt - origin) * 1000, 6) / 50)
            if receipt >= end or not 0 <= index < count:
                continue
            row = bins[index]
            row["packets"] += 1
            row["movement_packets"] += movement
            row["button_packets"] += button
            row["wheel_packets"] += wheel
            per_device = row["devices"].setdefault(
                device, {"packets": 0, "movement_packets": 0,
                         "button_packets": 0, "wheel_packets": 0})
            per_device["packets"] += 1
            per_device["movement_packets"] += movement
            per_device["button_packets"] += button
            per_device["wheel_packets"] += wheel
            if row["first_receipt"] is None:
                row["first_receipt"] = receipt
            row["last_receipt"] = receipt
            if age is not None:
                row["message_age_samples"] += 1
                row["message_age_sum_ms"] += age
                row["message_age_max_ms"] = max(row["message_age_max_ms"] or 0, age)
        for row in bins:
            if len(row["devices"]) > _MAX_BIN_DEVICES:
                ranked = sorted(row["devices"].items(),
                                key=lambda item: (-item[1]["packets"], item[0]))
                omitted = ranked[_MAX_BIN_DEVICES:]
                row["omitted_device_count"] = len(omitted)
                row["omitted_device_packets"] = sum(counts["packets"] for _, counts in omitted)
                row["devices"] = dict(ranked[:_MAX_BIN_DEVICES])
        return bins

    def _snapshot(self, *, include_packets=True):
        with self._lock:
            now = self._stopped if self._stopped is not None else time.perf_counter()
            self._prune(now)
            start = max(self._started or now, now - self._retention)
            result = {
                "status": self._status, "started": self._started, "stopped": self._stopped,
                "native_thread_id": self._native_thread_id,
                "stop_reason": self._reason,
                "capture_may_be_active": bool(self._thread and self._thread.is_alive()),
                "cleanup_confirmed": self._stopped is not None and self._status != "shutdown_failed",
                "errors": list(self._errors), "error_count": self._error_count,
                "devices": [dict(d) for d in self._devices.values()],
                "retention_seconds": self._retention, "max_packets": self._capacity,
                "max_devices": self._device_cap, "max_duration_seconds": self._duration,
                "retention_expired_packets": self._expired, "capacity_dropped_packets": self._overflow,
                "device_limit_dropped_packets": self._device_dropped,
                "capacity_lost_through": self._lost_through,
                "available_start": start, "available_end": now,
                "retained_first_receipt": self._packets[0][0] if self._packets else None,
                "retained_last_receipt": self._packets[-1][0] if self._packets else None,
                "retained_packet_count": len(self._packets),
                "session_id": self._session_id,
                "per_bin_device_limit": _MAX_BIN_DEVICES,
                "clock": "time.perf_counter seconds (Windows QPC-compatible)",
                "limitations": [
                    "Same Python process/GIL; message-thread stalls and queue/coalescing affect counts.",
                    "Receipt timestamps, not hardware timestamps; no proof of device/driver fault.",
                    "Message age is modulo-32-bit tick time; ambiguous ages are omitted.",
                    "Movement/button/wheel counts overlap; absolute-position packets count as movement.",
                    "Device IDs are session-local handle pseudonyms; reconnect/reuse is not physical identity.",
                    "Transport unknown: mouse metadata alone cannot prove USB/Bluetooth.",
                    "Raw Input mouse registration is process-wide; conflicting existing registrations are refused.",
                    "Other components can replace registration; no continuous registration-ownership proof.",
                    "No packets does not prove no physical input; missing coverage is not zero activity.",
                    "Bins export only the two busiest device IDs; omitted-device totals are explicit.",
                ],
            }
            return result, list(self._packets) if include_packets else None

    def report(self, *, include_bins=True):
        result, packets = self._snapshot(include_packets=include_bins)
        if not include_bins:
            return result
        origin = max(result["available_start"], result["available_end"] - 35)
        count = min(_MAX_EXPORT_BINS, math.ceil((result["available_end"] - origin) * 20))
        result["bin_ms"] = 50
        result["bins_origin"] = origin
        result["report_bins_truncated"] = origin > result["available_start"]
        result["bins"] = self._bins(packets, origin, count, result["available_end"])
        return result

    def for_incident(self, event_time, end=None):
        for value in (event_time, end):
            if value is not None and (isinstance(value, bool) or not math.isfinite(value)):
                raise ValueError("incident times must be finite perf_counter seconds")
        if end is not None and end < event_time:
            raise ValueError("end must not precede trigger")
        result, packets = self._snapshot()
        origin, requested_end = event_time - 30, event_time + 5
        effective_end = min(requested_end, result["available_end"],
                            end if end is not None else requested_end)
        result.update({"event_time": event_time, "requested_start": origin,
                       "requested_end": requested_end, "effective_end": effective_end,
                       "bin_ms": 50, "bins_origin": origin,
                       "pre_window_truncated": result["available_start"] > origin,
                       "post_window_incomplete": effective_end < requested_end,
                       "packet_loss": bool(self._overflow or self._device_dropped),
                       "bins": self._bins(packets, origin, 700, effective_end)})
        for row in result["bins"]:
            row["offset_ms"] -= 30000
            left = origin + (row["offset_ms"] + 30000) / 1000
            row["coverage"] = ("complete" if left >= result["available_start"] and
                               left + .05 <= effective_end and
                               not result["device_limit_dropped_packets"] and
                               (result["capacity_lost_through"] is None or
                                left > result["capacity_lost_through"])
                               else "partial_or_unavailable")
        return result


def merge_incident(initial, current):
    """Merge two direct for_incident snapshots without modifying either.

    Requires the same session, native thread and trigger/grid, and nondecreasing
    available_end. Current wins except before its retention/capacity-loss floor,
    where an initial complete bin or populated partial bin may be preserved.
    A boundary-straddling bin is selected whole, never combined. Initial data
    cannot fill current device-limit losses or later incomplete posthistory.

    Top-level lifecycle/retention fields remain CURRENT snapshot metadata.
    ``merge.snapshots`` preserves the source metadata (without bins), and each
    output bin adds ``source`` (initial/current/unavailable). ``merge.gaps`` lists
    conservative half-open 50 ms intervals for every non-complete bin, including
    populated partial bins. These are coverage gaps, not proof of no input.
    Merged output is deliberately not accepted as another direct input.
    """
    identities = ("session_id", "native_thread_id", "event_time",
                  "requested_start", "requested_end", "bins_origin", "bin_ms")
    for snapshot in (initial, current):
        if not isinstance(snapshot, dict) or "merge" in snapshot:
            raise ValueError("expected direct incident snapshots")
        for key in (*identities, "available_start", "available_end", "effective_end",
                    "capacity_lost_through", "bins"):
            if key not in snapshot:
                raise ValueError("incomplete incident snapshot")
        if not isinstance(snapshot["session_id"], str) or not snapshot["session_id"]:
            raise ValueError("missing session identity")
        for key in ("event_time", "requested_start", "requested_end", "bins_origin",
                    "available_start", "available_end", "effective_end"):
            value = snapshot[key]
            if type(value) not in (int, float) or not math.isfinite(value):
                raise ValueError("invalid incident time")
        lost = snapshot["capacity_lost_through"]
        if lost is not None and (type(lost) not in (int, float) or not math.isfinite(lost)):
            raise ValueError("invalid capacity boundary")
        trigger = snapshot["event_time"]
        if (snapshot["bin_ms"] != 50 or snapshot["requested_start"] != trigger - 30 or
                snapshot["requested_end"] != trigger + 5 or
                snapshot["bins_origin"] != trigger - 30 or
                snapshot["available_start"] > snapshot["available_end"] or
                snapshot["effective_end"] > min(snapshot["available_end"], trigger + 5)):
            raise ValueError("invalid incident bounds")
        if not isinstance(snapshot["bins"], list) or len(snapshot["bins"]) != 700:
            raise ValueError("expected 700 incident bins")
        for index, row in enumerate(snapshot["bins"]):
            if (not isinstance(row, dict) or type(row.get("offset_ms")) is not int or
                    row["offset_ms"] != -30000 + index * 50 or
                    row.get("coverage") not in ("complete", "partial_or_unavailable") or
                    type(row.get("packets")) is not int or row["packets"] < 0):
                raise ValueError("invalid incident bin grid")
    if any(initial[key] != current[key] for key in identities):
        raise ValueError("incident identity or grid mismatch")
    if current["available_end"] < initial["available_end"]:
        raise ValueError("current snapshot predates initial")

    result = deepcopy(current)
    floor = current["available_start"]
    if current["capacity_lost_through"] is not None:
        floor = max(floor, current["capacity_lost_through"])
    bins = []
    counts = {"initial": 0, "current": 0, "unavailable": 0}
    gaps = []
    for old, new in zip(initial["bins"], current["bins"]):
        left = current["event_time"] + new["offset_ms"] / 1000
        right = left + .05
        evicted = (left < current["available_start"] or
                   (current["capacity_lost_through"] is not None and
                    left <= current["capacity_lost_through"]))
        if evicted and (old["coverage"] == "complete" or old["packets"]):
            row, source = deepcopy(old), "initial"
        else:
            row = deepcopy(new)
            source = ("current" if row["packets"] or
                      (right > floor and left < current["effective_end"])
                      else "unavailable")
        row["source"] = source
        bins.append(row)
        counts[source] += 1
        if row["coverage"] != "complete":
            offset = row["offset_ms"]
            if gaps and gaps[-1]["end_offset_ms"] == offset:
                gaps[-1]["end_offset_ms"] = offset + 50
            else:
                gaps.append({"start_offset_ms": offset, "end_offset_ms": offset + 50})
    result["bins"] = bins
    result["merge"] = {
        "mode": "replacement_not_sum",
        "top_level_metadata": "current_snapshot",
        "bin_source_counts": counts,
        "coverage_complete": not gaps,
        "gaps": gaps,
        "snapshots": {
            name: deepcopy({k: v for k, v in snapshot.items() if k != "bins"})
            for name, snapshot in (("initial", initial), ("current", current))
        },
    }
    return result
