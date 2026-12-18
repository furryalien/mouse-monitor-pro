"""Mock-only validation: never registers for live input or creates a native HWND."""

import ctypes
from copy import deepcopy
import json
import threading
import time
import unittest
from unittest.mock import Mock, patch

import input_capture as capture


class FakeNative:
    def __init__(self):
        self.opened = threading.Event()
        self.closed = threading.Event()
        self.pulse = threading.Event()
        self.owner = None
        self.pump_error = False
        self.close_error = False

    def open(self, consume, error, cancelled):
        self.owner = threading.get_ident()
        self.consume, self.error, self.cancelled = consume, error, cancelled
        self.opened.set()

    def pump(self):
        if self.pump_error:
            raise OSError("private device path must not escape")
        self.pulse.wait(.002)

    def wake(self):
        self.pulse.set()

    def close(self):
        if threading.get_ident() != self.owner:
            raise AssertionError("cleanup on wrong thread")
        self.closed.set()
        if self.close_error:
            raise OSError("sensitive cleanup exception")


class RecorderTests(unittest.TestCase):
    def make(self, **kwargs):
        native = FakeNative()
        recorder = capture.RawMouseRecorder(_native_factory=lambda: native, **kwargs)
        self.addCleanup(self.cleanup, recorder)
        return recorder, native

    @staticmethod
    def cleanup(recorder):
        try:
            recorder.stop()
        except RuntimeError:
            pass

    def seeded(self, **kwargs):
        recorder, native = self.make(**kwargs)
        recorder._started = 70.0
        recorder._stopped = 106.0
        recorder._status = "running"
        return recorder

    @staticmethod
    def packet(recorder, stamp, handle=123456789, movement=True, button=False,
               wheel=False, age=2, metadata=None):
        recorder._consume(handle, stamp, movement, button, wheel, age,
                          metadata or (lambda h: {"button_count": 5, "sample_rate_hz": 1000}))

    def test_import_and_construction_are_opt_in(self):
        factory = Mock()
        recorder = capture.RawMouseRecorder(_native_factory=factory)
        self.assertEqual(recorder.report()["status"], "not_started")
        self.assertFalse(recorder.stop()["capture_may_be_active"])
        self.assertEqual(recorder.for_incident(time.perf_counter())["devices"], [])
        factory.assert_not_called()
        self.assertIsNone(recorder._thread)

    def test_metadata_report_does_not_iterate_packets_or_aggregate_bins(self):
        recorder = self.seeded()
        self.packet(recorder, 100)

        class NoPacketIteration(capture.deque):
            def __iter__(self):
                raise AssertionError("metadata polling must not copy packets")

        with patch.object(recorder, "_packets", NoPacketIteration(recorder._packets)), \
                patch.object(recorder, "_bins", side_effect=AssertionError("no bins")):
            result = recorder.report(include_bins=False)
        self.assertEqual(result["retained_packet_count"], 1)
        self.assertEqual(result["retained_last_receipt"], 100)
        self.assertNotIn("bins", result)
        self.assertNotIn("bins_origin", result)
        self.assertNotIn("bin_ms", result)
        self.assertEqual(result["status"], "running")

    def test_dedicated_thread_owns_open_and_close_single_use(self):
        recorder, native = self.make()
        self.assertEqual(recorder.start()["status"], "running")
        self.assertNotEqual(native.owner, threading.get_ident())
        self.assertEqual(recorder.report()["native_thread_id"], recorder._thread.native_id)
        self.assertTrue(recorder.report()["capture_may_be_active"])
        result = recorder.stop()
        self.assertEqual(result["status"], "stopped")
        self.assertTrue(result["cleanup_confirmed"])
        self.assertFalse(result["capture_may_be_active"])
        self.assertTrue(native.closed.is_set())
        self.assertEqual(recorder.stop()["status"], "stopped")
        with self.assertRaises(RuntimeError):
            recorder.start()

    def test_incident_trigger_alignment_boundaries_and_overlapping_counts(self):
        recorder = self.seeded()
        for stamp in (69.999, 70, 70.049, 70.05, 99.999, 100, 104.999, 105):
            self.packet(recorder, stamp, button=True)
        result = recorder.for_incident(100)
        self.assertEqual(len(result["bins"]), 700)
        self.assertEqual(result["bins"][0]["offset_ms"], -30000)
        self.assertEqual(result["bins"][-1]["offset_ms"], 4950)
        self.assertEqual(result["bins"][0]["packets"], 2)
        self.assertEqual(result["bins"][1]["packets"], 1)
        self.assertEqual(result["bins"][600]["packets"], 1)
        self.assertEqual(sum(b["packets"] for b in result["bins"]), 6)
        self.assertEqual(sum(b["button_packets"] for b in result["bins"]), 6)
        self.assertEqual(sum(b["movement_packets"] for b in result["bins"]), 6)
        self.assertFalse(result["pre_window_truncated"])
        self.assertFalse(result["post_window_incomplete"])

    def test_age_aggregation_unknown_age_wheel_and_no_motion(self):
        recorder = self.seeded()
        self.packet(recorder, 100, movement=False, button=True, age=7)
        self.packet(recorder, 100.01, movement=False, wheel=True, age=None)
        row = recorder.for_incident(100)["bins"][600]
        self.assertEqual((row["packets"], row["movement_packets"],
                          row["button_packets"], row["wheel_packets"]), (2, 0, 1, 1))
        self.assertEqual((row["message_age_samples"], row["message_age_sum_ms"],
                          row["message_age_max_ms"]), (1, 7, 7))
        self.assertEqual((row["first_receipt"], row["last_receipt"]), (100, 100.01))
        self.assertEqual(list(row["devices"].values()),
                         [{"packets": 2, "movement_packets": 0,
                           "button_packets": 1, "wheel_packets": 1}])

    def test_clipped_end_does_not_wait_or_invent_post_trigger_coverage(self):
        recorder = self.seeded()
        self.packet(recorder, 100.01)
        self.packet(recorder, 100.1)
        result = recorder.for_incident(100, end=100.05)
        self.assertTrue(result["post_window_incomplete"])
        self.assertEqual(sum(b["packets"] for b in result["bins"]), 1)
        self.assertEqual(result["bins"][602]["coverage"], "partial_or_unavailable")
        recorder._stopped = 101
        self.assertEqual(recorder.for_incident(100)["effective_end"], 101)

    def test_retention_and_packet_caps_are_explicit_and_bounded(self):
        recorder = self.seeded(max_packets=2, retention_seconds=35)
        for stamp in (70, 71, 72):
            self.packet(recorder, stamp)
        self.assertEqual(len(recorder._packets), 2)
        result = recorder.for_incident(100)
        self.assertEqual(result["capacity_dropped_packets"], 1)
        self.assertTrue(result["packet_loss"])
        self.assertEqual(result["bins"][0]["coverage"], "partial_or_unavailable")
        self.packet(recorder, 110)
        self.assertEqual(len(recorder._packets), 1)
        self.assertEqual(recorder._expired, 2)
        recorder._stopped = 150
        self.assertEqual(sum(b["packets"] for b in recorder.report()["bins"]), 0)
        self.assertEqual(recorder._expired, 3)

    def test_devices_have_session_pseudonyms_safe_allowlist_and_cap(self):
        recorder = self.seeded(max_devices=1)
        safe = lambda h: {"button_count": 5, "sample_rate_hz": 1000,
                          "serial": "SECRET", "device_path": "PRIVATE", "transport": "USB"}
        self.packet(recorder, 100, metadata=safe)
        self.packet(recorder, 100.01, metadata=safe)
        self.packet(recorder, 100.02, handle=99, metadata=safe)
        result = recorder.for_incident(100)
        self.assertEqual(len(result["devices"]), 1)
        self.assertEqual(result["device_limit_dropped_packets"], 1)
        self.assertEqual(result["devices"][0]["transport"], "unknown")
        self.assertEqual(result["devices"][0]["button_count"], 5)
        self.assertEqual(result["bins"][600]["coverage"], "partial_or_unavailable")
        other = self.seeded()
        self.packet(other, 100)
        self.assertNotEqual(result["devices"][0]["device_id"],
                            other.report()["devices"][0]["device_id"])
        encoded = json.dumps(result, allow_nan=False)
        for forbidden in ("SECRET", "PRIVATE", "123456789", "device_path", "serial"):
            self.assertNotIn(forbidden, encoded)
        self.assertTrue(all(isinstance(key, bytes) for key in recorder._devices))
        result["devices"][0]["button_count"] = 999
        self.assertEqual(recorder.report()["devices"][0]["button_count"], 5)

    def test_null_device_is_not_labeled_injected_and_metadata_is_not_queried(self):
        recorder = self.seeded()
        metadata = Mock(side_effect=AssertionError)
        self.packet(recorder, 100, handle=0, metadata=metadata)
        metadata.assert_not_called()
        self.assertIsNone(recorder.report()["devices"][0]["button_count"])
        self.assertNotIn("injected", json.dumps(recorder.report()))

    def test_invalid_configuration_and_nonfinite_incident_times(self):
        for kwargs in ({"max_packets": True}, {"max_devices": 0},
                       {"max_duration": float("inf")}, {"retention_seconds": 34},
                       {"wait_timeout": 11}):
            with self.assertRaises(ValueError):
                capture.RawMouseRecorder(**kwargs)
        recorder, _ = self.make()
        for trigger, end in ((float("nan"), None), (100, float("inf")), (100, 99)):
            with self.assertRaises(ValueError):
                recorder.for_incident(trigger, end)

    def test_initial_and_final_incidents_replace_bins_instead_of_adding_counts(self):
        recorder = self.seeded()
        self.packet(recorder, 100)
        initial = recorder.for_incident(100, end=100.05)
        self.packet(recorder, 102, button=True)
        final = recorder.for_incident(100, end=105)
        self.assertEqual((initial["session_id"], initial["event_time"]),
                         (final["session_id"], final["event_time"]))
        merged = {b["offset_ms"]: b for b in initial["bins"]}
        merged.update({b["offset_ms"]: b for b in final["bins"]})
        self.assertEqual(sum(b["packets"] for b in merged.values()), 2)
        self.assertEqual(final["retained_first_receipt"], 100)
        self.assertEqual(final["retained_last_receipt"], 102)
        self.assertEqual(final["retained_packet_count"], 2)
        self.assertEqual((final["available_start"], final["available_end"]), (70, 106))

    def test_report_does_not_wait_on_native_metadata_or_expose_partial_devices(self):
        recorder = self.seeded()
        entered, release = threading.Event(), threading.Event()
        def metadata(handle):
            entered.set()
            release.wait(1)
            return {"button_count": -1, "sample_rate_hz": True}
        worker = threading.Thread(target=lambda: self.packet(recorder, 100, metadata=metadata))
        worker.start()
        try:
            self.assertTrue(entered.wait(1))
            self.assertEqual(recorder.report()["devices"], [])
        finally:
            release.set()
            worker.join(1)
        device = recorder.report()["devices"][0]
        self.assertIsNone(device["button_count"])
        self.assertIsNone(device["sample_rate_hz"])

    def test_start_failure_and_error_privacy(self):
        recorder, native = self.make()
        def fail(*args):
            native.owner = threading.get_ident()
            raise OSError("SECRET path serial")
        native.open = fail
        with self.assertRaises(RuntimeError):
            recorder.start()
        result = recorder.stop()
        self.assertEqual(result["status"], "startup_failed")
        self.assertTrue(result["error_count"])
        self.assertNotIn("SECRET", json.dumps(result))

    def test_packet_failure_is_not_reported_as_successful_stop(self):
        recorder, native = self.make()
        recorder.start()
        native.error("packet", OSError("SECRET"))
        native.cancelled.set()
        result = recorder.stop()
        self.assertEqual(result["status"], "capture_failed")
        self.assertTrue(result["errors"])

    def test_message_loop_and_cleanup_failures_are_explicit(self):
        recorder, native = self.make()
        recorder.start()
        native.pump_error = True
        self.assertTrue(native.closed.wait(1))
        self.assertEqual(recorder.stop()["status"], "capture_failed")
        recorder2, native2 = self.make()
        recorder2.start()
        native2.close_error = True
        with self.assertRaises(RuntimeError):
            recorder2.stop()
        self.assertEqual(recorder2.report()["status"], "shutdown_failed")
        self.assertFalse(recorder2.report()["cleanup_confirmed"])

    def test_duration_limit_automatically_stops_without_input(self):
        recorder, native = self.make(max_duration=.05)
        recorder.start()
        self.assertTrue(native.closed.wait(1))
        result = recorder.stop()
        self.assertEqual(result["stop_reason"], "duration_limit")
        self.assertFalse(result["capture_may_be_active"])

    def test_default_capture_survives_five_minutes_and_remains_bounded(self):
        recorder, native = self.make()
        with patch.object(capture.time, "perf_counter", return_value=100):
            recorder.start()
        pumped = threading.Event()
        native.pump = lambda: pumped.set()
        with patch.object(capture.time, "perf_counter", return_value=500):
            self.assertTrue(pumped.wait(1))
            self.assertFalse(native.closed.is_set())
            self.packet(recorder, 100)
            self.packet(recorder, 500)
            self.assertEqual(recorder.report()["retained_packet_count"], 1)
            recorder.stop()
        self.assertTrue(native.closed.is_set())
        self.assertNotEqual(recorder.report()["stop_reason"], "duration_limit")

    def test_concurrent_recorders_do_not_replace_registration(self):
        first, _ = self.make()
        second, second_native = self.make()
        first.start()
        with self.assertRaises(RuntimeError):
            second.start()
        self.assertFalse(second_native.opened.is_set())
        self.assertEqual(first.report()["status"], "running")

    def test_stop_timeout_is_visible_and_retry_can_confirm_shutdown(self):
        recorder, native = self.make(wait_timeout=.02)
        release = threading.Event()
        entered = threading.Event()

        def stuck():
            entered.set()
            release.wait(1)

        native.pump = stuck
        recorder.start()
        self.assertTrue(entered.wait(1))
        try:
            with self.assertRaises(RuntimeError):
                recorder.stop()
            result = recorder.report()
            self.assertEqual(result["status"], "stop_timeout")
            self.assertTrue(result["capture_may_be_active"])
            self.assertFalse(result["cleanup_confirmed"])
        finally:
            release.set()
            recorder._thread.join(1)
        self.assertFalse(recorder.stop()["capture_may_be_active"])

    def test_start_timeout_cancels_late_start(self):
        recorder, native = self.make(wait_timeout=.01)
        release = threading.Event()
        original = native.open

        def delayed(*args):
            release.wait(1)
            original(*args)

        native.open = delayed
        try:
            with self.assertRaises(RuntimeError):
                recorder.start()
            self.assertTrue(recorder._cancel.is_set())
            self.assertEqual(recorder.report()["status"], "startup_timeout")
        finally:
            release.set()
            recorder._thread.join(1)
        self.assertFalse(recorder.stop()["capture_may_be_active"])
        self.assertTrue(native.closed.is_set())


