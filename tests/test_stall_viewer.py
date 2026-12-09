import json
from pathlib import Path
import tempfile
import unittest

import stall_viewer as viewer


class ViewerTests(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "stall_example.json"
        self.data = {"format": 1, "event_utc": "2026-01-01T00:00:00+00:00", "threshold_ms": 100,
                     "evidence": [{"kind": "delayed_windows_input", "duration_ms": 175, "input_type": "move"}],
                     "bin_width_ms": 50, "timing_bins": [{"offset_ms": -10, "events": 2,
                         "max_delivery_ms": 175, "max_monitor_queue_ms": 110.5}]}

    def read(self):
        self.path.write_text(json.dumps(self.data), encoding="utf-8")
        return viewer.load(self.path)

    def test_triage_uses_covering_interval_not_highest_nearby_value(self):
        self.data["performance"] = {"status": "available", "samples": [
            {"offset_from_stall_ms": -20, "interval_ms": 1000, "system": {"cpu_percent": 100}},
            {"offset_from_stall_ms": 50, "interval_ms": 800, "system": {"cpu_percent": 45},
             "processes": [{"name": "<test&>", "pid": 4, "cpu_percent": 12, "disk_read_Bps": None}]}]}
        notes = " ".join(viewer.triage(self.read()))
        self.assertIn("45% over the 800 ms", notes)
        self.assertIn("110.5 ms", notes)
        self.assertNotIn("CPU contention", notes)
        report = viewer.render(self.data, self.path.name)
        self.assertIn("&lt;test&amp;&gt;", report)
        self.assertNotIn("<test&>", report)
        self.assertIn('<rect class="delivery"', report)
        self.assertIn('<rect class="queue"', report)

    def test_older_capture_no_performance_or_bins_and_no_overwrite(self):
        del self.data["timing_bins"]
        self.data["post_window_complete"] = False
        d = self.read()
        report = viewer.render(d, self.path.name)
        self.assertIn("No resource samples", report)
        self.assertIn("No timing bins", report)
        self.assertIn("full post-trigger window", report)
        first = viewer.save_report(self.path, report)
        second = viewer.save_report(self.path, "other")
        self.assertNotEqual(first, second)
        self.assertEqual(first.read_text(encoding="utf-8"), report)
        self.assertEqual(d, viewer.load(self.path))

    def test_malformed_timeline_is_rejected(self):
        self.data["timing_bins"][0]["offset_ms"] = "not a timestamp"
        with self.assertRaisesRegex(ValueError, "offset"):
            self.read()
