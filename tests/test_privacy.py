"""Windows privacy regressions. No window, tray, hardware query or input hook."""
from contextlib import ExitStack, chdir
from pathlib import Path
import gc
import json
import os
import tempfile
from threading import Event, Thread
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import mouse_info_app as app


PROCESS_QUEUE_LOOP = app.MainControlPanel.process_queue_loop


class PrivacyTests(unittest.TestCase):
    def setUp(self):
        stack = self.enterContext(ExitStack())
        self.work = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        self.local = self.work / "local"
        self.synced = self.work / "OneDrive"
        self.synced.mkdir()
        stack.enter_context(chdir(self.synced))
        stack.enter_context(patch.dict(os.environ, {
            "LOCALAPPDATA": str(self.local), "OneDrive": str(self.synced),
        }))
        stack.enter_context(patch.object(app.shell, "SHGetFolderPath", return_value=str(self.local)))
        self.probe = self.synced / ".write_test"
        self.probe.write_bytes(b"existing user file")
        # Exercise the real session lifecycle, replacing only UI and OS inputs.
        interp = app.tk.Tcl()
        for name in ("BooleanVar", "DoubleVar", "StringVar"):
            ctor = getattr(app.tk, name)
            stack.enter_context(patch.object(app.tk, name,
                                             lambda ctor=ctor, **kw: ctor(interp, **kw)))
        for obj, name in ((app, "MouseHardware"), (app, "LiveGraph"), (app, "StallHzGraph"),
                          (app.ttk, "Frame"), (app.threading, "Thread"),
                          (app.HeatmapManager, "refresh_screen_metrics"),
                          (app.MainControlPanel, "setup_ui"),
                          (app.MainControlPanel, "update_tray_loop"),
                          (app.MainControlPanel, "process_queue_loop")):
            stack.enter_context(patch.object(obj, name))
        stack.enter_context(patch.object(app.mouse, "Listener"))
        raw_evidence = app.RawMouseRecorder()
        raw = stack.enter_context(patch.object(app, "RawMouseRecorder")).return_value
        raw.for_incident.side_effect = raw_evidence.for_incident
        raw.report.side_effect = raw_evidence.report
        stack.enter_context(patch.object(app, "capture_identities",
            side_effect=lambda ids, **kwargs: {"status": "available", "processes": [], "selected_pids": list(ids)}))
        tracker = stack.enter_context(patch.object(app, "FloatingTracker")).return_value
        tracker.dv_samples = []
        tracker.fault_counts = tracker.suspect_counts = {}
        tracker.wheel_ticks = tracker.wheel_zeros = tracker.wheel_reversals = 0
        app.setup_logging()
        self.panel = app.MainControlPanel(Mock())
        self.panel.export_controls = [Mock(), Mock(), Mock()]
        self.panel.btn_toggle = Mock()
        self.panel.log_status = Mock()
        self.panel.heatmap.screen_w = self.panel.heatmap.screen_h = 40
        self.panel.heatmap.screen_left = self.panel.heatmap.screen_top = 0

    def tearDown(self):
        self.panel.stop_session()
        self.panel = None
        self.doCleanups()
        gc.collect()

    def test_default_start_stop_and_exit_leave_no_records(self):
        with patch.object(app, "LightEtwRecorder") as recorder:
            for stop in (self.panel.stop_session, self.panel.shutdown):
                self.panel.toggle_tracker()
                stop()
            recorder.assert_not_called()
        self.assertFalse(self.local.exists())
        self.assertEqual(list(self.synced.iterdir()), [self.probe])
        self.assertEqual(self.probe.read_bytes(), b"existing user file")

    def test_input_settings_button_opens_windows_mouse_settings_without_starting_capture(self):
        with patch.object(app.os, "startfile") as launch, \
                patch.object(app.messagebox, "showerror") as error:
            self.panel.open_input_settings()
        launch.assert_called_once_with("ms-settings:mousetouchpad")
        error.assert_not_called()
        app.mouse.Listener.assert_not_called()
        self.assertFalse(self.local.exists())

    def test_input_settings_launch_failure_is_logged_and_shown(self):
        with patch.object(app.os, "startfile", side_effect=OSError("Settings unavailable")), \
                patch.object(app.messagebox, "showerror") as error, \
                self.assertLogs(level="ERROR"):
            self.panel.open_input_settings()
        t = self.panel.tr()
        error.assert_called_once_with(t["open_input_settings"], t["input_settings_error"],
                                      parent=self.panel.root)

    def test_exports_are_independent(self):
        for opt, folder, ext in (("enable_summary", "logs", ".txt"),
                                 ("enable_logging", "logs", ".csv"),
                                 ("enable_heatmap", "heatmaps", ".png")):
            with self.subTest(opt=opt):
                var = getattr(self.panel, opt)
                var.set(True)
                self.panel.toggle_tracker()
                self.panel.heatmap.update(10, 10)
                self.panel.stop_session()
                var.set(False)
                files = [p for p in self.local.rglob("*") if p.is_file()]
                self.assertEqual(len(files), 1)
                self.assertEqual(files[0].parent, self.local / "MouseMonitorPro" / folder)
                self.assertEqual(files[0].suffix, ext)
                self.assertGreater(files[0].stat().st_size, 0)
                files[0].unlink()

    def test_summary_cannot_be_enabled_retroactively(self):
        self.panel.toggle_tracker()
        for control in self.panel.export_controls:
            control.state.assert_called_with(["disabled"])
        self.panel.enable_summary.set(True)
        self.panel.shutdown()
        self.assertFalse(self.local.exists())

    def test_unavailable_or_synced_destination_never_falls_back(self):
        for bad in ("", ".", "C:relative", r"\\server\share", str(self.work / "not-appdata")):
            with self.subTest(local=bad), patch.dict(os.environ, LOCALAPPDATA=bad):
                with self.assertRaises(OSError):
                    app.export_dir("logs")
        with patch.dict(os.environ, OneDrive=str(self.local)):
            with self.assertRaises(OSError):
                app.export_dir("logs")
        self.assertEqual(list(self.synced.iterdir()), [self.probe])
        self.assertEqual(self.probe.read_bytes(), b"existing user file")

    def test_exports_do_not_overwrite_existing_files(self):
        path = self.work / "occupied"
        path.write_bytes(b"keep")
        for var in (self.panel.enable_logging, self.panel.enable_heatmap, self.panel.enable_summary):
            var.set(True)
        with patch.object(app, "unique_path", return_value=str(path)), self.assertLogs(level="ERROR"):
            self.panel.toggle_tracker()
            self.panel.heatmap.update(10, 10)
            self.panel.stop_session()
        self.assertEqual(path.read_bytes(), b"keep")

    def test_late_callbacks_do_not_cross_sessions(self):
        self.panel.toggle_tracker()
        old = dict(app.mouse.Listener.call_args.kwargs)
        with patch.object(self.panel.listener, "stop", side_effect=OSError("stop failed")), \
                self.assertLogs(level="ERROR"):
            self.panel.stop_session()
        self.panel.toggle_tracker()
        for name, args in (("on_move", (10, 10)), ("on_click", (10, 10, "Button.left", True)),
                           ("on_scroll", (10, 10, 0, 1))):
            self.assertIs(old[name](*args), False)
        self.assertTrue(self.panel.data_queue.empty())
        app.mouse.Listener.call_args.kwargs["on_move"](10, 10, False)
        self.assertEqual(self.panel.data_queue.qsize(), 1)

    def test_failed_start_restores_idle_state(self):
        self.panel.enable_logging.set(True)
        app.mouse.Listener.return_value.start.side_effect = RuntimeError("not available")
        with self.assertLogs(level="WARNING"):
            self.panel.toggle_tracker()
        self.assertIsNone(self.panel.listener)
        self.assertIsNone(self.panel.tracker)
        self.assertIsNone(self.panel.logger.file)
        self.panel.log_status.config.assert_called_with(text=self.panel.tr()["listener_failed"])

    def test_csv_write_error_stops_recording_and_is_reported(self):
        self.panel.enable_logging.set(True)
        self.panel.toggle_tracker()
        handle = self.panel.logger.file
        self.panel.logger.writer = Mock()
        self.panel.logger.writer.writerow.side_effect = OSError("disk full")
        with self.assertLogs(level="ERROR"):
            self.panel.logger.log("Move", "", 0, 0, 0, 0)
        self.assertTrue(handle.closed)
        self.assertFalse(self.panel.logger.is_active)
        self.panel.stop_session()
        self.panel.log_status.config.assert_called_with(text=self.panel.tr()["log_failed"])

    def test_periodic_drain_yields_and_stop_drains_remainder(self):
        self.panel.toggle_tracker()
        for _ in range(300):
            self.panel.on_scroll(10, 10, 0, 1)
        self.panel.process_events(limit=256)
        self.assertEqual(self.panel.data_queue.qsize(), 44)
        self.panel.stop_session()
        self.assertTrue(self.panel.data_queue.empty())
        self.assertEqual(self.panel.total_events, 300)

    def test_taskbar_default_and_live_switch_preserve_session(self):
        self.panel.toggle_tracker()
        tracker = self.panel.tracker
        self.assertEqual(app.FloatingTracker.call_args.kwargs["position_mode"], "taskbar")
        tracker.hz = 125
        tracker.show_config = dict.fromkeys(("cps", "accel", "faults", "pos"), False)
        with patch.object(app.ImageTk, "PhotoImage"):
            self.panel.update_taskbar()
            self.assertTrue(self.panel.taskbar_title.startswith("125 Hz"))
            self.panel.root.iconphoto.assert_called_once()
            self.panel.input_notice = "input_elevated"
            self.panel.update_taskbar()
            self.assertEqual(self.panel.taskbar_icon_value, "--")
            self.assertNotIn("125 Hz", self.panel.taskbar_title)
            self.panel.set_display_location("cursor")
            tracker.set_position_mode.assert_called_with("cursor")
            self.assertEqual(self.panel.taskbar_title, app.window_title("English"))
            self.panel.set_display_location("taskbar")
            tracker.set_position_mode.assert_called_with("taskbar")
        self.assertIs(self.panel.tracker, tracker)
        app.mouse.Listener.assert_called_once()

    def test_real_delayed_event_writes_a_private_snapshot_even_on_stop(self):
        p = self.panel
        p.enable_stalls.set(True)
        performance = {"status": "available", "samples": [{"offset_from_stall_ms": 12}]}
        with patch.object(app, "PerformanceSampler") as sampler, \
                patch.object(app.threading, "Thread", Thread), \
                patch.object(app, "foreground_input_notice", return_value=None), \
                patch.object(app.win32api, "GetTickCount", return_value=40):
            sampler.return_value.for_incident.return_value = performance
            p.toggle_tracker()
            callbacks = app.mouse.Listener.call_args.kwargs
            # Exercise timestamp wrap and the actual listener -> queue -> file path.
            self.assertTrue(callbacks["win32_event_filter"](0, SimpleNamespace(time=2**32 - 80)))
            callbacks["on_scroll"](12345, 67890, 0, 1, True)  # injected: ignored
            p.process_events()
            self.assertEqual(p.stalls.count, 0)
            callbacks["on_scroll"](12345, 67890, 0, 1, False)
            p.stop_session()
            sampler.return_value.start.assert_called_once()
            sampler.return_value.stop.assert_called_once()
        files = list(self.local.rglob("*.*"))
        self.assertEqual(len(files), 1)
        self.assertEqual(files[0].parent, self.local / "MouseMonitorPro" / "stalls")
        record = json.loads(files[0].read_text(encoding="utf-8"))
        self.assertEqual(record["performance"], performance)
        self.assertEqual(record["evidence"], [{"kind": "delayed_windows_input", "duration_ms": 120,
                                              "input_type": "scroll"}])
        self.assertFalse(record["post_window_complete"])
        self.assertEqual(record["timing_bins"][0]["events"], 1)
        self.assertEqual(p.stalls_saved, 1)
        self.assertEqual(len(p.stall_markers), 1)
        at, duration = p.stall_markers[0]
        self.assertAlmostEqual((at - p.session_perf0) * 1000, record["session_offset_ms"], places=1)
        self.assertEqual(duration, 120)
        self.assertFalse(any(k in record["timing_bins"][0] for k in ("x", "y", "button")))
        event = record["event_timings"][0]
        self.assertEqual(event["windows_event_tick_ms"], 2**32 - 80)
        self.assertEqual(event["hook_tick_ms"], 40)
        self.assertEqual(event["delivery_ms"], 120)
        self.assertLessEqual(event["hook_perf_counter_s"], event["enqueue_perf_counter_s"])
        self.assertLessEqual(event["enqueue_perf_counter_s"], event["dequeue_perf_counter_s"])
        self.assertFalse(any(k in event for k in ("x", "y", "button")))
        self.assertEqual(record["monitor"]["pid"], os.getpid())
        self.assertIn("hook", record["monitor"]["thread_ids"])
        self.assertEqual(len(record["session_context"]["artifact_sha256"]), 64)
        self.assertFalse(record["session_context"]["settings"]["csv_enabled"])
        self.assertIn("utc_anchor", record["clock"])

    def test_etw_opt_in_saves_companion_and_stops_after_pending_exports(self):
        p = self.panel
        p.enable_stalls.set(True)
        p.enable_etw.set(True)
        with patch.object(app, "LightEtwRecorder") as recorder, \
                patch.object(app, "PerformanceSampler") as sampler, \
                patch.object(app.threading, "Thread", Thread), \
                patch.object(app, "foreground_input_notice", return_value=None), \
                patch.object(app.win32api, "GetTickCount", return_value=200):
            etw = recorder.return_value
            etw.snapshot_post.return_value = {"status": "saved"}
            etw.error = None
            etw.handle.value = 123
            sampler.return_value.for_incident.return_value = {"status": "warming_up", "samples": []}

            def snap(path, at, cutoff):
                self.assertEqual(etw.stop.call_count, 0)
                self.assertTrue(p.stalls is None or at <= app.time.perf_counter())
                Path(path).write_bytes(b"trace")
                return {"status": "saved", "file": Path(path).name, "size_bytes": 5}

            etw.snapshot.side_effect = snap
            p.toggle_tracker()
            callbacks = app.mouse.Listener.call_args.kwargs
            callbacks["win32_event_filter"](0, SimpleNamespace(time=80))
            callbacks["on_scroll"](0, 0, 0, 1, False)
            p.stop_session()
            etw.start.assert_called_once()
            etw.snapshot.assert_called_once()
            etw.stop.assert_called_once()
        path = next(self.local.rglob("*.json"))
        record = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(record["etw"]["status"], "saved")
        self.assertEqual(record["etw"]["file"], path.with_suffix(".etl").name)
        self.assertEqual(path.with_suffix(".etl").read_bytes(), b"trace")
        self.assertTrue(record["session_context"]["settings"]["etw_enabled"])
        self.assertEqual(record["etw"]["identities"]["selected_pids"], [os.getpid()])

    def test_etw_start_failure_is_visible_and_preserves_json(self):
        p = self.panel
        p.enable_stalls.set(True)
        p.enable_etw.set(True)
        with patch.object(app, "LightEtwRecorder") as recorder, \
                patch.object(app, "PerformanceSampler") as sampler, \
                patch.object(app.threading, "Thread", Thread), \
                patch.object(app, "foreground_input_notice", return_value=None), \
                patch.object(app.win32api, "GetTickCount", return_value=200):
            etw = recorder.return_value
            etw.snapshot_post.return_value = {"status": "saved"}
            etw.error = "Access denied"
            etw.handle.value = 0
            etw.snapshot.return_value = {"status": "start_failed", "error": etw.error}
            sampler.return_value.for_incident.return_value = {"status": "warming_up", "samples": []}
            p.toggle_tracker()
            self.assertIn("Access denied", p.etw_status.get())
            callbacks = app.mouse.Listener.call_args.kwargs
            callbacks["win32_event_filter"](0, SimpleNamespace(time=80))
            callbacks["on_scroll"](0, 0, 0, 1, False)
            p.stop_session()
        record = json.loads(next(self.local.rglob("*.json")).read_text(encoding="utf-8"))
        self.assertEqual(record["etw"]["status"], "start_failed")
        app.capture_identities.assert_not_called()
        self.assertFalse(list(self.local.rglob("*.etl")))
        self.assertEqual(p.stalls_saved, 1)

    def test_raw_start_failure_preserves_json_and_etw_cleanup(self):
        self._raw_failure_session("start")

    def test_raw_stop_failure_preserves_json_and_etw_cleanup(self):
        self._raw_failure_session("stop")

    def _raw_failure_session(self, phase):
        p = self.panel
        p.enable_stalls.set(True)
        p.enable_etw.set(True)
        raw = app.RawMouseRecorder.return_value
        getattr(raw, phase).side_effect = RuntimeError("raw_" + phase + "_failed")
        with patch.object(app, "LightEtwRecorder") as recorder, \
                patch.object(app, "PerformanceSampler") as sampler, \
                patch.object(app.threading, "Thread", Thread), \
                patch.object(app, "foreground_input_notice", return_value=None), \
                patch.object(app.win32api, "GetTickCount", return_value=200):
            etw = recorder.return_value
            etw.snapshot_post.return_value = {"status": "saved"}
            etw.error = None
            etw.handle.value = 123
            etw.snapshot.return_value = {"status": "snapshot_failed", "error": "test"}
            sampler.return_value.for_incident.return_value = {"status": "warming_up", "samples": []}
            p.toggle_tracker()
            if phase == "start":
                self.assertIn("raw_start_failed", p.etw_status.get())
            writer, trace_writer = p.stall_writer, p.stall_trace_writer
            callbacks = app.mouse.Listener.call_args.kwargs
            callbacks["win32_event_filter"](0, SimpleNamespace(time=80))
            callbacks["on_scroll"](0, 0, 0, 1, False)
            p.stop_session()
            etw.stop.assert_called_once()
            self.assertTrue(writer._shutdown)
            self.assertTrue(trace_writer._shutdown)
        self.assertEqual(p.stalls_saved, 1)
        record = json.loads(next(self.local.rglob("*.json")).read_text(encoding="utf-8"))
        self.assertIn("raw_input", record)
        if phase == "stop":
            self.assertIs(p.stall_raw_input, raw, "Retain failed cleanup ownership for retry")
            self.assertIn("raw_stop_failed", p.etw_status.get())
            raw.stop.side_effect = None

    def test_etw_flush_does_not_wait_for_json_post_window(self):
        p = self.panel
        p.enable_stalls.set(True)
        p.enable_etw.set(True)
        trace_saved, release_json = Event(), Event()
        with patch.object(app, "LightEtwRecorder") as recorder, \
                patch.object(app, "PerformanceSampler") as sampler, \
                patch.object(app.threading, "Thread", Thread), \
                patch.object(app.StallDetector, "wait_for_ui",
                             side_effect=lambda target: release_json.wait(10)), \
                patch.object(app, "foreground_input_notice", return_value=None), \
                patch.object(app.win32api, "GetTickCount", return_value=200):
            etw = recorder.return_value
            etw.snapshot_post.return_value = {"status": "saved"}
            etw.error = None
            etw.handle.value = 123
            sampler.return_value.for_incident.return_value = {"status": "warming_up", "samples": []}

            def snap(path, at, cutoff):
                trace_saved.set()
                return {"status": "saved", "file": Path(path).name}

            etw.snapshot.side_effect = snap
            p.toggle_tracker()
            try:
                callbacks = app.mouse.Listener.call_args.kwargs
                callbacks["win32_event_filter"](0, SimpleNamespace(time=80))
                callbacks["on_scroll"](0, 0, 0, 1, False)
                p.process_events()
                self.assertTrue(trace_saved.wait(5), "ETW waited for incident grouping")
                self.assertEqual(len(p.stall_writes), 0, "JSON should still await incident grouping")
                p.flush_stall(app.time.perf_counter() + .3)
                self.assertTrue(trace_saved.wait(5), "ETW waited behind the JSON post-window")
                self.assertFalse(p.stall_writes[0][0].done())
            finally:
                release_json.set()
                p.stop_session()

    def test_live_stall_opt_in_and_threshold_do_not_restart_monitor(self):
        p = self.panel
        with patch.object(app, "PerformanceSampler") as sampler, \
                patch.object(app.threading, "Thread", Thread), \
                patch.object(app, "foreground_input_notice", return_value=None), \
                patch.object(app.win32api, "GetTickCount", return_value=200) as tick:
            sampler.return_value.for_incident.return_value = {"status": "warming_up", "samples": []}
            p.toggle_tracker()
            tracker = p.tracker
            callbacks = app.mouse.Listener.call_args.kwargs

            def send():
                callbacks["win32_event_filter"](0, SimpleNamespace(time=80))
                callbacks["on_scroll"](0, 0, 0, 1, False)

            send()  # Pending from before opt-in: no timing collection or retrospective detection.
            tick.assert_not_called()
            p.enable_stalls.set(True)
            p.on_stall_toggle()
            p.process_events()
            self.assertFalse(p.stalls.bins)
            send()
            p.process_events()
            self.assertIsNotNone(p.stalls.incident)
            p.stall_threshold.set("250")
            p.on_stall_threshold_change()
            send()
            p.process_events()
            self.assertIsNone(p.stalls.incident)
            self.assertEqual(p.stalls.threshold_ms, 250)
            p.enable_stalls.set(False)
            p.on_stall_toggle()
            self.assertIsNone(p.stalls)
            self.assertEqual(p.stalls_saved, 1)
            record = json.loads(next(self.local.rglob("*.json")).read_text(encoding="utf-8"))
            self.assertEqual(record["threshold_ms"], 100)
            self.assertIs(p.tracker, tracker)
            app.mouse.Listener.assert_called_once()
            sampler.return_value.stop.assert_called_once()
            tick.reset_mock()
            send()
            tick.assert_not_called()
            p.stop_session()

    def test_ui_loop_records_its_own_delay_work_and_oldest_queued_event(self):
        p = self.panel
        p.stalls = app.StallDetector(100, 10)
        p.ui_loop_due = 11
        p.data_queue.put((("move", 12345, 67890, 12), {"delivery_ms": 0}))
        with patch.object(p, "process_events"), patch.object(p, "update_live_labels"), \
                patch.object(app.threading, "Thread", Thread), \
                patch.object(app.time, "perf_counter", side_effect=[13, 13.2]):
            PROCESS_QUEUE_LOOP(p)
        health = p.stalls.context(13, 13.2)["monitor"]["health_samples"][0]
        self.assertEqual(health["ui_lateness_ms"], 2000)
        self.assertEqual(health["ui_work_ms"], 200)
        self.assertEqual(health["queue_depth"], 1)
        self.assertEqual(health["oldest_queued_age_ms"], 1000)
        p.stalls = None