class MergeTests(unittest.TestCase):
    def setUp(self):
        self.recorder = capture.RawMouseRecorder(_native_factory=Mock())
        self.recorder._status = "running"
        self.recorder._started = 70.0
        self.recorder._stopped = 100.0
        RecorderTests.packet(self.recorder, 70.01)
        RecorderTests.packet(self.recorder, 99.99, button=True)
        self.initial = self.recorder.for_incident(100)

    def current(self, end):
        self.recorder._stopped = end
        return self.recorder.for_incident(100)

    def test_all_700_final_bins_exist_after_eviction_and_initial_prebins_survive(self):
        final = self.current(150)
        self.assertEqual(len(final["bins"]), 700)
        self.assertEqual(sum(b["packets"] for b in final["bins"]), 0)
        merged = capture.merge_incident(self.initial, final)
        self.assertEqual(sum(b["packets"] for b in merged["bins"]), 2)
        self.assertEqual(merged["bins"][0]["source"], "initial")
        self.assertEqual(merged["merge"]["gaps"],
                         [{"start_offset_ms": 0, "end_offset_ms": 5000}])
        self.assertEqual(merged["merge"]["bin_source_counts"],
                         {"initial": 600, "current": 0, "unavailable": 100})
        self.assertEqual(merged["available_start"], 110)
        self.assertEqual(merged["merge"]["snapshots"]["initial"]["available_start"], 70)
        json.dumps(merged, allow_nan=False)

    def test_middle_gap_remains_visible_between_initial_and_current_coverage(self):
        RecorderTests.packet(self.recorder, 104, button=True)
        final = self.current(143)
        merged = capture.merge_incident(self.initial, final)
        self.assertEqual(merged["merge"]["gaps"],
                         [{"start_offset_ms": 0, "end_offset_ms": 3000}])
        self.assertEqual(merged["bins"][0]["source"], "initial")
        self.assertEqual(merged["bins"][620]["source"], "unavailable")
        self.assertEqual(merged["bins"][680]["source"], "current")
        self.assertEqual(sum(b["packets"] for b in merged["bins"]), 3)
        self.assertFalse(merged["merge"]["coverage_complete"])

    def test_current_replaces_overlapping_counts_including_authoritative_zero(self):
        RecorderTests.packet(self.recorder, 99.99, button=True)
        final = self.current(105)
        merged = capture.merge_incident(self.initial, final)
        self.assertEqual(merged["bins"][599]["packets"], 2)
        self.assertEqual(merged["bins"][599]["source"], "current")
        final["bins"][599]["packets"] = 0
        final["bins"][599]["movement_packets"] = 0
        final["bins"][599]["button_packets"] = 0
        final["bins"][599]["devices"] = {}
        self.assertEqual(capture.merge_incident(self.initial, final)["bins"][599]["packets"], 0)

    def test_capacity_boundary_preserves_whole_initial_bin_and_partial_stays_partial(self):
        final = self.current(105)
        final["capacity_lost_through"] = 70.0
        final["bins"][0]["coverage"] = "partial_or_unavailable"
        final["bins"][0]["packets"] = 0
        merged = capture.merge_incident(self.initial, final)
        self.assertEqual(merged["bins"][0]["packets"], 1)
        self.assertEqual(merged["bins"][0]["source"], "initial")
        self.initial["bins"][0]["coverage"] = "partial_or_unavailable"
        merged = capture.merge_incident(self.initial, final)
        self.assertEqual(merged["bins"][0]["coverage"], "partial_or_unavailable")
        self.assertIn({"start_offset_ms": -30000, "end_offset_ms": -29950},
                      merged["merge"]["gaps"])

    def test_device_limit_loss_inside_retention_is_not_masked_by_initial(self):
        final = self.current(105)
        final["device_limit_dropped_packets"] = 1
        final["bins"][599]["coverage"] = "partial_or_unavailable"
        merged = capture.merge_incident(self.initial, final)
        self.assertEqual(merged["bins"][599]["source"], "current")
        self.assertEqual(merged["bins"][599]["coverage"], "partial_or_unavailable")

    def test_merge_is_non_mutating_and_rejects_mismatches_reversed_or_merged_inputs(self):
        final = self.current(105)
        before_initial, before_final = deepcopy(self.initial), deepcopy(final)
        merged = capture.merge_incident(self.initial, final)
        self.assertEqual(self.initial, before_initial)
        self.assertEqual(final, before_final)
        merged["bins"][0]["packets"] = 1000
        self.assertEqual(self.initial, before_initial)
        self.assertEqual(final, before_final)
        for key, value in (("session_id", "other"), ("native_thread_id", 99),
                           ("event_time", 101), ("bin_ms", 100), ("bins", []),
                           ("available_end", float("nan"))):
            bad = deepcopy(final)
            bad[key] = value
            with self.subTest(key=key), self.assertRaises(ValueError):
                capture.merge_incident(self.initial, bad)
        with self.assertRaises(ValueError):
            capture.merge_incident(final, self.initial)
        with self.assertRaises(ValueError):
            capture.merge_incident(merged, final)

    def test_worst_case_device_detail_exports_fit_shared_json_budget_without_live_input(self):
        sizes = {}
        for device_count in (16, 64):
            recorder = capture.RawMouseRecorder(
                max_devices=device_count, max_packets=262144,
                retention_seconds=120, _native_factory=Mock())
            recorder._status = "running"
            recorder._started, recorder._stopped = 1.0, 105.0
            for index in range(700):
                for device in range(device_count):
                    RecorderTests.packet(recorder, 70 + index * .05 + .001,
                                         handle=device + 1, age=0x7FFFFFFF,
                                         button=True, wheel=True)
            incident = recorder.for_incident(100)
            row = incident["bins"][0]
            self.assertEqual(row["packets"], device_count)
            self.assertEqual(len(row["devices"]), 2)
            self.assertEqual(row["omitted_device_count"], device_count - 2)
            self.assertEqual(row["omitted_device_packets"], device_count - 2)
            report = recorder.report()
            self.assertEqual(len(report["bins"]), 700)
            self.assertTrue(report["report_bins_truncated"])
            merged = capture.merge_incident(incident, incident)
            for name, result in (("report", report), ("incident", incident), ("merged", merged)):
                compact = len(json.dumps(result).encode("utf-8"))
                pretty = len(json.dumps(result, indent=2).encode("utf-8"))
                sizes[(device_count, name)] = (compact, pretty)
                self.assertLess(compact, 512 * 1024, sizes)
                self.assertLess(pretty, 1024 * 1024, sizes)
            factory = recorder._factory
            factory.assert_not_called()
            self.assertEqual(sum(b["packets"] for b in merged["bins"]), 700 * device_count)


