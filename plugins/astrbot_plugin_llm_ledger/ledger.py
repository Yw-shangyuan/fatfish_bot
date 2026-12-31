"""固定槽位的环形 JSONL 账本。

分片命名形如 <prefix>.0.jsonl … <prefix>.<N-1>.jsonl，槽位数量固定为 SHARD_COUNT。
当前活跃槽由文件修改时间最新者确定，进程重启后自动接续；
某槽体积达到上限后切到下一槽，下一槽已存在则以写模式截断重建（即淘汰最旧记录）。
磁盘总占用因此恒有上界（约 SHARD_COUNT × 单槽上限），无需外部状态文件。
"""

from __future__ import annotations

import json
import os
import threading
import time
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any

SHARD_COUNT = 10
DEFAULT_MAX_SHARD_BYTES = 5 * 1024 * 1024


class RingLedger:
    def __init__(self, directory: str | Path, max_shard_bytes: int = DEFAULT_MAX_SHARD_BYTES):
        self.directory = Path(directory)
        self.max_shard_bytes = max(int(max_shard_bytes), 1024)
        self._lock = threading.Lock()
        self._idx: int | None = None

    def _shard_path(self, idx: int) -> Path:
        return self.directory / f"llm_usage.{idx}.jsonl"

    def _detect_active_index(self) -> int:
        existing: list[tuple[float, int]] = []
        for idx in range(SHARD_COUNT):
            p = self._shard_path(idx)
            if p.exists():
                try:
                    existing.append((p.stat().st_mtime, idx))
                except OSError:
                    continue
        if not existing:
            return 0
        return max(existing)[1]

    def write(self, record: dict[str, Any]) -> None:
        line = json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"
        with self._lock:
            try:
                self.directory.mkdir(parents=True, exist_ok=True)
                if self._idx is None:
                    self._idx = self._detect_active_index()
                path = self._shard_path(self._idx)
                try:
                    size = path.stat().st_size
                except OSError:
                    size = 0
                rotate = size > 0 and size + len(line.encode("utf-8")) > self.max_shard_bytes
                if rotate:
                    self._idx = (self._idx + 1) % SHARD_COUNT
                    path = self._shard_path(self._idx)
                    mode = "w"
                else:
                    mode = "a"
                with path.open(mode, encoding="utf-8", newline="\n") as handle:
                    handle.write(line)
                    handle.flush()
                if rotate:
                    os.chmod(path, 0o600)
            except OSError:
                # 记账失败绝不影响业务调用。
                return

    def read_window(self, hours: float, now: float | None = None) -> list[dict[str, Any]]:
        cutoff = (time.time() if now is None else now) - max(hours, 0.0) * 3600
        rows: list[dict[str, Any]] = []
        for idx in range(SHARD_COUNT):
            p = self._shard_path(idx)
            try:
                if not p.exists() or p.stat().st_mtime < cutoff:
                    continue
                with p.open("r", encoding="utf-8", errors="replace") as handle:
                    for line in handle:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            row = json.loads(line)
                        except json.JSONDecodeError:
                            continue
                        if isinstance(row, dict) and float(row.get("epoch", 0) or 0) >= cutoff:
                            rows.append(row)
            except (OSError, ValueError, TypeError):
                continue
        rows.sort(key=lambda r: float(r.get("epoch", 0) or 0))
        return rows

    def summary(self, hours: float, now: float | None = None) -> dict[str, Any]:
        rows = self.read_window(hours, now=now)
        by_model: dict[str, dict[str, int]] = defaultdict(
            lambda: {"calls": 0, "in_other": 0, "in_cached": 0, "out": 0, "fail": 0}
        )
        by_src: dict[str, dict[str, int]] = defaultdict(lambda: {"calls": 0, "fail": 0})
        fail = 0
        recent_errors: list[str] = []
        for row in rows:
            model = str(row.get("provider") or row.get("model") or "unknown")
            slot = by_model[model]
            slot["calls"] += 1
            slot["in_other"] += int(row.get("in_other", 0) or 0)
            slot["in_cached"] += int(row.get("in_cached", 0) or 0)
            slot["out"] += int(row.get("out", 0) or 0)
            src = str(row.get("src") or "unknown")
            by_src[src]["calls"] += 1
            if not row.get("ok"):
                slot["fail"] += 1
                by_src[src]["fail"] += 1
                fail += 1
                recent_errors.append(
                    f"{row.get('ts', '')} [{src}] {str(row.get('err', ''))[:90]}"
                )
        return {
            "hours": hours,
            "total": len(rows),
            "fail": fail,
            "by_model": dict(sorted(by_model.items(), key=lambda kv: -kv[1]["calls"])),
            "by_src": dict(sorted(by_src.items(), key=lambda kv: -kv[1]["calls"])),
            "recent_errors": recent_errors[-5:],
        }

    def disk_usage_bytes(self) -> int:
        total = 0
        for idx in range(SHARD_COUNT):
            p = self._shard_path(idx)
            try:
                if p.exists():
                    total += p.stat().st_size
            except OSError:
                pass
        return total


def make_record(
    *,
    provider: str,
    model: str,
    src: str,
    ms: int,
    ok: bool,
    usage: Any = None,
    err: str = "",
) -> dict[str, Any]:
    rec: dict[str, Any] = {
        "ts": datetime.now().astimezone().isoformat(timespec="seconds"),
        "epoch": time.time(),
        "ms": int(ms),
        "ok": bool(ok),
        "provider": str(provider or ""),
        "model": str(model or ""),
        "src": str(src or "")[:100],
        "in_other": int(getattr(usage, "input_other", 0) or 0) if usage is not None else 0,
        "in_cached": int(getattr(usage, "input_cached", 0) or 0) if usage is not None else 0,
        "out": int(getattr(usage, "output", 0) or 0) if usage is not None else 0,
    }
    if err:
        rec["err"] = str(err).replace("\n", " ")[:120]
    return rec
