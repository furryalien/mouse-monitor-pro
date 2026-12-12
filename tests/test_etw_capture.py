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


class EtwTests(unittest.TestCase):
    def setUp(self):
        self.privilege = self.enterContext(patch.object(
            etw, "profiling_privilege", side_effect=lambda: nullcontext()))
        self.start_api = self.enterContext(patch.object(etw._advapi, "StartTraceW"))
        self.control_api = self.enterContext(patch.object(etw._advapi, "ControlTraceW", return_value=0))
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
                    self.assertEqual(filename, str(path))
                    path.write_bytes(b"trace")
                    p.EventsLost, p.LogBuffersLost = 7, 2
                    self.assertTrue(anchor.called, "Clock anchor must precede the flush")
                return 0

            self.control_api.side_effect = control
            with patch.object(etw, "clock_snapshot", return_value={"qpc_ticks": 123}) as anchor:
                report = self.recorder.snapshot(str(path), 10, 15)
            self.assertEqual(report["clock_anchor"]["qpc_ticks"], 123)
            self.assertEqual(observed, [3])
            self.assertEqual(report["status"], "saved")
            self.assertEqual(report["file"], path.name)
            self.assertEqual(report["events_lost"], 7)
            self.assertEqual(report["log_buffers_lost"], 2)
            self.assertEqual(report["trigger_perf_counter_s"], 10)
            self.assertEqual(report["requested_end_perf_counter_s"], 15)
            self.assertNotIn(str(path.parent), str(report))
            self.assertEqual(self.recorder.handle.value, 123)
            self.recorder.stop()
            self.assertEqual(observed, [3, 1])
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
    def test_repeated_memory_snapshots_are_readable_and_stop_preserves_files(self):
        recorder = etw.LightEtwRecorder()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            try:
                recorder.start()
                self.assertEqual(recorder.status, "recording", recorder.error)
                self.assertFalse(list(root.iterdir()))
                at = time.perf_counter()
                time.sleep(.2)
                first = root / "first.etl"
                report = recorder.snapshot(str(first), at)
                self.assertEqual(report["status"], "saved", report)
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
            for path in (first, second):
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
                traces.append(switches)
            self.assertTrue(traces[0] & traces[1], "Second snapshot lost the preceding ring history")


if __name__ == "__main__":
    unittest.main()