class StallGraphTests(unittest.TestCase):
    def test_histogram_uses_wall_time_and_distinguishes_zero_from_no_reading(self):
        values = app.StallHzGraph.bin_values([(4.99, 8000), (5, 0), (5.26, None),
                                              (19.85, 100), (20, 200)], now=20)
        self.assertEqual(values[0], 0)
        self.assertEqual(values[-1], 150)
        self.assertTrue(all(v is None for v in values[1:-1]))

    def test_flags_use_trigger_time_and_expire(self):
        graph = Mock(markers=[], plot_box=(10, 310, 20, 180, 100))
        graph.canvas.create_line.return_value = 10
        graph.canvas.create_polygon.return_value = 11
        args = (graph, [], [(4.9, 90), (12.5, 120)])
        app.StallHzGraph.render_recent(*args, 20, True, app.TRANSLATIONS["English"])
        graph.canvas.coords.assert_any_call(10, 160, 20, 160, 180)
        self.assertIn("120 ms", graph.legend_text)
        app.StallHzGraph.render_recent(*args, 28, False, app.TRANSLATIONS["English"])
        graph.canvas.itemconfigure.assert_any_call(10, state="hidden")
        self.assertNotIn("120 ms", graph.legend_text)


class PerformanceTests(unittest.TestCase):
    def test_disk_objects_are_reused_only_for_the_same_exact_process_lifetime(self):
        sampler = app.PerformanceSampler()
        handle = Mock()
        reports = [SimpleNamespace(bytes_read_count=n, bytes_written_count=2 * n) for n in (100, 500)]
        providers = [Mock(), Mock()]
        closes_during_probe = []
        for proc, report in zip(providers, reports):
            def read(report=report):
                closes_during_probe.append(handle.Close.call_count)
                return report
            proc.disk_usage.get_report.side_effect = read
        sampler.disk_provider = Mock(side_effect=providers)
        with patch.object(app.win32api, "OpenProcess", return_value=handle), \
                patch.object(app, "process_creation_time", side_effect=[101, 101, 102]):
            first = sampler._disk_counts(9)
            second = sampler._disk_counts(9)
            replacement = sampler._disk_counts(9)
        self.assertEqual([s[0] for s in (first, second, replacement)], [101, 101, 102])
        self.assertEqual([s[2] for s in (first, second, replacement)], [100, 100, 500])
        self.assertEqual(sampler.disk_provider.call_count, 2)
        self.assertEqual(closes_during_probe, [0, 1, 2])
        self.assertEqual(handle.Close.call_count, 3)

    def test_native_disk_access_failure_evicts_cache_without_escaping(self):
        sampler = app.PerformanceSampler()
        sampler.disk_provider = Mock()
        sampler.disk_info_cache[9] = (101, Mock())
        with patch.object(app.win32api, "OpenProcess",
                          side_effect=app.pywintypes.error(5, "OpenProcess", "Access denied")):
            self.assertIsNone(sampler._disk_counts(9))
        self.assertFalse(sampler.disk_info_cache)
        sampler.disk_provider.assert_not_called()

    def test_skipped_disk_sampling_preserves_baselines_and_does_not_report_idle(self):
        sampler = app.PerformanceSampler()
        sampler.disk_provider = Mock()
        sampler.monitor_pid = 9
        ids = {"app:9": 9}
        metrics = {k: {"app:9": 100} for k in sampler.PROCESS_COUNTERS}
        with patch.object(sampler, "_disk_counts",
                          side_effect=[(101, 10, 100, 200), (101, 14, 500, 600), (101, 20, 600, 700)]) as probe:
            sampler._process_rows(ids, metrics, False)
            sampler.disk_info_cache[14] = (201, Mock())
            skipped = sampler._process_rows(ids, metrics, True, collect_disk=False)
            probe.assert_called_once()
            self.assertEqual(sampler.disk_baseline[9][1], 10)
            self.assertIn(14, sampler.disk_info_cache)
            self.assertEqual(skipped["process_disk_status"], "skipped_cadence")
            self.assertIsNone(skipped["top_pids"]["sampled_disk_Bps"])
            self.assertIsNone(skipped["processes"][0]["disk_read_Bps"])
            measured = sampler._process_rows(ids, metrics, True)["processes"][0]
            self.assertNotIn(14, sampler.disk_info_cache)
            self.assertEqual((measured["disk_read_Bps"], measured["disk_interval_ms"]), (100, 4000))
            self.assertEqual(measured["disk_sample_perf_counter_s"], 14)
            stale = sampler._process_rows(ids, metrics, True)["processes"][0]
            self.assertIsNone(stale["disk_read_Bps"])
            self.assertEqual(stale["disk_status"], "interval_or_counter_reset")

    def test_disk_cache_is_cleared_before_com_uninitializes(self):
        sampler = app.PerformanceSampler()
        sampler.disk_info_cache[9] = (101, Mock())
        sampler.stop_event.set()
        with patch.object(app.pythoncom, "CoInitializeEx"), \
                patch.object(app.pythoncom, "CoUninitialize",
                             side_effect=lambda: self.assertFalse(sampler.disk_info_cache)), \
                patch.object(app.win32pdh, "OpenQuery", return_value=1), \
                patch.object(app.win32pdh, "CloseQuery"), patch.object(sampler, "_counter"):
            sampler._run()
        self.assertFalse(sampler.disk_info_cache)

    def test_process_ranking_cpu_share_and_disk_rates(self):
        sampler = app.PerformanceSampler()
        sampler.logical_cpus = 4
        sampler.monitor_pid = 12
        ids = {"alpha:12": 12, "beta:14": 14}
        metrics = {k: dict(zip(ids, v)) for k, v in {
            "cpu_percent": (180, 30), "working_set_bytes": (500, 1000),
            "io_read_Bps": (20, 3000), "io_write_Bps": (5, 0)}.items()}
        def counters(pid):
            if pid == 12:
                return (101, 10 + step, 900 + step * 45, 30 + step * 21)
            # Same PID, new process: never turn cumulative bytes into bogus rates.
            return (201 + step, 10 + step, 5000, 30)
        with patch.object(sampler, "_disk_counts", side_effect=counters):
            step = 0
            warm = sampler._process_rows(ids, metrics, warmed=False)
            self.assertTrue(all(r["disk_read_Bps"] is None and r["cpu_percent"] is None
                                for r in warm["processes"]))
            step = 2
            report = sampler._process_rows(ids, metrics, warmed=True)
        a, b = report["processes"]
        self.assertEqual((a["name"], a["cpu_percent"], a["disk_read_Bps"], a["disk_write_Bps"]),
                         ("alpha", 45, 45, 21))
        self.assertEqual(b["working_set_bytes"], 1000)
        self.assertIsNone(b["disk_read_Bps"])
        self.assertEqual(report["top_pids"]["working_set_bytes"], [14, 12])
        self.assertEqual(report["top_pids"]["sampled_disk_Bps"], [12])

    def test_incident_retains_entire_window_not_just_nearest_two_samples(self):
        sampler = app.PerformanceSampler()
        sampler.state = "available"
        sampler.stop_event.set()
        sampler.samples.extend((t, {}) for t in (1, 2, 3, 4))
        report = sampler.for_incident(2.75)
        self.assertEqual([s["offset_from_stall_ms"] for s in report["samples"]], [-1750, -750, 250, 1250])
        self.assertEqual(sampler.for_incident(100), {"status": "no_nearby_sample", "samples": []})

    def test_resource_window_keeps_boundary_interval_and_excludes_unrelated_samples(self):
        sampler = app.PerformanceSampler()
        sampler.state = "available"
        sampler.stop_event.set()
        sampler.samples.extend((t, {"interval_ms": 1000}) for t in (69, 70, 90, 100, 105, 105.5, 107))
        self.assertEqual([s["offset_from_stall_ms"] for s in sampler.for_incident(100)["samples"]],
                         [-30000, -10000, 0, 5000, 5500])

    def test_monitor_process_is_retained_even_when_idle_or_pdh_cannot_see_it(self):
        sampler = app.PerformanceSampler()
        sampler.monitor_pid = 99
        ids = {"busy:12": 12, "python:99": 99}
        metrics = {k: {"busy:12": 100, "python:99": 0} for k in sampler.PROCESS_COUNTERS}
        report = sampler._process_rows(ids, metrics, warmed=False)
        self.assertEqual(report["observed_process_count"], 2)
        own = next(p for p in report["processes"] if p["pid"] == 99)
        self.assertTrue(own["is_monitor"])
        report = sampler._process_rows({"busy:12": 12}, metrics, warmed=False)
        self.assertEqual(report["observed_process_count"], 1)
        own = next(p for p in report["processes"] if p["pid"] == 99)
        self.assertEqual(own["status"], "process_counters_unavailable")
        self.assertIsNone(own["cpu_percent"])

    def test_thread_cpu_is_normalized_and_reused_thread_ids_do_not_generate_rates(self):
        sampler = app.PerformanceSampler({"ui": 123})
        sampler.logical_cpus = 4
        handle = Mock()
        with patch.object(app.win32api, "OpenThread", return_value=handle), \
                patch.object(app.win32process, "GetThreadTimes") as times:
            times.return_value = {"CreationTime": 1, "KernelTime": 0, "UserTime": 0}
            self.assertIsNone(sampler._thread_rows(10)[0]["cpu_percent"])
            times.return_value = {"CreationTime": 1, "KernelTime": 0, "UserTime": 5_000_000}
            row = sampler._thread_rows(11)[0]
            self.assertEqual(row["cpu_percent_one_core"], 50)
            self.assertEqual(row["cpu_percent"], 12.5)
            times.return_value = {"CreationTime": 2, "KernelTime": 0, "UserTime": 9_000_000}
            self.assertIsNone(sampler._thread_rows(12)[0]["cpu_percent"])
        self.assertEqual(handle.Close.call_count, 3)


