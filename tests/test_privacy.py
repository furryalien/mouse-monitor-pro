"""Windows privacy regressions. No window, tray, hardware query or input hook."""
from contextlib import ExitStack, chdir
from pathlib import Path
import os
import tempfile
import unittest
from unittest.mock import Mock, patch

import mouse_info_app as app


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
        for obj, name in ((app, "MouseHardware"), (app, "LiveGraph"),
                          (app.ttk, "Frame"), (app.threading, "Thread"),
                          (app.HeatmapManager, "refresh_screen_metrics"),
                          (app.MainControlPanel, "setup_ui"),
                          (app.MainControlPanel, "update_tray_loop"),
                          (app.MainControlPanel, "process_queue_loop")):
            stack.enter_context(patch.object(obj, name))
        stack.enter_context(patch.object(app.mouse, "Listener"))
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

    def test_default_start_stop_and_exit_leave_no_records(self):
        for stop in (self.panel.stop_session, self.panel.shutdown):
            self.panel.toggle_tracker()
            stop()
        self.assertFalse(self.local.exists())
        self.assertEqual(list(self.synced.iterdir()), [self.probe])
        self.assertEqual(self.probe.read_bytes(), b"existing user file")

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
