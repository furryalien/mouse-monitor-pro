from contextlib import nullcontext
import csv
import ctypes
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
import unittest
from unittest.mock import MagicMock, patch

import etw_capture as etw


class IdentityTests(unittest.TestCase):
    def setUp(self):
        self.processes = [{"pid": 9, "name": r"C:\private\app.exe", "parent_pid": 4},
                          {"pid": 4, "name": "parent.exe", "parent_pid": 0}]
        self.threads = [{"tid": tid, "pid": 9} for tid in (100, 101, 102)]
        self.births = {9: 134415095258568377, 4: 134415095258568477}
        self.enterContext(patch.object(etw._kernel, "CreateToolhelp32Snapshot", return_value=41))
        self.close = self.enterContext(patch.object(etw._kernel, "CloseHandle"))
        self.entries = self.enterContext(patch.object(etw, "_snapshot_entries",
            side_effect=lambda handle, kind, prefix: self.processes if prefix == "Process" else self.threads))

        def handle(access, inherit, ident):
            result = MagicMock()
            result.__int__.return_value = ident
            return result
        self.enterContext(patch.object(etw.win32api, "OpenProcess", side_effect=handle))
        self.open_thread = self.enterContext(patch.object(etw.win32api, "OpenThread", side_effect=handle))
        self.enterContext(patch.object(etw, "process_creation_time", side_effect=lambda h: self.births[int(h)]))
        self.owner = self.enterContext(patch.object(etw._kernel, "GetProcessIdOfThread", return_value=9))
        self.enterContext(patch.object(etw, "_native_times",
            side_effect=lambda h, f: (self.births[9] + int(h), 0, int(h) * 100, 0)))

    def test_exact_lifetimes_reject_reused_parents_and_changed_thread_owners(self):
        self.owner.side_effect = [9, 8, etw.pywintypes.error(5, "GetProcessIdOfThread", "Access denied")]
        report = etw.capture_identities([9, 9, -1, True])
        child, parent = report["processes"]
        self.assertEqual(child["created_filetime_100ns"], self.births[9])
        self.assertEqual(child["parent_status"], "reused_pid")
        self.assertEqual(parent["pid"], 4)
        first, changed, denied = child["threads"]
        self.assertEqual(first["created_filetime_100ns"], self.births[9] + 100)
        self.assertEqual(changed["status"], "owner_changed")
        self.assertNotIn("created_filetime_100ns", changed)
        self.assertEqual(denied["status"], "unavailable")
        self.assertEqual(child["name"], "app.exe")
        self.assertNotIn("private", json.dumps(report))
        self.assertEqual(report["selected_pids"], [9])
        self.close.assert_called_once_with(41)

    def test_identity_caps_rank_by_cpu_and_report_partial_thread_scans(self):
        self.threads = [{"tid": tid, "pid": 9} for tid in range(1, 301)]
        report = etw.capture_identities(range(9, 20))
        self.assertEqual(report["selected_pids"], list(range(9, 15)))
        child = report["processes"][0]
        self.assertEqual(self.open_thread.call_count, 256)
        self.assertEqual([t["tid"] for t in child["threads"]], list(range(256, 192, -1)))
        self.assertEqual(child["observed_thread_count"], 300)
        self.assertTrue(child["threads_truncated"])
        self.assertTrue(child["thread_scan_truncated"])
        self.assertLess(len(json.dumps(report).encode("utf-8")), 128 * 1024)

    def test_identity_byte_budget_truncates_long_localized_errors(self):
        self.processes = [{"pid": pid, "name": "\u4e00" * 259, "parent_pid": 0} for pid in range(9, 15)]
        self.births.update({pid: 123 for pid in range(9, 15)})
        self.threads = [{"tid": pid * 100 + tid, "pid": pid} for pid in range(9, 15) for tid in range(64)]
        self.open_thread.side_effect = OSError("\u4e00" * 64)
        report = etw.capture_identities(range(9, 15))
        self.assertTrue(report["size_truncated"])
        self.assertLessEqual(len(json.dumps(report, separators=(",", ":")).encode("utf-8")), 128 * 1024)

    def test_failed_identity_enumeration_is_explicit_and_closes_snapshot(self):
        self.entries.side_effect = OSError("Snapshot failed")
        with self.assertLogs(level="WARNING"):
            report = etw.capture_identities([9])
        self.assertEqual(report["status"], "snapshot_failed")
        self.close.assert_called_once_with(41)

    def test_clock_snapshot_exports_qpc_and_rejects_nonfinite_or_backward_anchors(self):
        def frequency(value):
            value._obj.value = 10_000_000
            return 1
        with patch.object(etw._kernel, "QueryPerformanceFrequency", side_effect=frequency), \
                patch.object(etw.time, "perf_counter", side_effect=[100, 100.002]):
            report = etw.clock_snapshot()
        self.assertEqual(report["qpc_ticks"], 1_000_010_000)
        self.assertAlmostEqual(report["anchor_uncertainty_ms"], 1)
        for values in ([float("nan"), float("nan")], [100, 99]):
            with patch.object(etw.time, "perf_counter", side_effect=values):
                report = etw.clock_snapshot()
            self.assertEqual(report["status"], "clock_unavailable")
            self.assertIsNone(report["qpc_ticks"])
            json.dumps(report, allow_nan=False)