class StallDetectionTests(unittest.TestCase):
    def test_assessment_accepts_identity_bounds_without_unioning_partial_traces(self):
        complete = {"status": "scanned", "incident_bounds": "all_cpu_bounds_cover",
            "events_lost": 0, "buffers_lost": 0, "scheduling": {
                "continuity": {"status": "consistent"},
                "monitored_threads": [{"tid": 7, "events": [{"opcode": 50,
                    "correlated_stacks": [{"pid": 9, "tid": 19, "addresses": ["0x1234"]}]}]}]}}
        trace = {"quality": {"status": "scanned", "incident_bounds": "insufficient"},
                 "identity_trace": {"quality": complete}, "rundown_status": "requested"}
        assessment = app.capture_assessment({"etw": trace})
        self.assertEqual(assessment["incident_trace_candidates"], ["identity"])
        self.assertEqual(assessment["assessed_trace"], "identity")
        self.assertEqual(assessment["status"], "analysis_required")
        self.assertTrue(any("primary: not all CPUs" in gap for gap in assessment["gaps"]))
        for field, value in (("incident_bounds", "insufficient"), ("events_lost", 1),
                             ("status", "partial_scan")):
            with self.subTest(field=field):
                original = complete[field]
                complete[field] = value
                self.assertEqual(app.capture_assessment({"etw": trace})["status"], "incomplete")
                complete[field] = original
        complete["scheduling"]["monitored_threads"][0]["events"] = []
        self.assertEqual(app.capture_assessment({"etw": trace})["status"], "incomplete")
        self.assertEqual(app.capture_assessment({})["status"], "incomplete")

    def test_assessment_does_not_count_zero_frame_stack_as_evidence(self):
        quality = {"status": "scanned", "incident_bounds": "all_cpu_bounds_cover",
            "events_lost": 0, "buffers_lost": 0, "scheduling": {
                "continuity": {"status": "consistent"},
                "malformed_or_unknown_width_stacks": 1,
                "monitored_threads": [{"tid": 7, "events": [{"opcode": 50,
                    "correlated_stacks": [{"addresses": []}]}]}]}}
        assessment = app.capture_assessment({"etw": {"quality": quality}})
        self.assertTrue(any("no correlated stack" in gap for gap in assessment["gaps"]))
        self.assertTrue(any("malformed or unknown-width" in gap for gap in assessment["gaps"]))

    def test_identity_quality_and_late_recovery_selection_survive_export(self):
        trace = {"status": "saved", "file": "stall.etl", "profile": "wait-stacks-v3",
                 "identity_trace": {"file": "stall.identity.etl"},
                 "post_trace": {"file": "stall.post.etl"}}
        future = Mock()
        future.result.return_value = trace
        quality_row = {"status": "scanned", "scheduling": {
            "ready_stack_context_candidates": [{"pid": 9, "tid": 19}]}}
        with tempfile.TemporaryDirectory() as folder, patch.object(app, "export_dir", return_value=folder), \
                patch.object(app, "trace_quality", return_value=quality_row) as quality, \
                patch.object(app, "capture_identities", return_value={"processes": []}) as identities:
            snapshot = {"event_utc": "2026-01-01T00:00:00+00:00",
                        "monitor": {"thread_ids": {"hook": 7}}}
            result = json.loads(Path(app.save_stall(snapshot, event_time=100, etw_future=future))
                                .read_text(encoding="utf-8"))
        self.assertEqual([Path(c.args[0]).name for c in quality.call_args_list],
                         ["stall.etl", "stall.identity.etl", "stall.post.etl"])
        self.assertTrue(all(c.kwargs["thread_ids"] == {"hook": 7} for c in quality.call_args_list))
        identities.assert_called_once_with([9], thread_ids=[19])
        self.assertIn("late live snapshot", result["etw"]["recovery_identities"]["selection"])
        self.assertIn("quality", result["etw"]["identity_trace"])
        self.assertIn("capture_assessment", result)

    def test_post_worker_is_queued_before_identity_queries(self):
        operations = []
        recorder, posts = Mock(), Mock()
        recorder.snapshot.return_value = {"status": "saved", "file": "stall.etl"}
        posts.submit.side_effect = lambda *a: operations.append("post queued") or Mock()
        def identities(*args, **kwargs):
            operations.append("identities")
            return {"processes": []}
        with tempfile.TemporaryDirectory() as folder, patch.object(app, "export_dir", return_value=folder), \
                patch.object(app, "capture_identities", side_effect=identities) as captured, \
                patch.object(app, "python_stack_snapshot", return_value={}):
            app.save_stall_trace("2026-01-01T00:00:00+00:00", 100, None, recorder,
                                 [9], post_writer=posts, thread_ids=[7])
        self.assertEqual(operations, ["post queued", "identities"])
        captured.assert_called_once_with([9], thread_ids=[7])

    def test_raw_export_failure_keeps_frozen_history_and_other_evidence(self):
        snapshot = {"event_utc": "2026-01-01T00:00:00+00:00", "evidence": [{"kind": "test"}],
                    "raw_input": {"bins": [{"packets": 5}]}}
        recorder = Mock()
        recorder.for_incident.side_effect = RuntimeError("export interrupted")
        with tempfile.TemporaryDirectory() as folder, patch.object(app, "export_dir", return_value=folder):
            saved = json.loads(Path(app.save_stall(snapshot, event_time=100, raw_input=recorder))
                               .read_text(encoding="utf-8"))
        self.assertEqual(saved["evidence"], [{"kind": "test"}])
        self.assertEqual(saved["raw_input"]["status"], "export_failed")
        self.assertEqual(saved["raw_input"]["bins"], [{"packets": 5}])
        self.assertEqual(saved["raw_input"]["export_error"], "export interrupted")

    def test_failed_raw_freeze_preserves_valid_later_history_and_error(self):
        snapshot = {"event_utc": "2026-01-01T00:00:00+00:00",
                    "raw_input": {"status": "export_failed", "export_error": "freeze interrupted"}}
        recorder = Mock()
        recorder.for_incident.return_value = {"status": "recording", "bins": [{"packets": 7}]}
        with tempfile.TemporaryDirectory() as folder, patch.object(app, "export_dir", return_value=folder), \
                patch.object(app, "merge_incident") as merge:
            saved = json.loads(Path(app.save_stall(snapshot, event_time=100, raw_input=recorder))
                               .read_text(encoding="utf-8"))
        merge.assert_not_called()
        self.assertEqual(saved["raw_input"]["bins"], [{"packets": 7}])
        self.assertEqual(saved["raw_input"]["export_error"], "freeze interrupted")

    def test_export_merges_frozen_raw_history_and_keeps_collector_running(self):
        initial = {"frozen": "prehistory"}
        current = {"fresh": "posthistory"}
        snapshot = {"event_utc": "2026-01-01T00:00:00+00:00", "raw_input": initial,
                    "capture_end_perf_counter_s": 105}
        recorder = Mock()
        recorder.for_incident.return_value = current
        with tempfile.TemporaryDirectory() as folder, patch.object(app, "export_dir", return_value=folder), \
                patch.object(app, "merge_incident", return_value={"merged": True}) as merge:
            saved = json.loads(Path(app.save_stall(snapshot, event_time=100, raw_input=recorder))
                               .read_text(encoding="utf-8"))
        recorder.for_incident.assert_called_once_with(100, end=105)
        recorder.stop.assert_not_called()
        merge.assert_called_once_with(initial, current)
        self.assertEqual(saved["raw_input"], {"merged": True})

    def test_quality_interval_includes_original_trigger_and_later_grouped_evidence(self):
        snapshot = {"event_utc": "2026-01-01T00:00:00+00:00",
            "evidence": [{"kind": "motion_gap_with_catch_up", "duration_ms": 200},
                         {"kind": "delayed_windows_input", "duration_ms": 150}],
            "event_timings": [{"kind": "delayed_windows_input", "enqueue_perf_counter_s": 100.2,
                              "dequeue_perf_counter_s": 101.3}],
            "monitor": {"thread_ids": {"hook": 7}}}
        future = Mock()
        future.result.return_value = {"status": "saved", "file": "stall.etl", "profile": "wait-stacks-v3"}
        with tempfile.TemporaryDirectory() as folder, patch.object(app, "export_dir", return_value=folder), \
                patch.object(app, "trace_quality", return_value={"incident_bounds": "insufficient"}) as quality:
            saved = json.loads(Path(app.save_stall(snapshot, event_time=100, etw_future=future))
                               .read_text(encoding="utf-8"))
        args, kwargs = quality.call_args
        self.assertEqual(args[:2], (os.path.join(folder, "stall.etl"), 100))
        self.assertAlmostEqual(args[2], 200)
        self.assertEqual(args[3], 7)
        self.assertEqual(kwargs["required_end_s"], 101.3)
        self.assertEqual(saved["etw"]["quality"]["incident_bounds"], "insufficient")

    def test_callback_cpu_stays_paired_with_the_maximum_wall_callback(self):
        detector = app.StallDetector(100, 0)
        detector.heartbeat(0, 0, 1, 0, None, None, True, cpu_ms=0)
        detector.heartbeat(.1, 0, 80, 0, None, None, True, cpu_ms=1)
        detector.heartbeat(.2, 0, 10, 0, None, None, True, cpu_ms=9)
        detector.heartbeat(.3, 0, 2, 0, None, None, True, cpu_ms=0)
        health = detector.context(0, .3)["monitor"]["health_samples"][-1]
        self.assertEqual((health["ui_work_ms"], health["ui_cpu_ms"]), (80, 1))

    def test_export_uses_fresh_preflush_anchor_without_rewriting_original_utc(self):
        utc = "2026-01-01T00:00:00+00:00"
        snapshot = {"event_utc": utc, "clock": {"utc_anchor": utc, "perf_counter_anchor_s": 100,
                                               "trigger_perf_counter_s": 105}}
        anchor = {"utc_anchor": "2026-01-01T00:00:12+00:00", "perf_counter_anchor_s": 110,
                  "qpc_frequency_hz": 10_000_000}
        future = Mock()
        future.result.return_value = {"status": "saved", "clock_anchor": anchor}
        with tempfile.TemporaryDirectory() as folder, patch.object(app, "export_dir", return_value=folder), \
                patch.object(app, "clock_snapshot", side_effect=AssertionError("Must use preflush anchor")):
            saved = json.loads(Path(app.save_stall(snapshot, etw_future=future)).read_text(encoding="utf-8"))
        self.assertEqual(saved["event_utc"], utc)
        self.assertEqual(saved["clock"]["utc_anchor_difference_ms"], 2000)
        self.assertEqual(saved["clock"]["trigger_qpc_ticks"], 1_050_000_000)
        self.assertEqual(saved["clock"]["capture_anchor"]["source"], "etw_preflush")

    def test_supplemental_native_identity_failure_preserves_successful_etl_metadata(self):
        recorder = Mock()
        recorder.snapshot_post.return_value = {"status": "saved"}
        recorder.snapshot.return_value = {"status": "saved", "file": "saved.etl"}
        with tempfile.TemporaryDirectory() as folder, patch.object(app, "export_dir", return_value=folder), \
                patch.object(app, "capture_identities",
                             side_effect=app.pywintypes.error(5, "Toolhelp", "Access denied")), \
                self.assertLogs(level="WARNING"):
            report = app.save_stall_trace("2026-01-01T00:00:00+00:00", 100, None, recorder, [9])
        self.assertEqual((report["status"], report["file"]), ("saved", "saved.etl"))
        self.assertEqual(report["identities"]["status"], "capture_failed")

    def test_rundown_warning_still_collects_post_flush_identities(self):
        recorder = Mock()
        recorder.snapshot_post.return_value = {"status": "saved"}
        anchor = {"qpc_ticks": 1_000_000_000}
        recorder.snapshot.return_value = {
            "status": "saved_with_warnings", "file": "saved.etl", "clock_anchor": anchor,
            "rundown_status": "failed", "error": "ETW rundown failed: Access denied",
        }
        with tempfile.TemporaryDirectory() as folder, patch.object(app, "export_dir", return_value=folder), \
                patch.object(app, "capture_identities",
                             return_value={"status": "available", "processes": [{"pid": 9}]}) as identities:
            report = app.save_stall_trace("2026-01-01T00:00:00+00:00", 100, None, recorder, [9], [-1000])
        identities.assert_called_once_with([9])
        self.assertEqual((report["status"], report["file"]), ("saved_with_warnings", "saved.etl"))
        self.assertEqual(report["clock_anchor"], anchor)
        self.assertEqual(report["rundown_status"], "failed")
        self.assertIn("Access denied", report["error"])
        self.assertEqual(report["identities"]["processes"], [{"pid": 9}])
        self.assertEqual(report["identities"]["selection_sample_offsets_ms"], [-1000])

    def test_python_frames_are_bounded_and_do_not_export_paths_locals_or_source(self):
        frame = None
        for line in range(40):
            frame = SimpleNamespace(f_code=SimpleNamespace(
                co_filename=r"C:\private\user\monitor.py", co_name="work"),
                f_lineno=line, f_back=frame, f_locals={"password": "do not export"})
        with patch.object(app.sys, "_current_frames", return_value={i: frame for i in range(33)}):
            result = app.python_stack_snapshot()
        self.assertEqual(len(result["threads"]), 32)
        self.assertTrue(result["threads_truncated"])
        self.assertTrue(all(len(t["frames"]) == 32 and t["truncated"] for t in result["threads"]))
        self.assertNotIn("private", json.dumps(result))
        self.assertNotIn("password", json.dumps(result))
        self.assertEqual(result["threads"][0]["frames"][0]["file"], "monitor.py")

    def test_trace_primary_precedes_post_and_finalization_follows_matching_json(self):
        recorder = Mock()
        operations = []
        def primary(path, event_time, cutoff):
            operations.append("primary")
            return {"status": "saved", "file": Path(path).name, "bundle_file": Path(path).name,
                    "profile": "wait-stacks-v3", "retention_mode": "preserve"}
        def post(path, event_time):
            operations.append("post")
            return {"status": "saved", "file": Path(path).with_suffix(".post.etl").name}
        def complete(path, json_path):
            data = json.loads(Path(json_path).read_text(encoding="utf-8"))
            self.assertEqual(Path(path).with_suffix(".json"), Path(json_path))
            self.assertEqual(data["etw"]["retention_mode"], "preserve")
            self.assertEqual(len(data["etw"]["python_stacks"]), 2)
            self.assertIn("evidence_limits", data)
            operations.append("complete")
        recorder.snapshot.side_effect = primary
        recorder.snapshot_post.side_effect = post
        recorder.complete_bundle.side_effect = complete
        with tempfile.TemporaryDirectory() as folder, patch.object(app, "export_dir", return_value=folder), \
                patch.object(app, "capture_identities", return_value={"processes": []}), \
                patch.object(app, "trace_quality", return_value={"incident_bounds": "insufficient"}) as quality:
            utc = "2026-01-01T00:00:00+00:00"
            trace = app.save_stall_trace(utc, 100, None, recorder)
            future = Mock()
            future.result.return_value = trace
            app.save_stall({"event_utc": utc}, event_time=100, etw_future=future, etw_recorder=recorder)
        self.assertEqual(operations, ["primary", "post", "complete"])
        self.assertEqual(quality.call_count, 2)
        self.assertEqual(quality.call_args.kwargs["required_end_s"], 105)

    def test_second_primary_does_not_wait_for_first_post_capture(self):
        recorder = Mock()
        post_started, release_post = Event(), Event()
        def primary(path, event_time, cutoff):
            return {"status": "saved", "file": Path(path).name}
        def post(path, event_time):
            post_started.set()
            if not release_post.wait(5):
                raise OSError("test post capture timed out")
            return {"status": "saved"}
        recorder.snapshot.side_effect = primary
        recorder.snapshot_post.side_effect = post
        with patch.object(app.threading, "Thread", Thread), \
                patch.object(app, "capture_identities", return_value={"processes": []}), \
                app.ThreadPoolExecutor(max_workers=1) as posts, \
                app.ThreadPoolExecutor(max_workers=1) as primaries:
            try:
                first = primaries.submit(app.save_stall_trace, "2026-01-01T00:00:00+00:00",
                                         100, None, recorder, post_writer=posts).result(timeout=5)
                self.assertTrue(post_started.wait(5))
                second = primaries.submit(app.save_stall_trace, "2026-01-01T00:00:01+00:00",
                                          101, None, recorder, post_writer=posts).result(timeout=5)
                self.assertEqual(recorder.snapshot.call_count, 2)
                self.assertFalse(first["_post_future"].done())
                self.assertFalse(second["_post_future"].done())
            finally:
                release_post.set()

    def test_clock_fallback_is_labeled_and_invalid_comparison_preserves_incident(self):
        utc = "2026-01-01T00:00:00+00:00"
        snapshot = {"event_utc": utc, "clock": {"utc_anchor": "invalid", "perf_counter_anchor_s": 100}}
        anchor = {"utc_anchor": utc, "perf_counter_anchor_s": 110}
        with tempfile.TemporaryDirectory() as folder, patch.object(app, "export_dir", return_value=folder), \
                patch.object(app, "clock_snapshot", return_value=anchor), self.assertLogs(level="WARNING"):
            saved = json.loads(Path(app.save_stall(snapshot)).read_text(encoding="utf-8"))
        self.assertEqual(saved["event_utc"], utc)
        self.assertEqual(saved["clock"]["capture_anchor"]["source"], "export_fallback")
        self.assertEqual(saved["clock"]["comparison_status"], "failed")

    def test_maximum_bounded_capture_fits_viewer_and_oversize_export_is_explicit(self):
        import stall_viewer
        detector = app.StallDetector(100, 0)
        for i in range(900):
            ts = i * .05
            detector.observe(("move", 0, 0, ts), 0, ts, 0)
        detector.observe(("click", 12345, 67890, "left", True, 45), 200, 45.1, 0)
        snapshot = detector.finish(45.4)
        detector.mark_ui_progress(50)
        detector.close(50)
        sampler = app.PerformanceSampler()
        sampler.state = "available"
        sampler.stop_event.set()
        system = {k: 123456789.123456 for k in sampler.SYSTEM_COUNTERS}
        system["cpu_percent"] = 50
        system["per_core_cpu_percent"] = {f"0,{i}": 99.99 for i in range(sampler.MAX_CORES)}
        processes = [{"pid": i, "name": "p" * 128,
            **{k: 123456789012345 for k in (*sampler.PROCESS_COUNTERS, "disk_read_Bps", "disk_write_Bps")}}
            for i in range(1, sampler.TOP * 4 + 2)]
        for ts in range(10, 52):
            sampler.samples.append((ts, {"system": system, "processes": processes, "interval_ms": 1000,
                                        "monitor_threads": []}))
        snapshot["etw"] = {"status": "saved", "identities": {"status": "available", "processes": [
            {"pid": pid, "name": "\u4e00" * 259, "created_filetime_100ns": 134415095258568377,
             "threads": [{"tid": pid * 1000 + tid, "created_filetime_100ns": 134415095258568477,
                          "lifetime_cpu_100ns": 123456789012345, "status": "available"} for tid in range(64)]}
            for pid in range(6)]}}
        with tempfile.TemporaryDirectory() as folder, patch.object(app, "export_dir", return_value=folder):
            path = Path(app.save_stall(snapshot, sampler, 45, detector))
            self.assertLess(path.stat().st_size, stall_viewer.LIMIT)
            loaded = stall_viewer.load(path)
            self.assertGreater(len(loaded["performance"]["samples"]), 30)
            self.assertTrue(loaded["post_window_complete"])
            snapshot["session_context"] = {"oversize": "x" * stall_viewer.LIMIT}
            detector.session_context = snapshot["session_context"]
            with self.assertRaisesRegex(OSError, "2 MiB"):
                app.save_stall(snapshot, sampler, 45, detector)
            self.assertEqual(len(list(Path(folder).iterdir())), 1)

            minimal = {"event_utc": snapshot["event_utc"]}
            minimal["capture_assessment"] = app.capture_assessment(minimal)
            payload_bytes = len(json.dumps(minimal, separators=(",", ":")).encode("utf-8"))
            with patch.object(app, "STALL_SNAPSHOT_LIMIT", payload_bytes):
                with self.assertRaisesRegex(OSError, "2 MiB"):
                    app.save_stall(minimal)
            with patch.object(app, "STALL_SNAPSHOT_LIMIT", payload_bytes + 1):
                boundary = Path(app.save_stall(minimal))
                self.assertEqual(boundary.stat().st_size, payload_bytes + 1)

    def test_long_history_post_capture_and_coverage_gaps_remain_distinct(self):
        detector = app.StallDetector(100, 0)
        for ts in range(1, 41):
            detector.observe(("scroll", 0, 0, 0, 1, ts), 0, ts, 0)
        detector.observe(("scroll", 0, 0, 0, 1, 40.1), 200, 40.2, 0)
        snapshot = detector.finish(40.4)
        self.assertFalse(snapshot["post_window_complete"])
        self.assertLess(snapshot["timing_bins"][0]["offset_ms"], -29000)
        detector.reset_coverage(41, "input_elevated")
        detector.heartbeat(41, 500, 300, 7, 1000, "input_elevated", True)
        detector.observe(("scroll", 0, 0, 0, 1, 44), 0, 44, 0)
        detector.mark_ui_progress(45.2)
        context = detector.context(40.1, 45.2)
        self.assertFalse(context["post_window_complete"])
        self.assertFalse(context["capture_window"]["input_coverage_complete"])
        self.assertGreater(context["timing_bins"][-1]["offset_ms"], 3000)
        self.assertEqual(context["monitor"]["health_samples"][0]["ui_lateness_ms"], 500)
        self.assertEqual(context["monitor"]["coverage_changes"][0]["reason"], "input_elevated")
        detector.close(44.5)
        self.assertFalse(detector.context(40.1, 50)["post_window_complete"])

    def test_completion_requires_ui_progress_not_just_elapsed_time(self):
        detector = app.StallDetector(100, 0)
        detector.observe(("click", 0, 0, "left", True, 10), 200, 10, 0)
        detector.finish(10.3)
        context = detector.context(10, 20)
        self.assertFalse(context["post_window_complete"])
        self.assertEqual(context["capture_window"]["available_end_ms"], 0)
        detector.observe(("move", 1, 1, 14), 0, 20, 0)
        self.assertTrue(any(b["offset_ms"] >= 4000 for b in detector.context(10, 20)["timing_bins"]))
        detector.mark_ui_progress(20)
        self.assertTrue(detector.context(10, 20)["post_window_complete"])

    def test_late_ui_recovery_keeps_intersecting_gap_and_does_not_certify_discarded_input(self):
        detector = app.StallDetector(100, 0)
        detector.observe(("click", 0, 0, "left", True, 10), 200, 10, 0)
        detector.mark_ui_progress(10.3)
        detector.finish(10.3)
        detector.reset_coverage(16.2, "ui_coverage_gap")
        detector.observe(("move", 1, 1, 14), 0, 16.2, 0)
        detector.mark_ui_progress(16.2)
        context = detector.context(10, 16.2)
        self.assertFalse(context["post_window_complete"])
        self.assertFalse(context["capture_window"]["input_coverage_complete"])
        self.assertEqual(context["capture_window"]["available_end_ms"], 300)
        self.assertEqual(context["monitor"]["coverage_changes"][0]["offset_from_stall_ms"], 6200)
        self.assertEqual(context["monitor"]["coverage_changes"][0]["gap_start_offset_ms"], 300)

    def test_open_unavailable_coverage_is_retained_even_without_a_recent_transition(self):
        detector = app.StallDetector(100, 0)
        detector.observe(("click", 0, 0, "left", True, 10), 200, 10, 0)
        detector.mark_ui_progress(10.3)
        detector.reset_coverage(10.4, "elevated_window", unavailable=True)
        detector.mark_ui_progress(15.2)
        context = detector.context(10, 15.2)
        self.assertFalse(context["post_window_complete"])
        self.assertTrue(any(c["ongoing"] for c in context["monitor"]["coverage_changes"]))
        detector.reset_coverage(16, "coverage_restored")
        context = detector.context(10, 16)
        self.assertFalse(context["post_window_complete"])
        self.assertFalse(any(c["ongoing"] for c in context["monitor"]["coverage_changes"]))

    def test_completed_gap_replaces_initial_ongoing_interval_during_export(self):
        detector = app.StallDetector(100, 0)
        detector.observe(("click", 0, 0, "left", True, 10), 200, 10, 0)
        detector.mark_ui_progress(10.2)
        detector.reset_coverage(10.3, "elevated_window", unavailable=True)
        snapshot = detector.finish(10.4)
        detector.mark_ui_progress(14)
        detector.reset_coverage(14, "coverage_restored")
        detector.mark_ui_progress(16)
        with tempfile.TemporaryDirectory() as folder, patch.object(app, "export_dir", return_value=folder):
            result = json.loads(Path(app.save_stall(snapshot, event_time=10, detector=detector)).read_text())
        self.assertFalse(result["post_window_complete"])
        self.assertFalse(any(c["ongoing"] for c in result["monitor"]["coverage_changes"]))
        self.assertTrue(any(c["reason"] == "elevated_window" and c["offset_from_stall_ms"] == 4000
                            for c in result["monitor"]["coverage_changes"]))

    def test_incident_limit_does_not_discard_last_incidents_post_history(self):
        detector = app.StallDetector(100, 0)
        detector.count = detector.LIMIT - 1
        detector.observe(("click", 0, 0, "left", True, 10), 200, 10, 0)
        detector.finish(10.3)
        detector.observe(("move", 1, 1, 14), 200, 14, 0)
        detector.mark_ui_progress(15)
        context = detector.context(10, 15)
        self.assertEqual(detector.count, detector.LIMIT)
        self.assertIsNone(detector.incident)
        self.assertTrue(any(b["offset_ms"] >= 4000 for b in context["timing_bins"]))
        self.assertTrue(context["post_window_complete"])

    def test_forced_finish_never_waits_or_merges_later_threshold_context(self):
        detector = app.StallDetector(100, 0)
        detector.observe(("click", 0, 0, "left", True, 10), 200, 10, 0)
        detector.mark_ui_progress(10.2)
        snapshot = detector.finish(10.2, force=True)
        detector.reset_coverage(10.3, "threshold_changed")
        detector.observe(("move", 1, 1, 14), 0, 14, 0)
        detector.mark_ui_progress(20)
        with tempfile.TemporaryDirectory() as folder, patch.object(app, "export_dir", return_value=folder), \
                patch.object(detector, "wait_for_ui") as wait:
            result = json.loads(Path(app.save_stall(snapshot, event_time=10, detector=detector)).read_text())
        wait.assert_not_called()
        self.assertFalse(result["post_window_complete"])
        self.assertEqual(result["capture_window"]["available_end_ms"], 200)
        self.assertFalse(result["monitor"]["coverage_changes"])
        self.assertFalse(any(b["offset_ms"] > 200 for b in result["timing_bins"]))

    def test_slow_export_preserves_frozen_pre_history_and_marks_missing_post_history(self):
        detector = app.StallDetector(100, 0)
        for i in range(900):
            ts = i * .05
            detector.observe(("scroll", 0, 0, 0, 1, ts), 0, ts, 0)
        detector.observe(("click", 0, 0, "left", True, 45), 200, 45, 0)
        detector.mark_ui_progress(45.3)
        snapshot = detector.finish(45.3)
        first = snapshot["timing_bins"][0]["offset_ms"]
        for i in range(1000):
            ts = 55 + i * .1
            detector.observe(("scroll", 0, 0, 0, 1, ts), 0, ts, 0)
        detector.mark_ui_progress(155)
        with tempfile.TemporaryDirectory() as folder, patch.object(app, "export_dir", return_value=folder):
            result = json.loads(Path(app.save_stall(snapshot, event_time=45, detector=detector)).read_text())
        self.assertEqual(result["timing_bins"][0]["offset_ms"], first)
        self.assertLessEqual(result["capture_window"]["available_start_ms"], -29000)
        self.assertTrue(result["capture_window"]["history_truncated"])
        self.assertFalse(result["post_window_complete"])
        self.assertEqual(result["capture_window"]["available_end_ms"], 300)

    def run_motion(self, gap, catch_up, follow, threshold=100, dropped=0):
        detector = app.StallDetector(threshold, 0)
        for i in range(21):
            ts = i * .005
            detector.observe(("move", 2*i, 0, ts), 0, ts, 0)
        resumed = .1 + gap
        for i in range(1 + follow):
            ts = resumed + i * .005
            detector.observe(("move", 40 + catch_up + 2*i, 0, ts), 0, ts, dropped)
        return detector.finish(resumed + .3)

    def test_only_corroborated_motion_gap_is_reported(self):
        self.assertIsNone(self.run_motion(.120, 2, 12))     # normal stop, then restart
        self.assertIsNone(self.run_motion(2.0, 800, 12))   # idle
        self.assertIsNone(self.run_motion(.120, 48, 0))    # isolated cursor jump
        self.assertIsNone(self.run_motion(.120, 48, 12, threshold=150))
        self.assertIsNone(self.run_motion(.120, 48, 12, dropped=5))
        record = self.run_motion(.120, 48, 12)
        self.assertEqual(record["evidence"][0]["kind"], "motion_gap_with_catch_up")
        self.assertAlmostEqual(record["evidence"][0]["duration_ms"], 120)
        self.assertEqual(record["evidence"][0]["baseline_interval_ms"], 5)
        self.assertTrue(any(b["offset_ms"] < 0 for b in record["timing_bins"]))
        self.assertTrue(any(b["offset_ms"] > 0 for b in record["timing_bins"]))

    def test_backlog_alone_is_not_a_stall_and_delayed_bursts_merge(self):
        d = app.StallDetector(100, 0)
        d.observe(("scroll", 0, 0, 0, 1, .5), 5, 1.5, 0)
        self.assertIsNone(d.finish(2))
        for ts, delay in [(2, 100), (2.01, 160)]:
            d.observe(("scroll", 0, 0, 0, 1, ts), delay, ts, 0)
        self.assertEqual(d.finish(2.3)["evidence"][0]["duration_ms"], 160)
        d.observe(("scroll", 0, 0, 0, 1, 2.4), 160, 2.4, 0)
        self.assertIsNone(d.finish(2.8))
        d.reset_coverage(5)
        d.observe(("move", 0, 0, 4.9), 160, 5, 0)
        self.assertIsNone(d.finish(6))


