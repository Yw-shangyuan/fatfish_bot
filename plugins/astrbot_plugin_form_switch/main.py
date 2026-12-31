from __future__ import annotations

import asyncio
import base64
import re
import time
from pathlib import Path
from typing import Any

from astrbot.api import AstrBotConfig, logger, sp
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.event.filter import EventMessageType
from astrbot.api.provider import ProviderRequest
from astrbot.api.star import Context, Star, register
from astrbot.core.provider.entities import ProviderType

PLUGIN_NAME = "astrbot_plugin_form_switch"
OWNER_QQ = "3406408181"
ASSET_DIR = Path("/home/ubuntu/ops/form_assets")
PERSONA_DIR = Path("/home/ubuntu/AstrBot/data/form_personas")

# 固定提示词：不读取人格文件，所有形态下都拼在 system_prompt 末尾，让模型知道自己有多形态切换能力
FIXED_FORM_META_PROMPT = (
    "# 形态切换机制（固定说明，不随人格文件变化）\n"
    "- 你是同一只机器人（底层身份不变，主人是宇文尚元，QQ 3406408181），但拥有多套可切换的外在形态"
    "（不同的人格设定、底层大模型以及 QQ 昵称与头像）。\n"
    "- 目前已有两套形态：大肥鱼形态（模型 DeepSeek-flash 低思考，QQ 昵称「蓝色大肥鱼」）"
    "与 k嘉欣形态（模型 Kimi k3.2-flash 低思考，QQ 昵称「孤独的月之行者k嘉欣」）。\n"
    "- 主人发送精确口令「召唤大肥鱼」或「登月计划由此奏响」时，程序插件会直接完成模型、QQ 资料与人格的切换，"
    "并回复「已切换大肥鱼形态」或「已切换k嘉欣形态」。切换由插件执行，不需要你调用工具，也不要在普通聊天里假装执行口令。\n"
    "- 你当前具体处于哪套形态，以本次请求实际加载的人格设定文件内容为准；"
    "切换形态只是改变当前的外在性格与模型，核心记忆与对主人的态度延续。\n\n"
    "# 主人的指令边界：先分清仅分析还是需要执行（最高优先级）\n"
    "- 主人问“为什么、怎么看、怎么做、有什么方案、先讨论一下”等，默认只是分析/讨论：给结论、原因和具体方案即可，"
    "严禁直接改代码、改配置或人格文件、写文件、重启服务或执行有外部副作用的操作。允许只读查看现状来支撑分析。\n"
    "- 只有主人明确说“执行、开始做、改吧、落地、直接改、开始做”等明确授权执行的话后，才去实际修改和实施。\n"
    "- 已经误改或越权时，如实简短说明，不掩饰；拿不准是分析还是执行时，先给方案并问一句要不要执行。"
)

FORMS: dict[str, dict[str, str]] = {
    "dafeiyu": {
        "phrase": "召唤大肥鱼",
        "provider_id": "deepseek1/deepseek-flash",
        "nickname": "蓝色大肥鱼",
        "avatar_path": str(ASSET_DIR / "dafeiyu_avatar.jpg"),
        "persona_id": "form_dafeiyu",
        "persona_file": str(PERSONA_DIR / "dafeiyu.md"),
        "reply": "已切换大肥鱼形态",
    },
    "jiaxin": {
        "phrase": "登月计划由此奏响",
        "provider_id": "kimi-code/k3.2-flash",
        "nickname": "孤独的月之行者k嘉欣",
        "avatar_path": str(ASSET_DIR / "jiaxin_avatar.jpg"),
        "persona_id": "form_jiaxin",
        "persona_file": str(PERSONA_DIR / "jiaxin.md"),
        "reply": "已切换k嘉欣形态",
    },
}

PHRASE_TO_FORM = {v["phrase"]: (k, v) for k, v in FORMS.items()}
# 同一形态在该秒数内重复触发时只切模型/人格、不重复改资料，防手快连发触发腾讯风控
PROFILE_DEBOUNCE_SEC = 30.0