class QualityTests(unittest.TestCase):
    def setUp(self):
        self.log = None
        self.enterContext(patch.object(etw, "clock_snapshot", return_value={"qpc_frequency_hz": 1000}))
        def opened(pointer):
            self.log = pointer._obj
            self.log.LogfileHeader.PerfFreq = 1000
            self.log.LogfileHeader.ReservedFlags = 1
            self.log.LogfileHeader.NumberOfProcessors = 2
            return 42
        self.enterContext(patch.object(etw._advapi, "OpenTraceW", side_effect=opened))
        self.closed = self.enterContext(patch.object(etw._advapi, "CloseTrace", return_value=0))
        self.process = self.enterContext(patch.object(etw._advapi, "ProcessTrace", return_value=0))

    def emit(self, cpu, at, opcode=36):
        event = etw.EventRecord()
        event.EventHeader.ProviderId = etw.THREAD_GUID
        event.EventHeader.TimeStamp = at
        event.EventHeader.EventDescriptor.Opcode = opcode
        event.BufferContext[0] = cpu
        tid = etw.wintypes.ULONG(7)
        event.UserDataLength = 4
        event.UserData = ctypes.addressof(tid)
        self.log.EventRecordCallback(ctypes.pointer(event))

    def test_per_cpu_bounds_detect_missing_history_and_grouped_end(self):
        def consume(*args):
            for cpu, at in [(0, 9800), (0, 10100), (1, 9990), (1, 10200)]:
                self.emit(cpu, at)
            self.emit(0, 9950, 50)
            return 0
        self.process.side_effect = consume
        result = etw.trace_quality("captured.etl", 10, 100, 7, required_end_s=10.15)
        self.assertEqual(result["incident_bounds"], "insufficient")
        self.assertEqual(result["cpus_with_incident_bounds"], 0)
        self.assertEqual(result["hook_thread"]["ready_events_before_trigger"], 1)
        self.assertEqual(result["required_end_offset_ms"], 150)
        self.closed.assert_called_once()

    def test_cancelled_and_failed_reads_do_not_claim_coverage(self):
        self.process.return_value = 1223
        result = etw.trace_quality("captured.etl", 10, 100)
        self.assertEqual(result["status"], "partial_scan")
        self.assertEqual(result["incident_bounds"], "unknown_partial_scan")
        self.process.return_value = 5
        self.assertEqual(etw.trace_quality("captured.etl", 10, 100)["status"], "unavailable")
        self.assertEqual(self.closed.call_count, 2)

    def test_non_qpc_trace_is_rejected_before_comparing_timestamps(self):
        def opened(pointer):
            pointer._obj.LogfileHeader.PerfFreq = 1000
            pointer._obj.LogfileHeader.ReservedFlags = 2
            return 42
        with patch.object(etw._advapi, "OpenTraceW", side_effect=opened):
            result = etw.trace_quality("captured.etl", 10, 100)
        self.assertEqual(result["status"], "unavailable")
        self.assertIn("not QPC", result["error"])
        self.process.assert_not_called()
        self.closed.assert_called_once()