class NativeTests(unittest.TestCase):
    def native(self):
        native = capture._Native.__new__(capture._Native)
        native.u, native.k = Mock(), Mock()
        native.hwnd, native.atom, native.registered = None, 0, False
        native.instance, native.name = 42, "test-owned-class"
        native.u.RegisterClassExW.return_value = 1
        native.u.CreateWindowExW.return_value = 987
        native.u.RegisterRawInputDevices.return_value = 1
        native.u.DefWindowProcW.return_value = 17
        native.u.GetRawInputDeviceInfoW.return_value = capture._INVALID
        native.registrations = Mock(return_value=[])
        return native

    def test_full_pump_batch_returns_without_waiting_on_already_seen_backlog(self):
        native = self.native()
        native.u.PeekMessageW.side_effect = [1] * 65 + [0]
        native.u.MsgWaitForMultipleObjects.return_value = 0
        native.pump()
        self.assertEqual(native.u.DispatchMessageW.call_count, 64)
        self.assertEqual(native.u.PeekMessageW.call_count, 64)
        native.u.MsgWaitForMultipleObjects.assert_not_called()
        native.pump()
        self.assertEqual(native.u.DispatchMessageW.call_count, 65)
        native.u.MsgWaitForMultipleObjects.assert_called_once_with(
            0, None, False, 50, 0x04FF)

    def test_continuous_backlog_still_returns_after_bounded_batch(self):
        native = self.native()
        native.u.PeekMessageW.return_value = 1
        native.pump()
        self.assertEqual(native.u.DispatchMessageW.call_count, 64)
        native.u.MsgWaitForMultipleObjects.assert_not_called()

    def test_idle_pump_wait_failure_remains_explicit(self):
        native = self.native()
        native.u.PeekMessageW.return_value = 0
        native.u.MsgWaitForMultipleObjects.return_value = capture._INVALID
        with self.assertRaises(capture._NativeError):
            native.pump()

    def test_registration_is_only_mouse_inputsink_and_cleanup_only_owned_window(self):
        native = self.native()
        registrations = []

        def register(ptr, count, size):
            item = ptr._obj
            registrations.append((item.page, item.usage, item.flags, item.target))
            self.assertEqual((count, size), (1, ctypes.sizeof(capture._Device)))
            return 1

        native.u.RegisterRawInputDevices.side_effect = register
        native.open(Mock(), Mock(), threading.Event())
        self.assertEqual(native.u.CreateWindowExW.call_args.args[8].value,
                         ctypes.c_void_p(-3).value)
        native.registrations.return_value = [capture._Device(1, 2, 0x100, 987)]
        native.close()
        self.assertEqual(registrations, [(1, 2, 0x100, 987), (1, 2, 1, None)])
        native.u.DestroyWindow.assert_called_once_with(987)
        native.u.UnregisterClassW.assert_called_once_with("test-owned-class", 42)

    def test_existing_registration_refused_and_replaced_registration_not_removed(self):
        native = self.native()
        native.registrations.return_value = [capture._Device(1, 2, 0, None)]
        with self.assertRaises(capture._NativeError):
            native.open(Mock(), Mock(), threading.Event())
        native.u.RegisterRawInputDevices.assert_not_called()
        native.hwnd, native.registered = 987, True
        native.registrations.return_value = [capture._Device(1, 2, 0x100, 222)]
        with self.assertRaises(capture._NativeError):
            native.close()
        native.u.RegisterRawInputDevices.assert_not_called()
        native.u.DestroyWindow.assert_called_once_with(987)

    def test_callback_reads_only_mouse_and_uses_wrapping_message_age_and_default_proc(self):
        native = self.native()
        native.open(Mock(), Mock(), threading.Event())
        consume, errors, cancelled = Mock(), Mock(), threading.Event()
        # Re-open only this mock object to install the test callbacks.
        native.open(consume, errors, cancelled)
        native.u.GetMessageTime.return_value = -5
        native.k.GetTickCount.return_value = 3

        def read(handle, command, ptr, size, header_size):
            raw = ptr._obj
            raw.header.kind, raw.header.size, raw.header.device = 0, ctypes.sizeof(raw), 888
            raw.mouse.x, raw.mouse.y = -90210, 12345
            raw.mouse.buttons.buttons.flags = 0x401
            return ctypes.sizeof(raw)

        native.u.GetRawInputData.side_effect = read
        with patch.object(capture.time, "perf_counter", return_value=100):
            self.assertEqual(native.proc(987, capture._WM_INPUT, 0, 777), 17)
        args = consume.call_args.args
        self.assertEqual(args[:6], (888, 100, True, True, True, 8))
        self.assertNotIn(-90210, args)
        self.assertNotIn(12345, args)
        errors.assert_not_called()
        native.u.DefWindowProcW.assert_called_with(987, capture._WM_INPUT, 0, 777)
        native.u.GetRawInputData.return_value = capture._INVALID
        native.u.GetRawInputData.side_effect = None
        native.proc(987, capture._WM_INPUT, 0, 777)
        self.assertTrue(cancelled.is_set())
        errors.assert_called_once()

    def test_stop_uses_only_owned_cancellation_without_window_messages(self):
        recorder = capture.RawMouseRecorder(_native_factory=FakeNative)
        recorder.start()
        try:
            with patch.object(recorder._native, "wake") as wake:
                recorder.stop()
            wake.assert_not_called()
        finally:
            recorder.stop()

    def test_inventory_and_native_abi_are_bounded(self):
        native = self.native()
        del native.registrations
        native.u.GetRegisteredRawInputDevices.return_value = capture._INVALID
        with self.assertRaises(capture._NativeError):
            native.registrations()
        args = native.u.GetRegisteredRawInputDevices.call_args.args
        self.assertEqual(len(args[0]), 256)
        self.assertEqual(ctypes.sizeof(capture._Mouse), 24)
        self.assertEqual(ctypes.sizeof(capture._Info), 32)
        self.assertEqual(ctypes.sizeof(capture._Header),
                         24 if ctypes.sizeof(ctypes.c_void_p) == 8 else 16)


if __name__ == "__main__":
    unittest.main()
