import json
from pathlib import Path
import subprocess
import sys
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

    def test_etw_metadata_is_shown_without_loading_or_linking_the_trace(self):
        self.data["etw"] = {"status": "saved", "file": "<unsafe>.etl", "profile": "light-scheduling-v1",
                            "snapshot_delay_ms": 5200, "events_lost": 3, "log_buffers_lost": 1}
        report = viewer.render(self.read(), self.path.name)
        self.assertIn("ETW flight recorder", report)
        self.assertIn("&lt;unsafe&gt;.etl", report)
        self.assertNotIn("<unsafe>.etl", report)
        self.assertIn("5,200 ms", report)
        self.assertIn("zero reported loss does not guarantee", report)
        self.data["etw"] = {"status": "start_failed", "error": "Access <denied>"}
        self.assertIn("Access &lt;denied&gt;", viewer.render(self.read(), self.path.name))
        self.data["etw"] = []
        with self.assertRaisesRegex(ValueError, "etw must be an object"):
            self.read()

    def test_wait_stack_configuration_and_rundown_warning_are_visible(self):
        self.data["clock"] = {"capture_anchor": {"source": "etw_preflush"}}
        self.data["etw"] = {
            "status": "saved_with_warnings", "profile": "wait-stacks-v2", "file": "stall.etl",
            "error": "ETW rundown failed: Access <denied>", "stack_walks_enabled": True,
            "stack_walk_events": ["Thread/CSwitch", "Dispatcher/ReadyThread"],
            "filename_mappings": True, "rundown_status": "failed",
            "rundown_error": "Access <denied>", "rundown_duration_ms": 12.5,
            "identities": {"status": "available", "processes": []},
        }
        report = viewer.render(self.read(), self.path.name)
        self.assertIn("wait-stacks-v2", report)
        self.assertIn("Dispatcher/ReadyThread", report)
        self.assertIn("12.5 ms", report)
        self.assertIn("Access &lt;denied&gt;", report)
        self.assertIn("resumed continuations, not outgoing blocking calls", report)
        self.assertIn("fresh pre-flush UTC/QPC anchor", report)
        self.assertIn("Post-flush process and thread identities", report)
        self.assertNotIn("No sampled stacks are collected", report)
        result = subprocess.run(
            [sys.executable, str(Path(viewer.__file__)), str(self.path), "--summary"],
            capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("wait-stacks-v2", result.stdout)
        self.assertIn("rundown: failed", result.stdout)
        self.assertIn("ETW error:", result.stdout)

    def test_quality_bounds_and_identity_companion_are_visible_and_validated(self):
        self.data["etw"] = {"identity_trace": {"file": "<identity>.etl"},
            "quality": {"status": "scanned", "incident_bounds": "insufficient",
                "cpus_with_incident_bounds": 6, "processor_count": 18,
                "per_cpu": [{"cpu": 9, "first_switch_offset_ms": 41.823,
                             "last_switch_offset_ms": 1409.667, "bounds_cover_incident": False}]}}
        report = viewer.render(self.read(), self.path.name)
        self.assertIn("Retained scheduling history", report)
        self.assertIn("insufficient", report)
        self.assertIn("&lt;identity&gt;.etl", report)
        self.assertIn("41.8", report)
        self.data["etw"]["quality"]["per_cpu"] = [5]
        with self.assertRaisesRegex(ValueError, "per_cpu"):
            self.read()
        self.data["etw"] = {}
        self.data["raw_input"] = {"bins": [5]}
        with self.assertRaisesRegex(ValueError, "bins"):
            self.read()

    def test_raw_only_diagnostics_show_receipts_gaps_and_escape_device_errors(self):
        self.data["raw_input"] = {
            "status": "recording", "native_thread_id": 99,
            "limitations": ["Shared <GIL>"],
            "errors": [{"phase": "read", "operation": "<GetRawInputData>", "winerror": 5}],
            "devices": [{"device_id": "<mouse>", "transport": "unknown", "sample_rate_hz": 125}],
            "merge": {"coverage_complete": False,
                      "gaps": [{"start_offset_ms": -200, "end_offset_ms": -50}]},
            "bins": [{"offset_ms": -100, "packets": 4, "movement_packets": 3,
                      "coverage": "complete", "source": "initial", "message_age_max_ms": 8,
                      "devices": {"<mouse>": {"packets": 4, "movement_packets": 3}}}]}
        report = viewer.render(self.read(), self.path.name)
        for expected in ("Independent Raw Input receipts", "Missing coverage start", "4/3/",
                         "&lt;mouse&gt;", "&lt;GetRawInputData&gt;", "Shared &lt;GIL&gt;",
                         "not hardware timestamps", "complete / initial"):
            self.assertIn(expected, report)
        self.assertNotIn("<mouse>", report)
        self.data["raw_input"]["bins"][0]["devices"] = {"mouse": []}
        with self.assertRaisesRegex(ValueError, "devices"):
            self.read()
        self.data["raw_input"]["bins"] = []
        self.data["raw_input"]["merge"] = []
        with self.assertRaisesRegex(ValueError, "merge"):
            self.read()

    def test_post_trace_python_frames_and_scheduling_policy_are_visible_and_validated(self):
        self.data["etw"] = {
            "retention_mode": "rotate", "rotated_bundles": 2,
            "post_trace": {"file": "<post>.etl", "status": "saved",
                           "quality": {"incident_bounds": "insufficient"}},
            "python_stacks": [{"limitation": "Post-detection only", "threads": [
                {"native_thread_id": 7, "frames": [{"file": "monitor.py", "function": "<work>", "line": 23}]}]}],
            "identities": {"processes": [{"pid": 4, "scheduling": {"priority_class": 32},
                "threads": [{"tid": 7, "scheduling": {"group": 1, "affinity_mask": 10}}]}]}}
        report = viewer.render(self.read(), self.path.name)
        for expected in ("&lt;post&gt;.etl", "insufficient", "rotate", "Post-detection Python stacks",
                         "monitor.py", "&lt;work&gt;", "Post-flush scheduling policy", "affinity_mask"):
            self.assertIn(expected, report)
        self.assertNotIn("<work>", report)
        self.data["etw"]["python_stacks"][0]["threads"][0]["frames"] = [5]
        with self.assertRaisesRegex(ValueError, "frames"):
            self.read()
        self.data["etw"]["python_stacks"] = []
        self.data["etw"]["post_trace"] = []
        with self.assertRaisesRegex(ValueError, "post_trace"):
            self.read()

    def test_new_identity_scheduler_assessment_and_recovery_fields_are_escaped(self):
        self.data["capture_assessment"] = {"status": "incomplete", "gaps": ["Missing <owner>"],
                                         "next_steps": ["Capture <trace>"]}
        self.data["etw"] = {
            "identity_trace": {"quality": {"scheduling": {
                "continuity": {"status": "inconsistent", "tid_mismatches": 1},
                "monitored_threads": [{"tid": 7, "events": [{"opcode": 50,
                    "correlated_stacks": [{"addresses": ["<address>"]}]}]}]}}},
            "recovery_identities": {"selection": "<late snapshot>", "processes": [{
                "pid": 9, "name": "<context>", "threads": [{"tid": 19, "scheduling": {
                    "selected_cpu_set_ids": [], "power_throttling": {"state_mask": 1}}}]}]}}
        report = viewer.render(self.read(), self.path.name)
        for expected in ("Retained scheduling history (identity)", "inconsistent", "Missing &lt;owner&gt;",
                         "Capture &lt;trace&gt;", "&lt;address&gt;", "&lt;context&gt;",
                         "&lt;late snapshot&gt;", "selected_cpu_set_ids", "power_throttling"):
            self.assertIn(expected, report)
        self.assertNotIn("<address>", report)
        self.data["etw"]["identity_trace"]["quality"]["scheduling"]["monitored_threads"][0]["events"] = [5]
        with self.assertRaisesRegex(ValueError, "events"):
            self.read()
        self.data["etw"] = {}
        self.data["capture_assessment"]["gaps"] = [5]
        with self.assertRaisesRegex(ValueError, "gaps"):
            self.read()

    def test_triage_uses_covering_interval_not_highest_nearby_value(self):
        self.data["performance"] = {"status": "available", "samples": [
            {"offset_from_stall_ms": -20, "interval_ms": 1000, "system": {"cpu_percent": 100}},
            {"offset_from_stall_ms": 50, "interval_ms": 800, "system": {"cpu_percent": 45},
             "processes": [{"name": "<test&>", "pid": 4, "cpu_percent": 12, "disk_read_Bps": None}]}]}
        notes = " ".join(viewer.triage(self.read()))
        self.assertIn("45% over the 800 ms", notes)
        self.assertIn("110.5 ms", notes)
        self.assertNotIn("CPU contention", notes)
        ideas = dict((idea, (evidence, steps)) for idea, evidence, steps in viewer.investigation(self.data))
        self.assertNotIn("Possible CPU contention", ideas)
        self.assertIn("Possible monitor processing backlog", ideas)
        self.assertIn("Resource cause remains undetermined", ideas)
        report = viewer.render(self.data, self.path.name)
        self.assertIn("&lt;test&amp;&gt;", report)
        self.assertNotIn("<test&>", report)
        self.assertIn('<rect class="delivery"', report)
        self.assertIn('<rect class="queue"', report)
        self.assertIn("Possible causes and next steps", report)
        self.assertIn("Next investigation steps", report)

    def test_cpu_pressure_requires_a_valid_covering_measurement(self):
        for offset, cpu, expected in [(50, 95, True), (-20, 100, False),
                                      (50, None, False), (50, -1, False),
                                      (50, 101, False), (50, True, False)]:
            with self.subTest(offset=offset, cpu=cpu):
                self.data["performance"] = {"samples": [{"offset_from_stall_ms": offset,
                    "interval_ms": 1000, "system": {"cpu_percent": cpu}}]}
                ideas = {idea: (evidence, steps) for idea, evidence, steps in viewer.investigation(self.read())}
                self.assertEqual("Possible CPU contention" in ideas, expected)
                if expected:
                    evidence, steps = ideas["Possible CPU contention"]
                    self.assertIn("95%", evidence)
                    self.assertIn("not blaming", evidence)
                    self.assertIn("runnable delays", steps)

    def test_memory_lead_needs_nearby_high_use_and_low_available_ram(self):
        for offset, used, available, expected in [
                (50, 97, 128 * viewer.MIB, True), (-500, 97, 0, True),
                (50, 97, 4 * 1024 * viewer.MIB, False), (50, 40, 128 * viewer.MIB, False),
                (50, 97, None, False), (50, 97, -1, False), (2500, 97, 0, False)]:
            with self.subTest(offset=offset, used=used, available=available):
                self.data["performance"] = {"samples": [{"offset_from_stall_ms": offset,
                    "interval_ms": None, "system": {"memory_used_percent": used,
                        "memory_available_bytes": available}}]}
                ideas = {idea: (evidence, steps) for idea, evidence, steps in viewer.investigation(self.read())}
                self.assertEqual("Possible memory pressure / paging" in ideas, expected)
                if expected:
                    evidence, steps = ideas["Possible memory pressure / paging"]
                    self.assertIn("point measurement", evidence)
                    self.assertIn(f"{offset} ms", evidence)
                    self.assertIn("hard faults", steps)

    def test_storage_lead_uses_covering_physical_disk_not_process_io(self):
        for offset, rate, expected in [(50, 100 * viewer.MIB, True),
                                       (50, 50 * viewer.MIB - 1, False),
                                       (50, 50 * viewer.MIB, True),
                                       (50, 50 * viewer.MIB + 1, True),
                                       (-50, 100 * viewer.MIB, False),
                                       (50, None, False), (50, 0, False), (50, -1, False)]:
            with self.subTest(offset=offset, rate=rate):
                self.data["performance"] = {"samples": [{"offset_from_stall_ms": offset,
                    "interval_ms": 1000, "system": {"disk_read_Bps": rate},
                    "processes": [{"name": "network-only", "io_read_Bps": 200 * viewer.MIB}]}]}
                ideas = {idea: (evidence, steps) for idea, evidence, steps in viewer.investigation(self.read())}
                self.assertEqual("Storage I/O correlation lead (not proven saturation)" in ideas, expected)
                if expected:
                    evidence, steps = ideas["Storage I/O correlation lead (not proven saturation)"]
                    self.assertIn("MiB/s / n/a", evidence)
                    self.assertIn("Throughput alone", evidence)
                    self.assertIn("50 MiB/s workload heuristic", evidence)
                    self.assertIn("only part of the stall", evidence)
                    self.assertIn("response times", steps)

    def test_queue_backlog_uses_only_trigger_bin_and_motion_is_not_hardware_verdict(self):
        self.data["timing_bins"] = [{"offset_ms": -100, "max_monitor_queue_ms": 500},
                                    {"offset_ms": 0, "max_monitor_queue_ms": 0}]
        self.data["evidence"] = [{"kind": "motion_gap_with_catch_up", "duration_ms": 150}]
        ideas = {idea: (evidence, steps) for idea, evidence, steps in viewer.investigation(self.read())}
        self.assertNotIn("Possible monitor processing backlog", ideas)
        self.assertNotIn("Windows input delivery / scheduling lead", ideas)
        evidence, steps = ideas["Interrupted input stream: connection or scheduling lead"]
        self.assertIn("cannot distinguish", evidence)
        self.assertIn("direct USB port", steps)
        self.assertIn("one variable at a time", steps)

    def test_summary_and_html_share_actionable_ideas_without_changing_snapshot(self):
        self.data["performance"] = {"samples": [{"offset_from_stall_ms": 50,
            "interval_ms": 1000, "system": {"cpu_percent": 95,
                "memory_used_percent": 99, "memory_available_bytes": 64 * viewer.MIB},
            "processes": [{"name": "<suspect&>", "pid": 4, "cpu_percent": 80}]}]}
        d = self.read()
        original = self.path.read_bytes()
        report = viewer.render(d, self.path.name)
        result = subprocess.run([sys.executable, str(Path(viewer.__file__)), str(self.path), "--summary"],
                                capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        for idea, evidence, steps in viewer.investigation(d):
            self.assertIn(idea, report)
            self.assertIn(idea, result.stdout)
            self.assertIn(f"Next steps: {steps}", result.stdout)
        self.assertIn("not confirmed root causes", result.stdout)
        self.assertIn("&lt;suspect&amp;&gt;", report)
        self.assertNotIn("<suspect&>", report)
        self.assertEqual(self.path.read_bytes(), original)
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])
        self.assertEqual(d, self.data)

    def test_older_capture_no_performance_or_bins_and_no_overwrite(self):
        del self.data["timing_bins"]
        self.data["post_window_complete"] = False
        d = self.read()
        report = viewer.render(d, self.path.name)
        self.assertIn("No resource samples", report)
        self.assertIn("No timing bins", report)
        self.assertIn("full post-trigger window", report)
        self.assertIn("Resource cause remains undetermined", report)
        self.assertIn("allow the sampler to warm up", report)
        first = viewer.save_report(self.path, report)
        second = viewer.save_report(self.path, "other")
        self.assertNotEqual(first, second)
        self.assertEqual(first.read_text(encoding="utf-8"), report)
        self.assertEqual(d, viewer.load(self.path))

    def test_malformed_timeline_is_rejected(self):
        self.data["timing_bins"][0]["offset_ms"] = "not a timestamp"
        with self.assertRaisesRegex(ValueError, "offset"):
            self.read()

    def test_extended_capture_health_chronology_and_resource_metrics_are_visible(self):
        self.data.update(capture_window={"pre_ms": 30000, "post_ms": 5000,
            "available_start_ms": -10000, "available_end_ms": 5000},
            clock={"trigger_perf_counter_s": 100, "perf_counter_anchor_s": 90,
                   "utc_anchor": "2026-01-01T00:00:00+00:00", "anchor_uncertainty_ms": .01},
            session_context={"app_version": "3.1.1", "artifact_sha256": "a" * 64,
                             "settings": {"display_mode": "<overlay>"}},
            monitor={"pid": 42, "thread_ids": {"ui": 10}, "health_samples": [
                {"offset_from_stall_ms": 20, "ui_lateness_ms": 2600, "ui_work_ms": 5,
                 "queue_depth": 7, "oldest_queued_age_ms": 2600, "input_coverage": "available",
                 "listener_alive": True}], "coverage_changes": []},
            event_timings=[{"event_id": 9, "input_type": "click", "windows_event_tick_ms": 2**32-80,
                "hook_tick_ms": 40, "hook_perf_counter_s": 99.999, "enqueue_perf_counter_s": 100,
                "dequeue_perf_counter_s": 102.6, "delivery_ms": 120, "queue_wait_ms": 2600}])
        self.data["performance"] = {"samples": [{"offset_from_stall_ms": 500,
            "interval_ms": 1000, "system": {"cpu_percent": 30, "committed_bytes": 5 * viewer.MIB,
                "commit_limit_bytes": 10 * viewer.MIB, "page_reads_per_sec": 2,
                "disk_read_latency_ms": 120, "per_core_cpu_percent": {"0,0": 100}},
            "monitor_threads": [{"role": "ui", "tid": 10, "cpu_percent_one_core": 5}],
            "processes": [{"name": "python", "pid": 42, "is_monitor": True}]}]}
        d = self.read()
        notes = " ".join(viewer.triage(d))
        self.assertIn("Captured window", notes)
        self.assertIn("2,600 ms", notes)
        self.assertIn("Correlated event 9", notes)
        report = viewer.render(d, self.path.name)
        for detail in ("Correlated triggering events", "UI heartbeat and input queue history",
                       "Per-logical-processor CPU", "Disk read latency (ms)", "Page reads /s",
                       "python (monitor)", "Monitor thread CPU", "a" * 64):
            self.assertIn(detail, report)
        self.assertIn("&lt;overlay&gt;", report)
        self.assertNotIn("<overlay>", report)

    def test_malformed_optional_diagnostic_containers_are_rejected(self):
        for key in ("clock", "capture_window", "monitor", "session_context"):
            with self.subTest(key=key):
                self.data[key] = []
                with self.assertRaisesRegex(ValueError, key):
                    self.read()
                del self.data[key]

    def test_new_clock_identity_and_self_cost_fields_are_visible_and_escaped(self):
        self.data["clock"] = {"trigger_perf_counter_s": 100, "trigger_qpc_ticks": 1_000_000_000,
            "qpc_frequency_hz": 10_000_000, "utc_anchor_difference_ms": 250,
            "capture_anchor": {"utc_anchor": "2026-01-01T00:00:00+00:00", "perf_counter_anchor_s": 100}}
        self.data["etw"] = {"status": "saved", "identities": {"status": "available", "processes": [
            {"pid": 9, "name": "<unsafe>", "created_filetime_100ns": 134415095258568377,
             "parent_status": "reused_pid", "threads": [
                 {"tid": 10, "created_filetime_100ns": 134415095258568477, "lifetime_cpu_100ns": 1234}]}]}}
        self.data["performance"] = {"samples": [{"offset_from_stall_ms": 500, "interval_ms": 1000,
            "sampler_wall_ms": 20, "sampler_cpu_ms": 15.625, "process_disk_status": "sampled",
            "process_disk_probes": 2, "processes": [{"pid": 9, "disk_interval_ms": 2000,
                "disk_sample_perf_counter_s": 100.55, "disk_status": "sampled"}]}]}
        d = self.read()
        self.assertIn("UTC anchor drift", " ".join(viewer.triage(d)))
        report = viewer.render(d, self.path.name)
        for expected in ("134415095258568377", "reused_pid", "&lt;unsafe&gt;", "Sampler self-cost",
                         "Disk interval (ms)", "Disk probe end offset (ms)",
                         "not historical rundown", "ETL header end times"):
            self.assertIn(expected, report)
        self.assertIn("<td>2,000</td><td>50</td><td>sampled</td>", report)
        self.assertNotIn("<unsafe>", report)
        self.assertEqual(d, self.data)

    def test_malformed_identity_and_fresh_clock_containers_are_rejected(self):
        for extra in ({"etw": {"identities": []}}, {"etw": {"identities": {"processes": [{"threads": 42}]}}},
                      {"clock": {"capture_anchor": []}}):
            with self.subTest(extra=extra):
                self.data.update(extra)
                with self.assertRaises(ValueError):
                    self.read()
                for key in extra:
                    del self.data[key]

    def test_clock_difference_within_measurement_uncertainty_does_not_assert_drift(self):
        self.data["clock"] = {"utc_anchor_difference_ms": 250, "anchor_uncertainty_ms": 150,
                             "capture_anchor": {"anchor_uncertainty_ms": 200}}
        self.assertNotIn("UTC anchor drift", " ".join(viewer.triage(self.read())))
        self.data["clock"]["capture_anchor"]["anchor_uncertainty_ms"] = 1
        self.assertIn("combined anchor uncertainty 151 ms", " ".join(viewer.triage(self.read())))
