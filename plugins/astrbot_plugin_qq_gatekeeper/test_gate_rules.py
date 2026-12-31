from __future__ import annotations

import tempfile
import unittest
from datetime import datetime
from pathlib import Path

from gate_rules import (
    evaluate_llm_veto,
    evaluate_safety,
    is_command_text,
    quiet_active,
    read_mute_until,
)


class GateRulesTests(unittest.TestCase):
    def setUp(self):
        self.cfg = {
            "QQ_NEED_AT": True,
            "QQ_QUIET_HOURS": "00:50-07:30",
            "QQ_GROUP_MUTE": False,
            "QQ_RATE_PER_MIN": 2,
            "QQ_RATE_COOLDOWN_SEC": 60,
        }
        self.now = 1_800_000_000.0
        self.dt = datetime(2026, 1, 1, 12, 0)

    def safety(self, **kw):
        args = dict(
            is_group=True, gid="123", is_admin=False, is_at=False,
            raw_ts=self.now, now=self.now, now_dt=self.dt,
        )
        args.update(kw)
        state = args.pop("state", None) or {"marks": [], "block_until": 0.0}
        prefs = args.pop("prefs", None) or {}
        return evaluate_safety(self.cfg, prefs, state, **args)

    def test_quiet_window_cross_midnight(self):
        self.assertTrue(quiet_active("00:50-07:30", datetime(2026, 1, 1, 1, 0)))
        self.assertTrue(quiet_active("00:50-07:30", datetime(2026, 1, 1, 0, 50)))
        self.assertFalse(quiet_active("00:50-07:30", datetime(2026, 1, 1, 7, 30)))
        self.assertFalse(quiet_active("23:30-02:00", datetime(2026, 1, 1, 12, 0)))
        self.assertTrue(quiet_active("23:30-02:00", datetime(2026, 1, 1, 23, 59)))
        self.assertFalse(quiet_active("bad-value", datetime(2026, 1, 1, 1, 0)))

    def test_group_need_at_blocks_unmentioned(self):
        drop, reason = self.safety(is_at=False)
        self.assertTrue(drop)
        self.assertEqual(reason, "need_at")
        drop, reason = self.safety(is_at=True)
        self.assertFalse(drop)

    def test_need_at_applies_to_admin_too_in_group(self):
        drop, reason = self.safety(is_admin=True, is_at=False)
        self.assertTrue(drop)
        self.assertEqual(reason, "need_at")

    def test_private_chat_not_limited_by_need_at_or_quiet(self):
        self.cfg["QQ_QUIET_HOURS"] = "00:00-23:59"
        drop, _ = self.safety(is_group=False, is_at=False)
        self.assertFalse(drop)

    def test_quiet_hours_blocks_group_even_with_at(self):
        self.cfg["QQ_QUIET_HOURS"] = "00:00-23:59"
        drop, reason = self.safety(is_at=True)
        self.assertTrue(drop)
        self.assertEqual(reason, "quiet_hours")

    def test_group_mute_only_owner_at_exempt(self):
        self.cfg["QQ_GROUP_MUTE"] = True
        self.assertTrue(self.safety(is_at=True, is_admin=False)[0])
        self.assertTrue(self.safety(is_at=False, is_admin=True)[0])
        self.assertFalse(self.safety(is_at=True, is_admin=True)[0])

    def test_group_pref_override_file(self):
        prefs = {"123": {"need_at": False, "mute": False}}
        self.assertFalse(self.safety(is_at=False, prefs=prefs)[0])

    def test_stale_message_dropped(self):
        drop, reason = self.safety(is_at=True, raw_ts=self.now - 2000)
        self.assertTrue(drop)
        self.assertEqual(reason, "stale")

    def test_rate_limit_and_cooldown(self):
        state = {"marks": [], "block_until": 0.0}
        def call(now):
            return evaluate_safety(self.cfg, {}, state, is_group=True, gid="1", is_admin=False, is_at=True, raw_ts=now, now=now, now_dt=self.dt)
        self.assertFalse(call(self.now)[0])
        self.assertFalse(call(self.now + 1)[0])
        drop, reason = call(self.now + 2)
        self.assertTrue(drop)
        self.assertEqual(reason, "rate_limit")
        self.assertGreater(state["block_until"], 0)
        self.assertEqual(call(self.now + 10)[1], "rate_cooldown")

    def test_command_text_detection(self):
        self.assertTrue(is_command_text("/reset"))
        self.assertTrue(is_command_text("reset", first_plain_text="/reset"))
        self.assertFalse(is_command_text("帮我改一下配置", first_plain_text="帮我改一下配置"))

    def test_mute_file(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "qq_mute"
            self.assertIsNone(read_mute_until(p, now=100))
            p.write_text("200\n", encoding="utf-8")
            self.assertEqual(read_mute_until(p, now=100), 200)
            self.assertIsNone(read_mute_until(p, now=201))

    def test_llm_veto_is_pure_rules_no_score(self):
        self.assertEqual(evaluate_llm_veto(self.cfg, {}, is_group=True, gid="123", is_admin=False, is_at=False, now_dt=self.dt), (True, "need_at"))
        self.assertEqual(evaluate_llm_veto(self.cfg, {}, is_group=False, gid="", is_admin=False, is_at=False, now_dt=self.dt), (False, "pass"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
