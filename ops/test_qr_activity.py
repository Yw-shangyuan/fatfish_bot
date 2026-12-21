from __future__ import annotations

import json
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "plugin"))

import qr_portal


class PanelActivityTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(
            prefix=".panel-activity-test-",
            dir=Path(__file__).resolve().parent,
        )
        self.file = Path(self.temp.name) / "llm_activity.json"
        self.original = qr_portal.ACTIVITY_FILE
        qr_portal.ACTIVITY_FILE = str(self.file)

    def tearDown(self):
        qr_portal.ACTIVITY_FILE = self.original
        self.temp.cleanup()

    def write(self, payload):
        self.file.write_text(json.dumps(payload), encoding="utf-8")

    def test_missing_file_reads_as_unknown_not_error(self):
        self.assertIsNone(qr_portal.activity_view())

    def test_malformed_file_reads_as_unknown(self):
        self.write("this is not json")
        self.assertIsNone(qr_portal.activity_view())

    def test_idle_summary(self):
        self.write({"deadline_sec": 150, "stale_after": 450, "active": {}, "last": None})
        view = qr_portal.activity_view()
        self.assertEqual(view["count"], 0)
        self.assertIsNone(view["worst"])
        self.assertEqual(view["deadline"], 150)

    def test_worst_entry_and_label(self):
        now = time.time()
        self.write(
            {
                "deadline_sec": 150,
                "stale_after": 450,
                "active": {
                    "a": {"started": now - 3, "phase": "llm", "rounds": 2},
                    "b": {
                        "started": now - 40,
                        "phase": "tool",
                        "tool": "astr_kb_search",
                        "rounds": 3,
                    },
                },
                "last": {"duration": 4.2, "rounds": 1},
            }
        )
        view = qr_portal.activity_view()
        self.assertEqual(view["count"], 2)
        self.assertEqual(view["worst"], 40.0)
        self.assertEqual(view["label"], "执行工具 astr_kb_search")
        self.assertEqual(view["last_duration"], 4.2)
        self.assertEqual(view["last_rounds"], 1)

    def test_stale_entries_are_not_reported_as_running(self):
        old = time.time() - 100_000
        self.write(
            {
                "deadline_sec": 150,
                "stale_after": 450,
                "active": {"ghost": {"started": old, "phase": "llm", "rounds": 9}},
            }
        )
        view = qr_portal.activity_view()
        self.assertEqual(view["count"], 0)
        self.assertIsNone(view["worst"])

    def test_unreadable_entry_timestamp_is_skipped(self):
        self.write(
            {
                "deadline_sec": 150,
                "stale_after": 450,
                "active": {"bad": {"started": "oops", "phase": "llm"}},
            }
        )
        self.assertEqual(qr_portal.activity_view()["count"], 0)

    def test_phase_labels(self):
        cases = {
            ("waiting_llm", "", 0): "等待模型排队",
            ("llm", "", 4): "模型第 4 轮",
            ("tool", "web_search", 2): "执行工具 web_search",
            ("tool_result", "", 2): "工具已返回",
        }
        for (phase, tool, rounds), expected in cases.items():
            entry = {"phase": phase, "tool": tool, "rounds": rounds}
            self.assertEqual(qr_portal.phase_label(entry), expected)

    def test_status_json_exposes_thinking_fields(self):
        now = time.time()
        self.write(
            {
                "deadline_sec": 150,
                "stale_after": 450,
                "active": {"a": {"started": now - 12, "phase": "llm", "rounds": 2}},
                "last": {"duration": 3.0, "rounds": 1},
            }
        )
        payload = json.loads(qr_portal.status_json())
        for key in ("a", "u", "r", "s", "k", "e", "g", "d", "l", "o", "n", "q"):
            self.assertIn(key, payload)
        self.assertEqual(payload["k"], 1)
        self.assertEqual(payload["g"], "模型第 2 轮")
        self.assertEqual(payload["d"], 150)

    def test_restart_cooldown_blocks_second_click(self):
        qr_portal._state["last_restart"] = time.time()
        note = qr_portal.restart_protocol()
        self.assertIn("冷却中", note)

    def test_qr_refresh_cooldown_blocks_second_click(self):
        qr_portal._state["last_qr_refresh"] = time.time()
        note = qr_portal.refresh_qr()
        self.assertIn("冷却中", note)

    def test_run_action_dispatches_new_button(self):
        qr_portal._state["last_qr_refresh"] = time.time()
        note = qr_portal.run_action("qr_refresh", {})
        self.assertIn("冷却中", note)
        self.assertNotEqual(note, "未知动作")

    def test_offline_page_offers_refresh_and_restart(self):
        original = qr_portal.login_info
        qr_portal.login_info = lambda: (False, None, None)
        try:
            html = qr_portal.page("tok", "")
        finally:
            qr_portal.login_info = original
        self.assertIn("刷新登录二维码", html)
        self.assertIn('value="qr_refresh"', html)
        self.assertIn("重启 SnowLuma", html)
        self.assertIn("重启 SnowLuma 不会恢复登录", html)
        # The restart label must no longer promise a QR swap.
        self.assertNotIn("重启 SnowLuma 换码", html)

    def test_online_page_still_has_status_placeholders(self):
        original = qr_portal.login_info
        qr_portal.login_info = lambda: (True, "1", "nick")
        try:
            html = qr_portal.page("tok", "")
        finally:
            qr_portal.login_info = original
        self.assertIn("肥鱼在线，无需登录", html)
        self.assertNotIn('value="qr_refresh"', html)
        self.assertIn('id="thline"', html)
        self.assertIn('id="snhint"', html)

    def test_live_status_carries_thinking_fields(self):
        now = time.time()
        self.write(
            {
                "deadline_sec": 150,
                "stale_after": 450,
                "active": {"a": {"started": now - 12, "phase": "llm", "rounds": 2}},
            }
        )
        html = qr_portal.page("tok", "")
        self.assertIn('id="thline"', html)
        self.assertIn("已达总时长上限", html)
        self.assertIn("轮模型往返", html)


if __name__ == "__main__":
    unittest.main(verbosity=2)
