from contextlib import nullcontext
from concurrent.futures import ThreadPoolExecutor
import csv
import ctypes
import io
import json
import os
from pathlib import Path
import struct
import subprocess
import tempfile
from threading import Event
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
        for api in ("GetPriorityClass", "GetThreadPriority", "GetThreadGroupAffinity",
                    "GetProcessDefaultCpuSets", "GetThreadSelectedCpuSets",
                    "GetProcessInformation", "GetThreadInformation"):
            self.enterContext(patch.object(etw._kernel, api, return_value=0))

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

    def test_preferred_low_cpu_threads_survive_probe_and_output_caps(self):
        self.threads = [{"tid": tid, "pid": 9} for tid in range(1, 301)]
        report = etw.capture_identities([9], [1, 300])
        child = report["processes"][0]
        self.assertEqual(self.open_thread.call_count, 256)
        self.assertEqual([t["tid"] for t in child["threads"][:2]], [300, 1])
        self.assertEqual(report["preferred_tids"], [1, 300])
        self.assertIn(300, [call.args[2] for call in self.open_thread.call_args_list])

    def test_thread_information_access_falls_back_without_losing_identity(self):
        self.threads = [{"tid": 100, "pid": 9}]
        handle = MagicMock()
        handle.__int__.return_value = 100
        self.open_thread.side_effect = [
            etw.pywintypes.error(5, "OpenThread", "Access denied"), handle]
        thread = etw.capture_identities([9])["processes"][0]["threads"][0]
        self.assertEqual(thread["status"], "available")
        self.assertEqual(thread["query_information_access_error"], 5)
        self.assertEqual([call.args[0] for call in self.open_thread.call_args_list], [0x0840, 0x0800])
        handle.Close.assert_called_once()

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

    def test_scheduling_snapshots_preserve_native_values_and_errors(self):
        def cpu_sets(handle, cpus, capacity, count):
            cpus[0], cpus[1] = 23, 45
            count._obj.value = 2
            return 1
        def affinity(handle, out):
            out._obj.group, out._obj.mask = 1, 0xA
            return 1
        with patch.object(etw._kernel, "GetPriorityClass", return_value=32), \
                patch.object(etw._kernel, "GetProcessDefaultCpuSets", side_effect=cpu_sets):
            process = etw.scheduling_policy(9)
        self.assertEqual(process["default_cpu_set_ids"], [23, 45])
        self.assertEqual(process["priority_class"], 32)
        with patch.object(etw._kernel, "GetThreadPriority", return_value=-1), \
                patch.object(etw._kernel, "GetThreadGroupAffinity", side_effect=affinity):
            thread = etw.scheduling_policy(9, thread=True)
        self.assertEqual((thread["relative_priority"], thread["group"], thread["affinity_mask"]), (-1, 1, 10))
        with patch.object(etw._kernel, "GetThreadPriority", return_value=0x7fffffff), \
                patch.object(etw._kernel, "GetThreadGroupAffinity", return_value=0), \
                patch.object(etw.ctypes, "get_last_error", return_value=5):
            failed = etw.scheduling_policy(9, thread=True)
        self.assertEqual(failed["errors"], {"priority": 5, "group_affinity": 5,
                                         "selected_cpu_sets": 5, "power_throttling": 5})
        self.assertNotIn("affinity_mask", failed)

    def test_selected_cpu_sets_inheritance_overflow_and_power_masks(self):
        def inherited(handle, cpus, capacity, count):
            count._obj.value = 0
            return 1
        def power(handle, info_class, value, size):
            self.assertEqual(info_class, 3)
            self.assertEqual(size, 12)
            self.assertEqual(value._obj.Version, 1)
            value._obj.ControlMask, value._obj.StateMask = 1, 0
            return 1
        with patch.object(etw._kernel, "GetThreadSelectedCpuSets", side_effect=inherited), \
                patch.object(etw._kernel, "GetThreadInformation", side_effect=power):
            report = etw.scheduling_policy(9, thread=True)
        self.assertEqual(report["selected_cpu_set_ids"], [])
        self.assertEqual(report["power_throttling"], {"version": 1, "control_mask": 1, "state_mask": 0})

        def overflow(handle, cpus, capacity, count):
            count._obj.value = 300
            return 0
        with patch.object(etw._kernel, "GetThreadSelectedCpuSets", side_effect=overflow), \
                patch.object(etw.ctypes, "get_last_error", return_value=122):
            report = etw.scheduling_policy(9, thread=True)
        self.assertNotIn("selected_cpu_set_ids", report)
        self.assertEqual(report["required_cpu_set_count"], 300)
        self.assertEqual(report["errors"]["selected_cpu_sets"], 122)


class SchedulingEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.evidence = etw.SchedulingEvidence(1, 1.4, 1000, {"ui": 7})

    def emit(self, opcode, at, payload, cpu=0, version=2, flags=0x40, stack=False):
        event = etw.EventRecord()
        event.EventHeader.ProviderId = etw.STACK_GUID if stack else etw.THREAD_GUID
        event.EventHeader.EventDescriptor.Opcode = opcode
        event.EventHeader.EventDescriptor.Version = version
        event.EventHeader.Flags = flags
        event.EventHeader.TimeStamp = at
        event.BufferContext[0] = cpu
        data = ctypes.create_string_buffer(payload)
        event.UserDataLength, event.UserData = len(payload), ctypes.addressof(data)
        self.evidence.consume(event, cpu)

    def report(self):
        return self.evidence.report(1, False)

    def switch(self, at, incoming, outgoing, cpu=0):
        self.emit(36, at, struct.pack("<IIbbBBBB", incoming, outgoing, 8, 4, 0, 0, 27, 0) +
                  bytes([5, 0]) + bytes(8), cpu=cpu)

    def test_continuity_mismatch_is_not_hidden_by_monitor_filter(self):
        self.switch(900, 7, 3)
        self.switch(1100, 9, 7)
        self.switch(1200, 11, 99)
        result = self.report()
        self.assertEqual(result["continuity"]["tid_mismatches"], 1)
        self.assertEqual(result["continuity"]["status"], "inconsistent")
        events = result["monitored_threads"][0]["events"]
        self.assertEqual(events[-1]["old_state_byte"], 5)
        self.assertEqual(events[-1]["old_wait_reason_byte"], 27)
        self.assertEqual(result["monitored_threads"][0]["observed_events"], 2)

    def test_stack_join_uses_original_qpc_cpu_and_native_pointer_width(self):
        self.emit(50, 1100, struct.pack("<I4x", 7))
        self.emit(32, 1102, struct.pack("<QIIQ", 1100, 9, 19, 0xFFFF000012345678), stack=True)
        self.emit(32, 1103, struct.pack("<QIII", 1100, 9, 19, 0x12345678), flags=0x20, stack=True)
        self.emit(32, 1104, struct.pack("<QIIQ", 1100, 99, 22, 0x999), cpu=1, stack=True)
        result = self.report()
        row = result["monitored_threads"][0]["events"][0]
        self.assertEqual([s["addresses"] for s in row["correlated_stacks"]],
                         [["0xffff000012345678"], ["0x12345678"]])
        self.assertEqual(result["ready_stack_context_candidates"], [{"pid": 9, "tid": 19}])
        self.assertEqual([s["pointer_bits"] for s in row["correlated_stacks"]], [64, 32])

    def test_unknown_short_schemas_and_pointer_width_are_explicit(self):
        self.emit(36, 1100, bytes(4))
        self.emit(36, 1200, bytes(24), version=99)
        self.emit(50, 1300, struct.pack("<I4x", 7))
        self.emit(32, 1301, struct.pack("<QIIQ", 1300, 9, 19, 1), flags=0, stack=True)
        result = self.report()
        self.assertEqual(result["continuity"]["status"], "unknown")
        self.assertEqual(result["continuity"]["unsupported_or_short_events"], 2)
        self.assertEqual(result["malformed_or_unknown_width_stacks"], 1)
        self.assertNotIn("correlated_stacks", result["monitored_threads"][0]["events"][0])

    def test_dense_capture_caps_events_stacks_and_serialized_output(self):
        for at in range(1050, 1150):
            self.emit(50, at, struct.pack("<I4x", 7))
            self.emit(32, at + 1, struct.pack("<QII", at, 9, 19) + struct.pack("<Q", 1) * 192, stack=True)
        result = self.report()
        thread = result["monitored_threads"][0]
        self.assertTrue(thread["events_truncated"])
        self.assertEqual(thread["observed_events"], 100)
        self.assertEqual(len(thread["events"]), 64)
        self.assertEqual(len(thread["events"][-1]["correlated_stacks"][0]["addresses"]), 64)
        self.assertTrue(thread["events"][-1]["correlated_stacks"][0]["frames_truncated"])
        self.assertLessEqual(len(json.dumps(result, separators=(",", ":")).encode("utf-8")), 128 * 1024)

    def test_summary_reduction_preserves_explicit_limits_and_partial_status(self):
        self.evidence = etw.SchedulingEvidence(1, 1.4, 10000, {str(t): t for t in range(1, 17)})
        for sample in range(100):
            for tid in range(1, 17):
                at = 10500 + sample * 16 + tid
                self.emit(50, at, struct.pack("<I4x", tid))
                for part in range(2):
                    self.emit(32, at + 1, struct.pack("<QII", at, 9, 19) +
                              struct.pack("<Q", 0xFFFF000012345678) * 64, stack=True)
        result = self.evidence.report(1, True)
        self.assertEqual(result["continuity"]["status"], "partial_scan")
        self.assertTrue(result["output_truncated"])
        self.assertTrue(all(t["events_truncated"] for t in result["monitored_threads"]))
        self.assertLessEqual(len(json.dumps(result).encode("utf-8")), 128 * 1024)

    def test_ambiguous_timestamp_and_cpu_do_not_select_a_waker(self):
        self.emit(50, 1100, struct.pack("<I4x", 7))
        self.switch(1100, 7, 9)
        self.emit(32, 1101, struct.pack("<QIIQ", 1100, 9, 19, 0x1234), stack=True)
        result = self.report()
        self.assertEqual(result["ambiguous_timestamp_cpu_keys"], 1)
        self.assertEqual(result["ready_stack_context_candidates"], [])
        self.assertTrue(all("correlated_stacks" not in e
                            for e in result["monitored_threads"][0]["events"]))

    def test_post_context_and_unrelated_stacks_do_not_evict_incident_wake(self):
        self.emit(50, 1390, struct.pack("<I4x", 7))
        self.emit(32, 1391, struct.pack("<QIIQ", 1390, 9, 19, 0x1234), stack=True)
        for at in range(1401, 1501):
            self.emit(50, at, struct.pack("<I4x", 7))
        for _ in range(5000):
            self.emit(32, 1501, struct.pack("<QIIQ", 1500, 99, 22, 0x999), stack=True)
        result = self.report()
        thread = result["monitored_threads"][0]
        self.assertEqual(len(thread["events"]), 3)
        self.assertTrue(thread["events_truncated"])
        self.assertTrue(result["stack_index_truncated"])
        self.assertEqual(thread["events"][0]["correlated_stacks"][0]["addresses"], ["0x1234"])
        self.assertEqual(result["ready_stack_context_candidates"], [{"pid": 9, "tid": 19}])

    def test_schema_inventory_is_bounded_and_reports_omissions(self):
        for version in range(100):
            self.emit(50, 1100, struct.pack("<I4x", 7), version=version)
        result = self.report()
        self.assertEqual(len(result["event_schemas"]), 64)
        self.assertEqual(result["schema_events_omitted"], 36)

    def test_unmonitored_scheduler_collision_also_blocks_stack_join(self):
        for monitored_first in (True, False):
            with self.subTest(monitored_first=monitored_first):
                self.setUp()
                for tid in ((7, 99) if monitored_first else (99, 7)):
                    self.emit(50, 1100, struct.pack("<I4x", tid))
                self.emit(32, 1101, struct.pack("<QIIQ", 1100, 9, 19, 0x1234), stack=True)
                result = self.report()
                self.assertEqual(result["ambiguous_timestamp_cpu_keys"], 1)
                self.assertEqual(result["ready_stack_context_candidates"], [])

    def test_truncated_scheduler_records_cannot_establish_continuity(self):
        self.emit(36, 1100, struct.pack("<II", 7, 9))
        self.emit(36, 1200, struct.pack("<II", 9, 7))
        self.emit(50, 1300, struct.pack("<I", 7))
        result = self.report()
        self.assertEqual(result["continuity"]["status"], "unknown")
        self.assertEqual(result["continuity"]["unsupported_or_short_events"], 3)
        self.assertEqual(result["monitored_threads"][0]["events"], [])

    def test_zero_frame_stack_is_rejected_without_waker_candidate(self):
        self.emit(50, 1100, struct.pack("<I4x", 7))
        self.emit(32, 1101, struct.pack("<QII", 1100, 9, 19), stack=True)
        result = self.report()
        self.assertEqual(result["malformed_or_unknown_width_stacks"], 1)
        self.assertEqual(result["stack_events_in_window"], 0)
        self.assertEqual(result["ready_stack_context_candidates"], [])
        self.assertNotIn("correlated_stacks", result["monitored_threads"][0]["events"][0])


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
            with patch.object(etw.shutil, "disk_usage", return_value=MagicMock(free=0)), \
                    self.assertLogs(level="ERROR"):
                result = self.recorder.snapshot(str(path), 10)
            self.assertEqual(result["status"], "snapshot_failed")
            self.assertFalse(path.exists())
            self.assertEqual(self.recorder.handle.value, 123)

    def test_lifetime_written_counter_does_not_prevent_complete_new_bundle(self):
        self.recorder.start()
        self.recorder.bytes_written = etw.TRACE_BUDGET_BYTES * 10
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "stall_20261218_160857_141675Z.etl"
            def flush(handle, name, props, operation):
                if operation != 3:
                    return 0
                p = props._obj
                Path(ctypes.wstring_at(ctypes.addressof(p) + p.LogFileNameOffset)).write_bytes(b"trace")
                return 0
            self.control_api.side_effect = flush
            result = self.recorder.snapshot(str(path), 10)
            self.assertEqual(result["status"], "saved")
            self.assertTrue(path.with_suffix(".identity.etl").exists())
            with patch.object(etw.time, "perf_counter", return_value=12), \
                    patch.object(etw.time, "sleep") as sleep:
                sleep.side_effect = lambda _: self.assertFalse(self.recorder.lock.locked())
                post = self.recorder.snapshot_post(str(path), 10)
            sleep.assert_called_once_with(3)
            self.assertEqual(post["status"], "saved")
            self.assertTrue(path.with_suffix(".post.etl").exists())
            path.with_suffix(".json").write_text("{}")
            self.recorder.complete_bundle(str(path), str(path.with_suffix(".json")))
            self.assertEqual(len(json.loads(path.with_suffix(".capture.json").read_text())["files"]), 4)
            self.assertEqual(self.recorder.storage.pending, {})

    def test_post_failure_preserves_primary_and_is_explicit(self):
        self.recorder.start()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "incident.etl"
            path.write_bytes(b"primary")
            self.control_api.return_value = 5
            with patch.object(etw.time, "sleep"), self.assertLogs(level="ERROR"):
                result = self.recorder.snapshot_post(str(path), 10)
            self.assertEqual(result["status"], "post_capture_failed")
            self.assertEqual(path.read_bytes(), b"primary")
            self.assertFalse(path.with_suffix(".post.etl").exists())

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


