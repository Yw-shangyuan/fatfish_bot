#!/usr/bin/env python3
"""把 AstrBot 平台 id 从历史标签 napcat-qq 迁移为 snowluma-qq。

迁移内容：
1. data/cmd_config.json：platform id/name、id_whitelist 中的 umo 前缀
2. data_v4.db：conversations / preferences / umo_aliases / provider_stats 等表中的 umo 前缀
   （聊天正文 content 与历史消息文本不动）
3. data/workspaces/napcat-qq_* 目录改名 snowluma-qq_*

执行前完整备份 cmd_config.json 与数据库；任何一步异常自动回滚。
支持 --dry-run 只打印将要修改的项。
"""
from __future__ import annotations

import json
import shutil
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

OLD = "napcat-qq"
NEW = "snowluma-qq"
OLD_NAME = "QQ-NapCat"
NEW_NAME = "QQ-SnowLuma"

DATA_DIR = Path("/home/ubuntu/AstrBot/data")
CFG_PATH = DATA_DIR / "cmd_config.json"
DB_PATH = DATA_DIR / "data_v4.db"
WORKSPACES_DIR = DATA_DIR / "workspaces"
BACKUP_ROOT = Path("/home/ubuntu/ops/backups")
SKIP_COLUMNS = {
    ("conversations", "content"),
    ("platform_message_history", "content"),
}


def backup_paths() -> Path:
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    dest = BACKUP_ROOT / f"snowluma_migration_{ts}"
    dest.mkdir(parents=True, exist_ok=False)
    shutil.copy2(CFG_PATH, dest / "cmd_config.json")
    src = sqlite3.connect(DB_PATH)
    dst = sqlite3.connect(dest / "data_v4.db")
    with dst:
        src.backup(dst)
    dst.close()
    src.close()
    return dest


def migrate_config(dry_run: bool) -> None:
    raw = CFG_PATH.read_text(encoding="utf-8-sig")
    cfg = json.loads(raw)
    changed = []

    for plat in cfg.get("platform", []):
        if plat.get("id") == OLD:
            changed.append(f"platform.id {OLD}->{NEW}")
            plat["id"] = NEW
        if plat.get("name") == OLD_NAME:
            changed.append(f"platform.name {OLD_NAME}->{NEW_NAME}")
            plat["name"] = NEW_NAME

    wl = cfg.get("platform_settings", {}).get("id_whitelist", [])
    for i, entry in enumerate(wl):
        if isinstance(entry, str) and entry.startswith(OLD + ":"):
            wl[i] = NEW + entry[len(OLD):]
            changed.append(f"id_whitelist {entry}->{wl[i]}")

    if dry_run:
        print("[config] 将修改:", changed)
        return
    if changed:
        CFG_PATH.write_text(
            json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        print("[config] 已修改:", changed)
    else:
        print("[config] 无改动")


def migrate_db(dry_run: bool) -> None:
    db = sqlite3.connect(DB_PATH)
    db.row_factory = sqlite3.Row
    tables = [r[0] for r in db.execute("select name from sqlite_master where type='table'")]
    planned = []
    for t in tables:
        cols = [r[1] for r in db.execute(f"PRAGMA table_info({t})")]
        for c in cols:
            if (t, c) in SKIP_COLUMNS:
                continue
            n = db.execute(
                f"select count(*) from {t} where cast({c} as text) like ?", (f"%{OLD}%",)
            ).fetchone()[0]
            if n:
                planned.append((t, c, n))
    if dry_run:
        print("[db] 将修改:", planned)
        db.close()
        return
    with db:
        for t, c, _ in planned:
            db.execute(
                f"update {t} set {c} = replace({c}, ?, ?) where cast({c} as text) like ?",
                (OLD, NEW, f"%{OLD}%"),
            )
        print("[db] 已修改:", planned)
    left = []
    for t in tables:
        cols = [r[1] for r in db.execute(f"PRAGMA table_info({t})")]
        for c in cols:
            if (t, c) in SKIP_COLUMNS:
                continue
            n = db.execute(
                f"select count(*) from {t} where cast({c} as text) like ?", (f"%{OLD}%",)
            ).fetchone()[0]
            if n:
                left.append((t, c, n))
    if left:
        raise RuntimeError(f"DB 迁移后仍有残留: {left}")
    ok = db.execute("pragma integrity_check").fetchone()[0]
    db.close()
    if ok != "ok":
        raise RuntimeError(f"数据库完整性检查失败: {ok}")


def migrate_workspaces(dry_run: bool) -> list[tuple[str, str]]:
    pairs = []
    if not WORKSPACES_DIR.exists():
        return pairs
    for d in sorted(WORKSPACES_DIR.iterdir()):
        if d.is_dir() and d.name.startswith(OLD + "_"):
            target = WORKSPACES_DIR / (NEW + d.name[len(OLD):])
            pairs.append((str(d), str(target)))
    if dry_run:
        print("[workspaces] 将改名:", pairs)
        return pairs
    for src, dst in pairs:
        if Path(dst).exists():
            raise RuntimeError(f"目标工作区已存在: {dst}")
        Path(src).rename(dst)
    print("[workspaces] 已改名:", pairs)
    return pairs


def main() -> int:
    dry_run = "--dry-run" in sys.argv
    if dry_run:
        migrate_config(True)
        migrate_db(True)
        migrate_workspaces(True)
        return 0
    backup_dir = backup_paths()
    print(f"[backup] {backup_dir}")
    renamed: list[tuple[str, str]] = []
    try:
        migrate_config(False)
        migrate_db(False)
        renamed = migrate_workspaces(False)
        print("[done] 迁移完成")
        return 0
    except Exception as exc:
        print(f"[error] 迁移失败，开始回滚: {exc}")
        shutil.copy2(backup_dir / "cmd_config.json", CFG_PATH)
        for suffix in ("-wal", "-shm"):
            side = Path(str(DB_PATH) + suffix)
            if side.exists():
                side.unlink()
        shutil.copy2(backup_dir / "data_v4.db", DB_PATH)
        for src, dst in renamed:
            if Path(dst).exists() and not Path(src).exists():
                Path(dst).rename(src)
        print("[rollback] 已恢复配置与数据库")
        return 1


if __name__ == "__main__":
    sys.exit(main())
