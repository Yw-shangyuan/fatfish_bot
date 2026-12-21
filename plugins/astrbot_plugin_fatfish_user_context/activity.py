"""会话级 LLM 请求活动跟踪与总时长兜底判定。

插件把每个会话正在进行的请求阶段写到一个 JSON 文件，供 8765 面板读取，
用于区分“还在跑”和“卡住了”。同时提供基于总时长的降级判定：
超过上限后剥掉本轮工具，强制模型基于已有信息直接作答。

状态文件只包含会话摘要哈希、阶段名、轮数和时间戳，
不写入原始 UMO、QQ 号、用户原话或模型回复正文。
"""

from __future__ import annotations

import hashlib
import json
import threading
import time
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 1

# 超过总时长上限的这个倍数仍未结束的条目视为残留，写入时丢弃。
STALE_AFTER_FACTOR = 3

# 无论倍数如何计算，条目至少保留这么多秒，避免误删正在进行的重型请求。
MIN_STALE_SEC = 300


def session_key(umo: str | None) -> str:
    """Return a short stable hash for a session, safe to expose in status files."""
    raw = f"umo:{umo or 'unknown'}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def is_expired(started_at: float, deadline_sec: int, now: float | None = None) -> bool:
    """Return True when a request already exceeded its total wall-clock budget."""
    if deadline_sec <= 0:
        return False
    try:
        started = float(started_at)
    except (TypeError, ValueError):
        return False
    return (time.time() if now is None else now) - started >= deadline_sec


def stale_after(deadline_sec: int) -> float:
    """Return the age in seconds after which an entry is treated as leftover."""
    try:
        deadline = int(deadline_sec)
    except (TypeError, ValueError):
        deadline = 0
    return max(MIN_STALE_SEC, STALE_AFTER_FACTOR * max(deadline, 1))


def empty_payload(deadline_sec: int) -> dict[str, Any]:
    return {
        "version": SCHEMA_VERSION,
        "updated": time.time(),
        "deadline_sec": int(deadline_sec),
        "active": {},
        "last": None,
    }


def read_payload(path: Path | str) -> dict[str, Any] | None:
    """Read one status file. Returns None when missing or malformed."""
    try:
        value = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        return None
    if not isinstance(value, dict) or not isinstance(value.get("active"), dict):
        return None
    return value


def worst_entry(payload: dict[str, Any] | None) -> dict[str, Any] | None:
    """Return the longest-running active entry, ignoring stale leftovers."""
    if not payload:
        return None
    now = time.time()
    cutoff = stale_after(payload.get("deadline_sec", 0))
    oldest = None
    oldest_age = -1.0
    for entry in payload.get("active", {}).values():
        if not isinstance(entry, dict):
            continue
        try:
            age = now - float(entry.get("started", now))
        except (TypeError, ValueError):
            continue
        if age > cutoff:
            continue
        if age > oldest_age:
            oldest_age = age
            oldest = entry
    if oldest is None:
        return None
    return {**oldest, "elapsed": round(oldest_age, 1)}


class ActivityTracker:
    """Maintain one JSON status file describing in-flight LLM requests."""

    def __init__(self, path: Path | str, deadline_sec: int = 150, enabled: bool = True):
        self.path = Path(path)
        self.deadline_sec = max(0, int(deadline_sec))
        self.enabled = bool(enabled)
        self._lock = threading.Lock()

    def _mutate(self, mutator) -> Any:
        """Atomically read, modify and rewrite the status file."""
        with self._lock:
            payload = read_payload(self.path) or empty_payload(self.deadline_sec)
            payload["deadline_sec"] = self.deadline_sec
            now = time.time()
            cutoff = stale_after(self.deadline_sec)
            kept = {}
            for key, entry in payload.get("active", {}).items():
                # A malformed timestamp must not disable tracking for everyone.
                try:
                    age = now - float(entry.get("started", now))
                except (AttributeError, TypeError, ValueError):
                    continue
                if isinstance(entry, dict) and age <= cutoff:
                    kept[key] = entry
            payload["active"] = kept
            result = mutator(payload, now)
            payload["updated"] = now
            payload["stale_after"] = cutoff
            self._write(payload)
            return result

    def _write(self, payload: dict[str, Any]) -> None:
        text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            # Reuse the store's atomic writer so the panel never sees a half file.
            from store import atomic_write_text

            atomic_write_text(self.path, text)
        except OSError:
            pass

    def over_deadline(self, umo: str | None) -> bool:
        """Return True when this session's request already exceeded the budget."""
        if not self.enabled or self.deadline_sec <= 0:
            return False
        payload = read_payload(self.path) or {}
        entry = (payload.get("active") or {}).get(session_key(umo))
        if not isinstance(entry, dict):
            return False
        return is_expired(entry.get("started"), self.deadline_sec)

    def enter(self, umo: str | None, *, private: bool = True, who: str = "") -> None:
        if not self.enabled:
            return
        key = session_key(umo)
        who_text = str(who or "")[:80]

        def mutate(payload, now):
            payload["active"][key] = {
                "started": now,
                "updated": now,
                "phase": "waiting_llm",
                "rounds": 0,
                "tool": "",
                "private": bool(private),
                "degraded": False,
                "who": who_text,
            }

        self._mutate(mutate)

    def llm_round(self, umo: str | None) -> None:
        if not self.enabled:
            return

        def mutate(payload, now):
            entry = payload["active"].get(session_key(umo))
            if entry is None:
                return
            entry["rounds"] = int(entry.get("rounds", 0)) + 1
            entry["phase"] = "llm"
            entry["tool"] = ""
            entry["updated"] = now

        self._mutate(mutate)

    def tool_start(self, umo: str | None, tool_name: str) -> None:
        if not self.enabled:
            return

        def mutate(payload, now):
            entry = payload["active"].get(session_key(umo))
            if entry is None:
                return
            entry["phase"] = "tool"
            entry["tool"] = str(tool_name or "")[:60]
            entry["updated"] = now

        self._mutate(mutate)

    def tool_done(self, umo: str | None) -> None:
        if not self.enabled:
            return

        def mutate(payload, now):
            entry = payload["active"].get(session_key(umo))
            if entry is None:
                return
            entry["phase"] = "tool_result"
            entry["updated"] = now

        self._mutate(mutate)

    def mark_degraded(self, umo: str | None) -> None:
        if not self.enabled:
            return

        def mutate(payload, now):
            entry = payload["active"].get(session_key(umo))
            if entry is None:
                return
            entry["degraded"] = True
            entry["updated"] = now

        self._mutate(mutate)

    def finish(self, umo: str | None) -> None:
        if not self.enabled:
            return
        key = session_key(umo)

        def mutate(payload, now):
            entry = payload["active"].pop(key, None)
            if entry is None:
                return
            try:
                duration = round(now - float(entry.get("started", now)), 1)
            except (TypeError, ValueError):
                duration = None
            payload["last"] = {
                "key": key,
                "duration": duration,
                "rounds": int(entry.get("rounds", 0)),
                "degraded": bool(entry.get("degraded")),
                "who": str(entry.get("who") or "")[:80],
                "finished": now,
            }

        self._mutate(mutate)