class ForegroundCoverageTests(unittest.TestCase):
    def test_integrity_check_distinguishes_higher_equal_and_unknown(self):
        with patch.object(app.win32gui, "GetForegroundWindow", return_value=10), \
                patch.object(app.win32process, "GetWindowThreadProcessId", return_value=(1, -1)), \
                patch.object(app.win32api, "OpenProcess") as op, \
                patch.object(app, "process_integrity", side_effect=[0x3000, 0x2000]):
            self.assertEqual(app.foreground_input_notice(0x2000), "input_elevated")
            self.assertIsNone(app.foreground_input_notice(0x2000))
            self.assertEqual(op.return_value.Close.call_count, 2)
            op.side_effect = app.pywintypes.error(5, "OpenProcess", "Access denied")
            self.assertEqual(app.foreground_input_notice(0x2000), "input_unknown")

    def test_visual_follow_is_not_a_mouse_report(self):
        hud = Mock()
        hud.next_visual_follow, hud.notice_text, hud.offset = 0, None, 12
        hud.follow_cursor = True
        hud.tr.return_value = app.TRANSLATIONS["English"]
        hud.config_data = app.SKINS["Dark (Default)"]
        with patch.object(app.win32api, "GetCursorPos", return_value=(45, 60)) as cursor:
            app.FloatingTracker.update_input_notice(hud, "input_elevated", 2.0)
            app.FloatingTracker.update_input_notice(hud, "input_elevated", 2.01)
            cursor.assert_called_once()
            hud.move_to.assert_called_once_with(57, 72)
            hud.update_data.assert_not_called()
            app.FloatingTracker.update_input_notice(hud, None, 2.02)
            hud.notice_label.place_forget.assert_called_once()
