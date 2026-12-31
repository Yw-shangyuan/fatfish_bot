from __future__ import annotations

import asyncio
import os
import tempfile
import time
import unittest
from pathlib import Path

from ledger import SHARD_COUNT, RingLedger, make_record
from wrapper import install_ledger_hooks, uninstall_ledger_hooks


class FakeUsage:
    def __init__(self, other=100, cached=20, out=5):
        self.input_other = other
        self.input_cached = cached
        self.output = out


class FakeResponse:
    def __init__(self, usage=None):
        self.usage = usage or FakeUsage()


class FakeProviderBase:
    pass


class OpenAIStyleProvider(FakeProviderBase):
    def __init__(self):
        self.provider_config = {"id": "test/openai-model", "model": "openai-model"}

    async def text_chat(self, **kwargs):
        return FakeResponse()

    async def text_chat_stream(self, **kwargs):
        yield FakeResponse(usage=None)
        yield FakeResponse(usage=FakeUsage(other=200, cached=50, out=9))


class AnthropicStyleProvider(FakeProviderBase):
    def __init__(self):
        self.provider_config = {"id": "test/anthropic-model", "model": "anthropic-model"}

    async def text_chat(self, **kwargs):
        raise RuntimeError("401 test failure")


class RingLedgerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix=".ledger-test-")
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_rotates_and_caps_at_shard_count(self):
        ledger = RingLedger(self.root, max_shard_bytes=1200)
        for i in range(600):
            ledger.write(make_record(
                provider="m", model="m", src=f"src_{i}", ms=10, ok=True,
                usage=FakeUsage(other=i, cached=0, out=1),
            ))
        files = list(self.root.glob("llm_usage.*.jsonl"))
        self.assertLessEqual(len(files), SHARD_COUNT)
        for f in files:
            self.assertLessEqual(f.stat().st_size, 2000)
        self.assertLessEqual(ledger.disk_usage_bytes(), SHARD_COUNT * 2000)

    def test_oldest_shard_overwritten_not_appended(self):
        ledger = RingLedger(self.root, max_shard_bytes=1024)
        # 写满远超一轮的数据，确认 0 号槽最终被覆盖而不是无限增长
        for i in range(400):
            ledger.write({"ts": "t", "epoch": time.time(), "idx": i, "ok": True})
        shards = [self.root / f"llm_usage.{k}.jsonl" for k in range(SHARD_COUNT)]
        used = [p for p in shards if p.exists()]
        self.assertLessEqual(len(used), SHARD_COUNT)
        for p in used:
            self.assertLess(p.stat().st_size, 1024)

    def test_restart_resumes_latest_active_shard(self):
        l1 = RingLedger(self.root, max_shard_bytes=50_000)
        l1.write(make_record(provider="p", model="m", src="s", ms=1, ok=True))
        idx1 = l1._idx
        time.sleep(0.02)
        os.utime(l1._shard_path(idx1), None)
        l2 = RingLedger(self.root, max_shard_bytes=50_000)
        l2.write(make_record(provider="p", model="m", src="s2", ms=1, ok=True))
        self.assertEqual(l2._idx, idx1)
        self.assertEqual(len(list(self.root.glob("llm_usage.*.jsonl"))), 1)

    def test_summary_aggregates_models_sources_and_errors(self):
        ledger = RingLedger(self.root, max_shard_bytes=50_000)
        ledger.write(make_record(provider="kimi", model="k", src="agent", ms=50, ok=True, usage=FakeUsage(100, 50, 10)))
        ledger.write(make_record(provider="kimi", model="k", src="agent", ms=50, ok=True, usage=FakeUsage(100, 0, 10)))
        ledger.write(make_record(provider="deepseek", model="d", src="bili", ms=50, ok=False, err="HTTP 402"))
        s = ledger.summary(1)
        self.assertEqual(s["total"], 3)
        self.assertEqual(s["fail"], 1)
        self.assertEqual(s["by_model"]["kimi"]["in_other"], 200)
        self.assertEqual(s["by_model"]["kimi"]["in_cached"], 50)
        self.assertEqual(s["by_model"]["kimi"]["out"], 20)
        self.assertEqual(s["by_src"]["agent"]["calls"], 2)
        self.assertIn("HTTP 402", s["recent_errors"][0])

    def test_corrupt_line_ignored(self):
        p = self.root / "llm_usage.0.jsonl"
        p.write_text("{bad json\n" + '{"epoch": 99999999999, "provider": "x", "ok": true}\n', encoding="utf-8")
        ledger = RingLedger(self.root)
        rows = ledger.read_window(100)
        self.assertEqual(len(rows), 1)


class WrapperTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix=".wrapper-test-")
        self.ledger = RingLedger(self.tmp.name)

    def tearDown(self):
        uninstall_ledger_hooks()
        self.tmp.cleanup()

    async def test_wrap_non_stream_success_and_uninstall(self):
        orig_cls_fn = OpenAIStyleProvider.__dict__["text_chat"]
        info = install_ledger_hooks(self.ledger, FakeProviderBase)
        self.assertGreaterEqual(info["wrapped"], 3)
        # 重复安装不应叠罗汉
        install_ledger_hooks(self.ledger, FakeProviderBase)
        self.assertIsNot(OpenAIStyleProvider.text_chat, orig_cls_fn)

        inst = OpenAIStyleProvider()
        resp = await inst.text_chat(prompt="hi")
        self.assertIsNotNone(resp)
        rows = self.ledger.read_window(1)
        self.assertEqual(len(rows), 1, "double install must not record twice per call")
        self.assertTrue(rows[0]["ok"])
        self.assertEqual(rows[0]["in_other"], 100)
        self.assertEqual(rows[0]["in_cached"], 20)
        self.assertEqual(rows[0]["out"], 5)

        uninstall_ledger_hooks()
        self.assertIs(OpenAIStyleProvider.text_chat, orig_cls_fn)

    async def test_wrap_error_records_failure_and_reraises(self):
        install_ledger_hooks(self.ledger, FakeProviderBase)
        inst = AnthropicStyleProvider()
        with self.assertRaises(RuntimeError):
            await inst.text_chat(prompt="hi")
        rows = self.ledger.read_window(1)
        self.assertEqual(len(rows), 1)
        self.assertFalse(rows[0]["ok"])
        self.assertIn("401 test failure", rows[0]["err"])

    async def test_wrap_stream_records_final_usage_once(self):
        install_ledger_hooks(self.ledger, FakeProviderBase)
        inst = OpenAIStyleProvider()
        chunks = [c async for c in inst.text_chat_stream(prompt="hi")]
        self.assertEqual(len(chunks), 2)
        rows = self.ledger.read_window(1)
        self.assertEqual(len(rows), 1)
        self.assertTrue(rows[0]["ok"])
        self.assertEqual(rows[0]["in_other"], 200)
        self.assertEqual(rows[0]["in_cached"], 50)
        self.assertEqual(rows[0]["out"], 9)

    async def test_manager_load_provider_covers_late_loaded_models(self):
        class DummyManager:
            def __init__(self):
                self.provider_insts = []

            async def load_provider(self, cfg):
                class LateOpenAIProvider(FakeProviderBase):
                    def __init__(self):
                        self.provider_config = {"id": cfg["id"], "model": cfg.get("model", "m")}

                    async def text_chat(self, **kwargs):
                        return FakeResponse()

                inst = LateOpenAIProvider()
                self.provider_insts.append(inst)
                return inst

        orig_load = DummyManager.load_provider
        mgr = DummyManager()
        install_ledger_hooks(self.ledger, FakeProviderBase, provider_manager=mgr)
        late = await mgr.load_provider({"id": "late/model", "model": "late"})
        resp = await late.text_chat(prompt="hi")
        self.assertIsNotNone(resp)
        rows = self.ledger.read_window(1)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["provider"], "late/model")

        uninstall_ledger_hooks()
        self.assertIs(DummyManager.load_provider, orig_load)
        self.assertFalse(getattr(late.text_chat, "__llm_ledger_wrapped__", False))

    def test_caller_label_does_not_crash_outside_plugin_paths(self):
        from wrapper import _caller_label
        label = _caller_label()
        self.assertIsInstance(label, str)
        self.assertTrue(label)


if __name__ == "__main__":
    unittest.main(verbosity=2)