class EtwTests(unittest.TestCase):
    def setUp(self):
        self.privilege = self.enterContext(patch.object(
            etw, "profiling_privilege", side_effect=lambda: nullcontext()))
        self.start_api = self.enterContext(patch.object(etw._advapi, "StartTraceW"))
        self.control_api = self.enterContext(patch.object(etw._advapi, "ControlTraceW", return_value=0))
        self.stack_api = self.enterContext(patch.object(etw._advapi, "TraceSetInformation", return_value=0))
        self.rundown_api = self.enterContext(patch.object(etw._advapi, "EnableTraceEx2", return_value=0))
        self.recorder = etw.LightEtwRecorder()
        self.addCleanup(self.recorder.stop)

        def start(handle, name, props):
            handle._obj.value = 123
            p = props._obj
            p.NumberOfBuffers = p.MinimumBuffers
            return 0

        self.start_api.side_effect = start

    def test_native_creation_filetime_keeps_sub_millisecond_precision(self):
        created = 134415095258568377
        def times(handle, birth, exit_time, kernel, user):
            birth._obj.dwHighDateTime = created >> 32
            birth._obj.dwLowDateTime = created & 0xFFFFFFFF
            return 1
        with patch.object(etw._kernel, "GetProcessTimes", side_effect=times):
            self.assertEqual(etw.process_creation_time(99), created)

    def test_primary_flush_precedes_session_rundown_and_identity_companion(self):
        operations = []

        def stacks(handle, info_class, data, size):
            self.assertEqual(handle.value, 123)
            self.assertEqual(info_class, 3)
            self.assertEqual(size, 2 * ctypes.sizeof(etw.ClassicEventId))
            events = ctypes.cast(data, ctypes.POINTER(etw.ClassicEventId))
            self.assertEqual([events[i].Type for i in range(2)], [36, 50])
            self.assertEqual(bytes(events[0].EventGuid), bytes(etw.THREAD_GUID))
            operations.append("stacks")
            return 0

        def rundown(handle, provider, control, level, keywords, all_keywords, timeout, params):
            self.assertEqual(bytes(provider._obj), bytes(etw.SYSTEM_TRACE_GUID))
            self.assertEqual((control, keywords), (2, 2))
            p = params._obj
            self.assertEqual((p.Version, p.FilterDescCount), (2, 1))
            descriptor = p.EnableFilterDesc.contents
            self.assertEqual(descriptor.Type, 0x80000002)
            self.assertEqual(ctypes.c_ulonglong.from_address(descriptor.Ptr).value, handle.value)
            operations.append("rundown")
            return 0

        self.stack_api.side_effect = stacks
        self.rundown_api.side_effect = rundown
        self.recorder.start()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "incident.etl"

            def flush(handle, name, props, operation):
                if operation == 3:
                    operations.append("flush")
                    p = props._obj
                    Path(ctypes.wstring_at(ctypes.addressof(p) + p.LogFileNameOffset)).write_bytes(b"trace")
                return 0

            self.control_api.side_effect = flush
            report = self.recorder.snapshot(str(path), 10)
        self.assertEqual(operations, ["stacks", "flush", "rundown", "flush"])
        self.assertTrue(report["stack_walks_enabled"])
        self.assertEqual(report["rundown_status"], "requested")
        self.assertEqual(report["identity_trace"]["file"], "incident.identity.etl")

    def test_disk_guards_refuse_flush_without_overwriting_or_stopping_session(self):
        self.recorder.start()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "existing.etl"
            path.write_bytes(b"keep")
            with self.assertLogs(level="ERROR"):
                result = self.recorder.snapshot(str(path), 10)
            self.assertEqual(result["status"], "snapshot_failed")
            self.assertEqual(path.read_bytes(), b"keep")
            self.control_api.assert_not_called()
            path = Path(directory) / "new.etl"
            for budget, free in [(etw.TRACE_BUDGET_BYTES, 10**12), (0, 0)]:
                self.recorder.bytes_written = budget
                with patch.object(etw.shutil, "disk_usage", return_value=MagicMock(free=free)), \
                        self.assertLogs(level="ERROR"):
                    result = self.recorder.snapshot(str(path), 10)
                self.assertEqual(result["status"], "snapshot_failed")
                self.assertFalse(path.exists())
            self.assertEqual(self.recorder.handle.value, 123)

    def test_identity_flush_failure_preserves_successful_primary(self):
        self.recorder.start()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "incident.etl"
            def flush(handle, name, props, operation):
                if operation == 3:
                    p = props._obj
                    filename = ctypes.wstring_at(ctypes.addressof(p) + p.LogFileNameOffset)
                    if filename.endswith(".identity.etl"):
                        return 5
                    Path(filename).write_bytes(b"primary")
                return 0
            self.control_api.side_effect = flush
            with self.assertLogs(level="ERROR"):
                result = self.recorder.snapshot(str(path), 10)
            self.assertEqual(result["status"], "saved_with_warnings")
            self.assertEqual(path.read_bytes(), b"primary")
            self.assertEqual(result["file"], path.name)

    def test_stack_configuration_failure_releases_only_owned_session(self):
        self.stack_api.return_value = 87
        with self.assertLogs(level="ERROR"):
            self.recorder.start()
        self.assertEqual(self.recorder.status, "start_failed")
        self.assertEqual(self.recorder.handle.value, 0)
        self.assertFalse(self.recorder.report()["stack_walks_enabled"])
        self.assertEqual(self.control_api.call_args.args[-1], 1)
        self.recorder.snapshot("not-created.etl", 1)
        self.rundown_api.assert_not_called()

    def test_rundown_failure_still_saves_trace_with_explicit_warning(self):
        self.recorder.start()
        self.rundown_api.return_value = 5
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "incident.etl"

            def flush(handle, name, props, operation):
                if operation == 3:
                    path.write_bytes(b"trace")
                return 0

            self.control_api.side_effect = flush
            with self.assertLogs(level="ERROR"):
                report = self.recorder.snapshot(str(path), 10)
        self.assertEqual(report["status"], "saved_with_warnings")
        self.assertEqual(report["rundown_status"], "failed")
        self.assertTrue(report["rundown_error"])
        self.assertTrue(report["error"])
        self.assertEqual(report["file"], "incident.etl")
        self.assertEqual(self.recorder.handle.value, 123)

    def test_failed_configuration_cleanup_keeps_ownership_for_stop_retry(self):
        self.stack_api.return_value = 87
        self.control_api.return_value = 5
        with self.assertLogs(level="ERROR"):
            self.recorder.start()
        self.assertEqual(self.recorder.status, "start_failed")
        self.assertIn("cleanup failed", self.recorder.error)
        self.assertEqual(self.recorder.handle.value, 123)
        self.assertEqual(self.recorder.snapshot("not-created.etl", 1)["status"], "start_failed")
        self.rundown_api.assert_not_called()
        self.control_api.return_value = 0
        self.recorder.stop()
        self.assertEqual(self.recorder.handle.value, 0)

    def test_ring_snapshots_keep_session_and_report_loss_and_timing(self):
        self.recorder.start()
        self.assertEqual(self.recorder.status, "recording")
        observed = []
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "incident.etl"

            def control(handle, name, props, operation):
                p = props._obj
                observed.append(operation)
                if operation == 3:
                    filename = ctypes.wstring_at(ctypes.addressof(p) + p.LogFileNameOffset)
                    Path(filename).write_bytes(b"trace")
                    p.EventsLost, p.LogBuffersLost = 7, 2
                    self.assertTrue(anchor.called, "Clock anchor must precede the flush")
                return 0

            self.control_api.side_effect = control
            with patch.object(etw, "clock_snapshot", return_value={"qpc_ticks": 123}) as anchor:
                report = self.recorder.snapshot(str(path), 10, 15)
            self.assertEqual(report["clock_anchor"]["qpc_ticks"], 123)
            self.assertEqual(observed, [3, 3])
            self.assertEqual(report["status"], "saved")
            self.assertEqual(report["file"], path.name)
            self.assertEqual(report["events_lost"], 7)
            self.assertEqual(report["log_buffers_lost"], 2)
            self.assertEqual(report["trigger_perf_counter_s"], 10)
            self.assertEqual(report["requested_end_perf_counter_s"], 15)
            self.assertNotIn(str(path.parent), str(report))
            self.assertEqual(self.recorder.handle.value, 123)
            self.recorder.stop()
            self.assertEqual(observed, [3, 3, 1])
            self.assertEqual(self.recorder.handle.value, 0)

    def test_denied_or_busy_start_never_controls_someone_elses_session(self):
        for error in (5, 183):
            with self.subTest(error=error):
                self.start_api.side_effect = None
                self.start_api.return_value = error
                with self.assertLogs(level="ERROR"):
                    self.recorder.start()
                report = self.recorder.snapshot("not-created.etl", 1)
                self.assertEqual(report["status"], "start_failed")
                self.assertTrue(report["error"])
                self.recorder.stop()
                self.control_api.assert_not_called()

    def test_failed_flush_remains_explicit_and_session_can_stop(self):
        self.recorder.start()
        self.control_api.side_effect = [5, 0]
        with self.assertLogs(level="ERROR"):
            report = self.recorder.snapshot("not-created.etl", 1)
        self.assertEqual(report["status"], "snapshot_failed")
        self.assertNotIn("file", report)
        self.recorder.stop()
        self.assertEqual(self.recorder.handle.value, 0)

    def test_failed_stop_retains_handle_for_retry(self):
        self.recorder.start()
        self.control_api.return_value = 5
        with self.assertLogs(level="ERROR"):
            self.recorder.stop()
        self.assertEqual(self.recorder.status, "stop_failed")
        self.assertEqual(self.recorder.handle.value, 123)
        self.control_api.return_value = 4201
        self.recorder.stop()
        self.assertEqual(self.recorder.handle.value, 0)


