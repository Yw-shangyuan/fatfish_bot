"""QQ 纯规则门卫判定（零模型调用、零第三方依赖，可独立测试）。"""

from __future__ import annotations

import time
from datetime import datetime
from pathlib import Path
from typing import Any

QQ_STALE_MAX_AGE_SEC = 1800
RATE_WINDOW_SEC = 60.0


def read_mute_until(mute_file: str | Path, now: float | None = None) -> float | None:
    """读取静音文件里的截止时间戳；不存在或已过期返回 None（fail-open）。"""
    try:
        raw = Path(mute_file).read_text(encoding="utf-8").splitlines()
        until = float(raw[0].strip())
    except (OSError, ValueError, IndexError):
        return None
    return until if until > (time.time() if now is None else now) else None


def quiet_active(spec: str | None, now: datetime | None = None) -> bool:
    """判断当前是否处于 HH:MM-HH:MM 静默时段内；空值或非法格式视为关闭。"""
    text = str(spec or "").strip()
    if not text or "-" not in text:
        return False
    try:
        sh, sm = (int(x) for x in text.split("-", 1)[0].strip().split(":", 1))
        eh, em = (int(x) for x in text.split("-", 1)[1].strip().split(":", 1))
        if not (0 <= sh <= 23 and 0 <= eh <= 23 and 0 <= sm <= 59 and 0 <= em <= 59):
            return False
    except Exception:
        return False
    cur = (now or datetime.now()).hour * 60 + (now or datetime.now()).minute
    start, end = sh * 60 + sm, eh * 60 + em
    return (start <= cur < end) if start < end else (cur >= start or cur < end)


def group_pref(prefs: dict[str, Any] | None, gid: str, key: str, default: Any) -> Any:
    ent = (prefs or {}).get(str(gid)) or {}
    if not isinstance(ent, dict):
        return default
    v = ent.get(key)
    return default if v is None else v


def is_command_text(message_str: str | None, first_plain_text: str | None = None) -> bool:
    """识别斜杠命令：唤醒剥离 / 后优先看首段原始文本是否以 / 开头。"""
    if str(message_str or "").strip().startswith("/"):
        return True
    t = str(first_plain_text or "").strip()
    return t.startswith("/") if t else False


def evaluate_safety(
    cfg: dict[str, Any],
    prefs: dict[str, Any] | None,
    state: dict[str, Any],
    *,
    is_group: bool,
    gid: str,
    is_admin: bool,
    is_at: bool,
    raw_ts: float,
    now: float,
    now_dt: datetime | None = None,
) -> tuple[bool, str]:
    """消息入口安全判定，返回 (是否丢弃, 原因)。与既有 QQ 安全规则一致。"""
    if raw_ts and now - raw_ts > QQ_STALE_MAX_AGE_SEC:
        return True, "stale"
    if is_group:
        if group_pref(prefs, gid, "mute", bool(cfg.get("QQ_GROUP_MUTE", False))):
            if not (is_admin and is_at):
                return True, "group_mute"
        if quiet_active(cfg.get("QQ_QUIET_HOURS"), now_dt):
            return True, "quiet_hours"
        if group_pref(prefs, gid, "need_at", bool(cfg.get("QQ_NEED_AT", False))) and not is_at:
            return True, "need_at"

    per_min = int(cfg.get("QQ_RATE_PER_MIN", 0) or 0)
    if per_min > 0:
        if now < float(state.get("block_until", 0.0)):
            return True, "rate_cooldown"
        marks = state.setdefault("marks", [])
        marks[:] = [t for t in marks if now - t < RATE_WINDOW_SEC]
        if len(marks) >= per_min:
            cooldown = int(cfg.get("QQ_RATE_COOLDOWN_SEC", 0) or 0)
            if cooldown > 0:
                state["block_until"] = now + cooldown
            return True, "rate_limit"
        marks.append(now)
    return False, "pass"


def evaluate_llm_veto(
    cfg: dict[str, Any],
    prefs: dict[str, Any] | None,
    *,
    is_group: bool,
    gid: str,
    is_admin: bool,
    is_at: bool,
    now_dt: datetime | None = None,
) -> tuple[bool, str]:
    """LLM 请求前的纯规则兜底否决（只针对群聊，不做模型打分）。"""
    if not is_group:
        return False, "pass"
    if group_pref(prefs, gid, "mute", bool(cfg.get("QQ_GROUP_MUTE", False))) and not (is_admin and is_at):
        return True, "group_mute"
    if quiet_active(cfg.get("QQ_QUIET_HOURS"), now_dt):
        return True, "quiet_hours"
    if group_pref(prefs, gid, "need_at", bool(cfg.get("QQ_NEED_AT", False))) and not is_at:
        return True, "need_at"
    return False, "pass"