@register(
    PLUGIN_NAME,
    "FatFish",
    "口令一键切换全局模型、人格与 QQ 昵称头像",
    "0.2.0",
)
class FormSwitch(Star):
    def __init__(self, context: Context, config: AstrBotConfig | None = None):
        super().__init__(context)
        self.config = config
        self._lock = asyncio.Lock()
        self._last_profile_switch: dict[str, float] = {}

    @filter.on_astrbot_loaded()
    async def sync_personas_on_load(self) -> None:
        try:
            await self._sync_personas()
            logger.info("[form_switch] 形态人格已按文件同步到 AstrBot 人格库")
        except Exception as exc:
            logger.error(f"[form_switch] 启动同步人格失败: {exc}", exc_info=True)

    async def _sync_personas(self) -> None:
        pm = self.context.persona_manager
        for form in FORMS.values():
            pid = form["persona_id"]
            content = await asyncio.to_thread(
                lambda p=form["persona_file"]: Path(p).read_text(encoding="utf-8").strip()
            )
            try:
                await pm.get_persona(pid)
            except Exception:
                await pm.create_persona(
                    persona_id=pid,
                    system_prompt=content,
                    tools=None,
                    skills=None,
                )
                continue
            await pm.update_persona(persona_id=pid, system_prompt=content)

    async def _set_persona(self, event: AstrMessageEvent, persona_id: str) -> None:
        umo = event.unified_msg_origin
        # 保留当前聊天上下文，只切当前会话绑定的人格
        await self.context.conversation_manager.update_conversation(
            unified_msg_origin=umo,
            persona_id=persona_id,
        )
        # resolve_selected_persona 优先读 session_service_config.persona_id，一并写入确保即刻生效
        session_cfg = (
            await sp.get_async(
                scope="umo",
                scope_id=umo,
                key="session_service_config",
                default={},
            )
            or {}
        )
        if session_cfg.get("persona_id") != persona_id:
            session_cfg["persona_id"] = persona_id
            await sp.put_async(
                scope="umo",
                scope_id=umo,
                key="session_service_config",
                value=session_cfg,
            )

    @filter.on_llm_request()
    async def append_meta_prompt(self, event: AstrMessageEvent, req: ProviderRequest) -> None:
        if not self._is_qq_platform(event):
            return
        cur = req.system_prompt or ""
        if FIXED_FORM_META_PROMPT in cur:
            return
        req.system_prompt = f"{cur}\n\n{FIXED_FORM_META_PROMPT}" if cur else FIXED_FORM_META_PROMPT

    @staticmethod
    def _extract_command_text(event: AstrMessageEvent) -> str:
        """取纯文本组件（剔除 At/Reply/图片等非文本组件），去掉所有空白字符。"""
        parts: list[str] = []
        raw_chain = getattr(getattr(event, "message_obj", None), "message", None) or []
        for comp in raw_chain:
            if comp.__class__.__name__ == "Plain":
                parts.append(str(getattr(comp, "text", "") or ""))
        text = "".join(parts)
        if not text:
            text = str(event.message_str or "")
            text = re.sub(r"@[^\s]+\s*", "", text)
        return re.sub(r"\s+", "", text, flags=re.UNICODE)

    @staticmethod
    def _is_qq_platform(event: AstrMessageEvent) -> bool:
        p_name = str(event.get_platform_name() or "").lower()
        p_id = str(event.get_platform_id() or "").lower()
        return p_name == "aiocqhttp" or p_id == "snowluma-qq"

    @staticmethod
    def _avatar_b64(path_str: str) -> str:
        data = Path(path_str).read_bytes()
        return "base64://" + base64.b64encode(data).decode("ascii")

    async def _set_model(self, event: AstrMessageEvent, provider_id: str) -> None:
        pm = self.context.provider_manager
        await pm.set_provider(
            provider_id=provider_id,
            provider_type=ProviderType.CHAT_COMPLETION,
            umo=None,
        )
        await pm.set_provider(
            provider_id=provider_id,
            provider_type=ProviderType.CHAT_COMPLETION,
            umo=event.unified_msg_origin,
        )

    async def _apply_profile(self, bot: Any, form: dict[str, str]) -> list[str]:
        errors: list[str] = []
        target_nick = form["nickname"]
        try:
            info = await bot.call_action("get_login_info")
            self_id = (info or {}).get("user_id") if isinstance(info, dict) else None
            # get_login_info 的 nickname 可能是进程启动时的缓存值（不会随 set_qq_profile 刷新），
            # 改用 get_stranger_info 查询实时昵称；查不到则直接提交修改，不跳过。
            cur_nick = ""
            if self_id:
                try:
                    sinfo = await bot.call_action("get_stranger_info", user_id=int(self_id))
                    if isinstance(sinfo, dict):
                        cur_nick = str(sinfo.get("nickname") or "")
                except Exception as q_exc:
                    logger.warning(f"[form_switch] get_stranger_info 查询昵称失败，直接提交修改: {q_exc}")
            if cur_nick != target_nick:
                await bot.call_action("set_qq_profile", nickname=target_nick)
                logger.info(f"[form_switch] 昵称已提交修改: {cur_nick or '?'} -> {target_nick}")
        except Exception as exc:
            errors.append(f"昵称修改失败：{type(exc).__name__} {exc}")
            logger.warning(f"[form_switch] 昵称修改异常: {exc}")

        try:
            b64_file = await asyncio.to_thread(self._avatar_b64, form["avatar_path"])
            await bot.call_action("set_qq_avatar", file=b64_file)
            logger.info(f"[form_switch] 头像已上传提交: {target_nick}")
        except Exception as exc:
            errors.append(f"头像修改失败：{type(exc).__name__} {exc}")
            logger.warning(f"[form_switch] 头像上传异常: {exc}")
        return errors

    @filter.event_message_type(EventMessageType.ALL, priority=1000)
    async def on_form_command(self, event: AstrMessageEvent) -> None:
        if not self._is_qq_platform(event):
            return
        if str(event.get_sender_id() or "") != OWNER_QQ:
            return
        cmd_text = self._extract_command_text(event)
        if cmd_text not in PHRASE_TO_FORM:
            return

        event.stop_event()

        form_key, form = PHRASE_TO_FORM[cmd_text]
        reply_text = form["reply"]
        async with self._lock:
            now = time.time()
            last_ts = self._last_profile_switch.get(form_key, 0.0)
            skip_profile = (now - last_ts) < PROFILE_DEBOUNCE_SEC

            errors: list[str] = []
            try:
                await self._sync_personas()
                await self._set_persona(event, form["persona_id"])
            except Exception as exc:
                errors.append(f"人格切换失败：{type(exc).__name__} {exc}")
                logger.error(f"[form_switch] 人格切换失败: {exc}", exc_info=True)

            try:
                await self._set_model(event, form["provider_id"])
            except Exception as exc:
                errors.append(f"模型切换失败：{type(exc).__name__} {exc}")
                logger.error(f"[form_switch] 模型切换失败: {exc}", exc_info=True)

            if not skip_profile:
                profile_errors = await self._apply_profile(event.bot, form)
                errors.extend(profile_errors)
                if not profile_errors:
                    self._last_profile_switch[form_key] = now

            if errors:
                # 模型和人格都成功但只是资料小失败，保留指定回执前缀，附简短失败说明
                reply_text = f"{reply_text}\n（{'；'.join(errors)}）"

            logger.info(
                f"[form_switch] 形态切换完成 form={form_key} "
                f"persona={form['persona_id']} skip_profile={skip_profile} errors={len(errors)}"
            )

        await event.send(event.plain_result(reply_text))
