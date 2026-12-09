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
        self.panel.btn_toggle = self.panel.log_status = Mock()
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
        for bad in ("", ".", "C:relative", r"\\server\share", str(self.synced / "docs")):
            with self.subTest(local=bad), patch.dict(os.environ, LOCALAPPDATA=bad):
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