class StorageTests(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.object(etw.shutil, "disk_usage", return_value=MagicMock(free=10**12)))
        self.storage = etw.IncidentStorage()

    def bundle(self, index):
        path = self.directory / f"stall_20261218_160857_141675Z_{index}.etl"
        self.storage.prepare(path, 10000)
        path.write_bytes(b"trace")
        path.with_suffix(".identity.etl").write_bytes(b"identity")
        path.with_suffix(".post.etl").write_bytes(b"post")
        path.with_suffix(".json").write_text("{}")
        self.storage.complete(path, path.with_suffix(".json"))
        os.utime(path.with_suffix(".capture.json"), ns=(index, index))
        return path

    def test_rotation_removes_only_oldest_complete_unchanged_bundle(self):
        first, second = self.bundle(1), self.bundle(2)
        unrelated = self.directory / "stall_20261218_160858_141675Z.etl"
        unrelated.write_bytes(b"legacy")
        used = sum(p.stat().st_size for p in self.directory.iterdir() if p != unrelated)
        with patch.object(etw, "TRACE_BUDGET_BYTES", used + 999):
            self.storage.prepare(self.directory / "new.etl", 1000)
        self.assertFalse(first.exists())
        self.assertFalse(first.with_suffix(".json").exists())
        self.assertTrue(second.exists())
        self.assertEqual(unrelated.read_bytes(), b"legacy")
        self.assertEqual(self.storage.rotated, 1)

    def test_changed_hash_blocks_eviction_without_deleting_any_member(self):
        path = self.bundle(1)
        path.write_bytes(b"other")
        before = set(self.directory.iterdir())
        with patch.object(etw, "TRACE_BUDGET_BYTES", 1000), self.assertLogs(level="WARNING"), \
                self.assertRaises(OSError):
            self.storage.prepare(self.directory / "new.etl", 1000)
        self.assertEqual(set(self.directory.iterdir()), before)
        self.assertEqual(path.read_bytes(), b"other")

    def test_invalid_receipt_never_authorizes_deletion_or_displaces_good_bundle(self):
        path = self.bundle(1)
        malformed = self.directory / "stall_invalid.capture.json"
        malformed.write_text("[]")
        with self.assertLogs(level="WARNING"), self.assertRaises(OSError):
            self.storage.prepare(self.directory / "new.etl", 1000)
        self.assertTrue(path.exists())
        self.assertTrue(malformed.exists())

    def test_preserve_ignores_rotation_budget_but_obeys_disk_floor(self):
        path = self.bundle(1)
        storage = etw.IncidentStorage("preserve")
        with patch.object(etw, "TRACE_BUDGET_BYTES", 0):
            storage.prepare(self.directory / "new.etl", 1000)
        with patch.object(etw.shutil, "disk_usage", return_value=MagicMock(free=etw.MIN_FREE_BYTES)), \
                self.assertRaises(OSError):
            storage.prepare(self.directory / "another.etl", 1000)
        self.assertTrue(path.exists())

    def test_primary_admission_never_hashes_or_evicts_and_maintenance_hashes_without_lock(self):
        path = self.bundle(1)
        used = sum(p.stat().st_size for p in self.directory.iterdir())
        original_hash = self.storage._hash
        def unlocked_hash(member):
            self.assertTrue(self.storage.lock.acquire(blocking=False))
            self.storage.lock.release()
            return original_hash(member)
        with patch.object(etw, "TRACE_BUDGET_BYTES", used + 999):
            with patch.object(self.storage, "_hash", side_effect=AssertionError("primary hashed")), \
                    self.assertRaises(OSError):
                self.storage.prepare(self.directory / "new.etl", 1000, allow_rotation=False)
            self.assertTrue(path.exists())
            with patch.object(self.storage, "_hash", side_effect=unlocked_hash):
                self.storage.maintain(self.directory, 1000)
        self.assertFalse(path.exists())
        self.assertFalse(self.storage.pending)

    def test_primary_admission_completes_while_bundle_finalization_hash_is_blocked(self):
        path = self.directory / "stall_20261218_160857_141675Z.etl"
        self.storage.prepare(path, 10000)
        path.write_bytes(b"trace")
        path.with_suffix(".json").write_text("{}")
        hashing, release = Event(), Event()
        original_hash = self.storage._hash
        def blocked_hash(member):
            hashing.set()
            if not release.wait(5):
                raise OSError("test hashing timed out")
            return original_hash(member)
        with patch.object(self.storage, "_hash", side_effect=blocked_hash), ThreadPoolExecutor(2) as workers:
            completion = workers.submit(self.storage.complete, path, path.with_suffix(".json"))
            try:
                self.assertTrue(hashing.wait(5))
                workers.submit(self.storage.prepare, self.directory / "next.etl", 10000,
                               allow_rotation=False).result(timeout=2)
                self.assertIn(str(path), self.storage.pending)
                self.assertFalse(completion.done())
            finally:
                release.set()
            completion.result(timeout=5)
        self.assertTrue(path.with_suffix(".capture.json").exists())

    def test_finalization_retains_changed_member_without_publishing_receipt(self):
        path = self.directory / "stall_20261218_160857_141675Z.etl"
        self.storage.prepare(path, 10000)
        path.write_bytes(b"trace")
        path.with_suffix(".json").write_text("{}")
        original_hash = self.storage._hash
        def changed_hash(member):
            digest = original_hash(member)
            if member == path:
                member.write_bytes(b"changed by another writer")
            return digest
        with patch.object(self.storage, "_hash", side_effect=changed_hash), \
                self.assertRaisesRegex(OSError, "changed during finalization"):
            self.storage.complete(path, path.with_suffix(".json"))
        self.assertFalse(path.with_suffix(".capture.json").exists())
        self.assertIn(str(path), self.storage.pending)

    def test_pending_reservations_cannot_be_reused_or_rotated(self):
        with patch.object(etw, "TRACE_BUDGET_BYTES", 1000):
            path = self.directory / "pending.etl"
            self.storage.prepare(path, 600)
            path.write_bytes(b"primary")
            with self.assertRaises(OSError):
                self.storage.prepare(self.directory / "new.etl", 600)
        self.assertEqual(path.read_bytes(), b"primary")

    def test_completion_requires_matching_json_and_never_overwrites_receipt(self):
        path = self.bundle(1)
        original = path.with_suffix(".capture.json").read_bytes()
        self.storage.pending[str(path)] = 10000
        with self.assertRaises(OSError):
            self.storage.complete(path, self.directory / "other.json")
        with self.assertRaises(FileExistsError):
            self.storage.complete(path, path.with_suffix(".json"))
        self.assertEqual(path.with_suffix(".capture.json").read_bytes(), original)
        self.assertIn(str(path), self.storage.pending)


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
