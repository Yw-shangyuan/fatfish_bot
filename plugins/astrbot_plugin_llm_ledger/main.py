from __future__ import annotations

import asyncio
from pathlib import Path

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star, register
from astrbot.core.provider.provider import Provider

PLUGIN_DIR = Path(__file__).resolve().parent
import sys

if str(PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(PLUGIN_DIR))

from ledger import RingLedger  # noqa: E402
from wrapper import install_ledger_hooks, uninstall_ledger_hooks  # noqa: E402

DEFAULT_DIR = "/home/ubuntu/AstrBot/data/logs/llm_ledger"
DEFAULT_SHARD_MB = 5


@register(
    "astrbot_plugin_llm_ledger",
    "FatFish",
    "全量 LLM 模型调用账本（环形分片自动清理）",
    "0.1.0",
)
class LlmLedgerPlugin(Star):
    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.config = config
        ledger_dir = str(config.get("ledger_dir") or DEFAULT_DIR)
        try:
            mb = max(1, int(config.get("shard_max_mb", DEFAULT_SHARD_MB)))
        except (TypeError, ValueError):
            mb = DEFAULT_SHARD_MB
        self.ledger = RingLedger(ledger_dir, max_shard_bytes=mb * 1024 * 1024)

    async def initialize(self) -> None:
        if not self.config.get("enable", True):
            logger.info("[llm_ledger] 已在配置中停用，未挂载记账")
            return
        uninstall_ledger_hooks()
        info = install_ledger_hooks(
            self.ledger,
            Provider,
            provider_manager=getattr(self.context, "provider_manager", None),
        )
        logger.info(f"[llm_ledger] 账本已挂载，包装了 {info['wrapped']} 个模型方法，目录 {self.ledger.directory}")

    @filter.command("模型账本")
    async def query_ledger(self, event: AstrMessageEvent, hours: str = "24"):
        if not event.is_admin():
            return
        try:
            h = float(hours)
            if not (0.5 <= h <= 24 * 30):
                raise ValueError
        except (TypeError, ValueError):
            yield event.plain_result("用法：/模型账本 [小时数]（0.5 到 720 之间，默认 24）")
            return

        data = await asyncio.to_thread(self.ledger.summary, h)
        lines = [
            f"最近 {h:g} 小时模型调用：共 {data['total']} 次，失败 {data['fail']} 次",
            "—— 按模型/通道 ——",
        ]
        if data["by_model"]:
            for name, s in data["by_model"].items():
                total_in = s["in_other"] + s["in_cached"]
                lines.append(
                    f"• {name}：{s['calls']} 次（失败 {s['fail']}）\n"
                    f"   输入合计 {total_in}（缓存 {s['in_cached']}），输出 {s['out']}"
                )
        else:
            lines.append("（暂无记录）")

        lines.append("—— 按调用来源 ——")
        for name, s in list(data["by_src"].items())[:10]:
            lines.append(f"• {name}：{s['calls']} 次（失败 {s['fail']}）")

        mb = self.ledger.disk_usage_bytes() / (1024 * 1024)
        lines.append(f"账本磁盘占用：{mb:.2f} MB（环形分片，满槽自动覆盖最旧记录）")

        if data["recent_errors"]:
            lines.append("—— 最近错误摘要 ——")
            lines.extend(data["recent_errors"][-3:])

        text = "\n".join(lines)
        yield event.plain_result(text[:3800])

    async def terminate(self):
        uninstall_ledger_hooks()
        logger.info("[llm_ledger] 已卸载并还原所有模型方法包装")
