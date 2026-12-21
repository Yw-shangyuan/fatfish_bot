from __future__ import annotations

import json
import tempfile
import time
import unittest
from pathlib import Path

from activity import (
    ActivityTracker,
    is_expired,
    read_payload,
    session_key,
    stale_after,
    worst_entry,
)


class ActivityTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(
            prefix=".activity-test-",
            dir=Path(__file__).resolve().parent,
        )
        self.path = Path(self.temp.name) / "llm_activity.json"

    def tearDown(self):
        self.temp.cleanup()

    def tracker(self, deadline=150, enabled=True):
        return ActivityTracker(self.path, deadline_sec=deadline, enabled=enabled)

    def test_session_key_is_stable_and_does_not_leak_umo(self):
        key = session_key("aiocqhttp:GroupMessage:123")
        self.assertEqual(key, session_key("aiocqhttp:GroupMessage:123"))
        self.assertNotEqual(key, session_key("aiocqhttp:GroupMessage:456"))
        self.assertNotIn("aiocqhttp", key)
        self.assertEqual(len(key), 16)

    def test_full_lifecycle_phases_and_rounds(self):
        tracker = self.tracker()
        tracker.enter("umo-a", private=False)
        payload = read_payload(self.path)
        self.assertEqual(payload["active"][session_key("umo-a")]["phase"], "waiting_llm")
        self.assertFalse(payload["active"][session_key("umo-a")]["private"])

        tracker.llm_round("umo-a")
        tracker.llm_round("umo-a")
        entry = read_payload(self.path)["active"][session_key("umo-a")]
        self.assertEqual(entry["rounds"], 2)
        self.assertEqual(entry["phase"], "llm")

        tracker.tool_start("umo-a", "astr_kb_search")
        entry = read_payload(self.path)["active"][session_key("umo-a")]
        self.assertEqual(entry["phase"], "tool")
        self.assertEqual(entry["tool"], "astr_kb_search")

        tracker.tool_done("umo-a")
        self.assertEqual(
            read_payload(self.path)["active"][session_key("umo-a")]["phase"],
            "tool_result",
        )

        tracker.mark_degraded("umo-a")
        self.assertTrue(read_payload(self.path)["active"][session_key("umo-a")]["degraded"])

        tracker.finish("umo-a")
        payload = read_payload(self.path)
        self.assertEqual(payload["active"], {})
        self.assertIsNotNone(payload["last"])
        self.assertEqual(payload["last"]["rounds"], 2)
        self.assertTrue(payload["last"]["degraded"])

    def test_over_deadline_uses_recorded_start_time(self):
        tracker = self.tracker(deadline=2)
        tracker.enter("umo-b")
        self.assertFalse(tracker.over_deadline("umo-b"))
        payload = read_payload(self.path)
        payload["active"][session_key("umo-b")]["started"] = time.time() - 5
        self.path.write_text(json.dumps(payload), encoding="utf-8")
        self.assertTrue(tracker.over_deadline("umo-b"))

    def test_stale_entries_are_dropped_on_next_write(self):
        tracker = self.tracker(deadline=10)
        tracker.enter("umo-c")
        payload = read_payload(self.path)
        payload["active"][session_key("umo-c")]["started"] = time.time() - 10_000
        self.path.write_text(json.dumps(payload), encoding="utf-8")
        tracker.enter("umo-d")
        keys = read_payload(self.path)["active"].keys()
        self.assertNotIn(session_key("umo-c"), keys)
        self.assertIn(session_key("umo-d"), keys)

    def test_stale_floor_protects_heavy_requests(self):
        self.assertGreaterEqual(stale_after(1), stale_after(0))
        self.assertGreater(stale_after(600), 600)

    def test_is_expired_boundaries(self):
        now = time.time()
        self.assertTrue(is_expired(now - 150, 150, now))
        self.assertFalse(is_expired(now - 149, 150, now))
        self.assertFalse(is_expired(now - 999, 0, now), "deadline 0 disables the limit")
        self.assertFalse(is_expired("not-a-number", 150, now))

    def test_worst_entry_picks_oldest_and_skips_stale(self):
        now = time.time()
        payload = {
            "deadline_sec": 10,
            "stale_after": 30,
            "active": {
                "a": {"started": now - 5, "phase": "llm", "rounds": 1},
                "b": {"started": now - 20, "phase": "tool", "tool": "web_search"},
                "c": {"started": now - 500, "phase": "llm", "rounds": 9},
            },
        }
        worst = worst_entry(payload)
        self.assertEqual(worst["phase"], "tool")
        self.assertEqual(worst["elapsed"], 20.0)

    def test_disabled_tracker_writes_nothing(self):
        tracker = self.tracker(enabled=False)
        tracker.enter("umo-e")
        tracker.llm_round("umo-e")
        tracker.finish("umo-e")
        self.assertFalse(self.path.exists())
        self.assertFalse(tracker.over_deadline("umo-e"))

    def test_read_payload_rejects_garbage(self):
        self.path.write_text("{not json", encoding="utf-8")
        self.assertIsNone(read_payload(self.path))
        self.path.write_text('{"active": 5}', encoding="utf-8")
        self.assertIsNone(read_payload(self.path))
        self.assertIsNone(read_payload(self.path.parent / "missing.json"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