@unittest.skipUnless(os.environ.get("MMP_TEST_ETW") == "1", "Opt-in native system ETW test")
class NativeEtwTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(etw, "SESSION_NAME", f"MouseMonitorPro.Tests.{os.getpid()}"))
        # Validate both rundown passes without assuming production-ring retention.
        self.enterContext(patch.object(etw, "BUFFER_COUNT", 4096))

    def test_repeated_memory_snapshots_are_readable_and_stop_preserves_files(self):
        recorder = etw.LightEtwRecorder()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            identity_file = root / "identity.dat"
            identity_file.write_bytes(b"identity" * 8192)
            try:
                recorder.start()
                self.assertEqual(recorder.status, "recording", recorder.error)
                self.assertEqual(list(root.iterdir()), [identity_file])
                with identity_file.open("r+b", buffering=0) as stream:
                    stream.write(b"disk filename attribution")
                    os.fsync(stream.fileno())
                at = time.perf_counter()
                time.sleep(.2)
                first = root / "first.etl"
                report = recorder.snapshot(str(first), at)
                self.assertEqual(report["status"], "saved", report)
                self.assertEqual(report["rundown_status"], "requested", report)
                self.assertTrue(report["stack_walks_enabled"], report)
                original = first.read_bytes()
                time.sleep(.2)
                second = root / "second.etl"
                report = recorder.snapshot(str(second), at)
                self.assertEqual(report["status"], "saved", report)
                self.assertEqual(first.read_bytes(), original)
                second_original = second.read_bytes()
            finally:
                recorder.stop()
            self.assertEqual(recorder.handle.value, 0, recorder.error)
            self.assertEqual(first.read_bytes(), original)
            self.assertEqual(second.read_bytes(), second_original)
            traces = []
            for path in (first, first.with_suffix(".identity.etl"), second, second.with_suffix(".identity.etl")):
                result = subprocess.run(
                    ["tracerpt.exe", str(path), "-o", str(root / "events.csv"), "-of", "CSV",
                     "-summary", str(root / "summary.txt"), "-y"],
                    capture_output=True, timeout=60)
                self.assertEqual(result.returncode, 0, result.stderr)
                raw = (root / "events.csv").read_bytes()
                events = raw.decode("utf-16" if raw.startswith(b"\xff\xfe") else "mbcs")
                records = [[v.strip() for v in row] for row in csv.reader(io.StringIO(events))]
                # Tracerpt may lack classic-kernel MOF names. Thread/CSwitch is
                # provider 3d6fa8d1..., opcode 36 even without friendly decoding.
                switches = {tuple(row) for row in records if len(row) > 6 and
                            (row[0].lower() == "{3d6fa8d1-fe05-11d0-9dda-00c04fd7ba7c}"
                             or row[0] == "Thread") and row[6] == "36"}
                self.assertTrue(switches, "Native ETL did not contain context-switch events")
                def has_event(guid, friendly, opcodes):
                    return any(len(row) > 6 and row[0].lower() in (guid, friendly.lower()) and
                               row[6] in opcodes for row in records)

                self.assertTrue(has_event(
                    "{def2fe46-7bd6-4b80-bd94-f57fe20d0ce3}", "StackWalk", {"32"}),
                    "Native ETL did not contain stack walks")
                for guid, friendly in (() if not path.name.endswith(".identity.etl") else (
                    ("{3d6fa8d0-fe05-11d0-9dda-00c04fd7ba7c}", "Process"),
                    ("{3d6fa8d1-fe05-11d0-9dda-00c04fd7ba7c}", "Thread"),
                    ("{2cb15d1d-5fc1-11d2-abe1-00a0c911f518}", "Image"),
                )):
                    self.assertTrue(has_event(guid, friendly, {"4"}),
                                    f"Native ETL did not contain {friendly} rundown")
                self.assertTrue(has_event(
                    "{90cbdc39-4a3e-11d1-84f4-0000f80464e3}", "FileIo", {"0", "32", "36"}),
                    "Native ETL did not contain disk filename mappings")
                if not path.name.endswith(".identity.etl"):
                    traces.append(switches)
            self.assertTrue(traces[0] & traces[1], "Second snapshot lost the preceding ring history")


if __name__ == "__main__":
    unittest.main()
