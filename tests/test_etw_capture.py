from contextlib import nullcontext
import csv
import ctypes
import io
import os
from pathlib import Path
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

import etw_capture as etw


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
                return 0

            self.control_api.side_effect = control
            report = self.recorder.snapshot(str(path), 10, 15)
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
