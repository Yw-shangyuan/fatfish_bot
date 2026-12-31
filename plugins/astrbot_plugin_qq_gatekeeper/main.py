from __future__ import annotations

import asyncio
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
from datetime import datetime
from pathlib import Path

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star, register

PLUGIN_DIR = Path(__file__).resolve().parent
if str(PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(PLUGIN_DIR))

from gate_rules import (  # noqa: E402
    evaluate_llm_veto,
    evaluate_safety,
    is_command_text,
    quiet_active,
    read_mute_until,
)

DEFAULT_MODE_PERSONA_ID = "宇文尚元的蓝色大肥鱼"
DATA_DIR = "/home/ubuntu/AstrBot/data/plugin_data/astrbot_plugin_qq_gatekeeper"
GROUP_PREFS_FILE = os.path.join(DATA_DIR, "group_prefs.json")
CONTACTS_FILE = os.path.join(DATA_DIR, "contacts.json")
QQ_MUTE_FILE = "/home/ubuntu/.config/fatfish-sentinel/qq_mute"
_QQ_VIEW_DATA_DIR = "/home/ubuntu/AstrBot/data"
OLD_GROUP_PREFS_FILE = "/home/ubuntu/AstrBot/data/plugin_data/astrbot_plugin_bilibili_ai_bot/group_prefs.json"

_JSON_SAVE_LOCKS_GUARD = threading.Lock()

_JSON_SAVE_LOCKS = {}

MODE_OVERRIDE_WHITELIST = {'qq': {'BILI_SHARE_PARSE_AUTO_TRIGGER_ENABLED'}, 'bili': {'CUSTOM_SYSTEM_PROMPT', 'CUSTOM_REPLY_INSTRUCTION'}}


def _core_cfg(plugin, event):
    try:
        cfg = plugin.context.get_config(umo=event.unified_msg_origin)
    except Exception:
        try:
            cfg = plugin.context.get_config()
        except Exception:
            return None
    return cfg if isinstance(cfg, dict) else None

def _core_gate_state(plugin, event):
    cfg = _core_cfg(plugin, event)
    ps = (cfg or {}).get('platform_settings') or {}
    if not ps.get('enable_id_white_list'):
        return '主程序白名单：未启用（当前任何消息都不拦截）'
    deny = '开' if ps.get('id_whitelist_deny_when_empty') else '关'
    return f'主程序白名单：开 · 私聊 {len(_private_umos(ps))} 人 · 群 {len(_group_ids_in_wl(ps))} 个 · 空名单即全拒 {deny}'

def _group_ids_in_wl(ps):
    out = set()
    for item in (ps or {}).get('id_whitelist') or []:
        s = str(item).strip()
        if s.isdigit():
            out.add(s)
        elif ':GroupMessage:' in s:
            out.add(s.rsplit(':', 1)[-1])
    return out

def _private_umos(ps):
    out = {}
    for item in (ps or {}).get('id_whitelist') or []:
        s = str(item).strip()
        if not s or s.startswith('webchat:') or ':FriendMessage:' not in s:
            continue
        uid = s.rsplit(':', 1)[-1].strip()
        if uid:
            out[uid] = s
    return out


@register("astrbot_plugin_qq_gatekeeper", "FatFish", "纯规则 QQ 门卫与通道管理命令后端", "1.0.0")
class QQGatekeeper(Star):
    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.config = config
        self._rate_state = {"marks": [], "block_until": 0.0}
        self._modes_cache = {}
        os.makedirs(DATA_DIR, exist_ok=True)
        if not os.path.exists(GROUP_PREFS_FILE) and os.path.exists(OLD_GROUP_PREFS_FILE):
            shutil.copy2(OLD_GROUP_PREFS_FILE, GROUP_PREFS_FILE)
        schema_path = PLUGIN_DIR / "_conf_schema.json"
        try:
            schema = json.loads(schema_path.read_text(encoding="utf-8"))
            changed = False
            for key, meta in schema.items():
                if key not in self.config and isinstance(meta, dict) and "default" in meta:
                    self.config[key] = meta["default"]
                    changed = True
            if changed:
                self.config.save_config()
        except Exception as exc:
            logger.warning(f"[qq_gatekeeper] 初始化默认配置项跳过：{exc}")


    def _load_json(self, path, default=None):
        if default is None:
            default = {}
        try:
            if os.path.exists(path):
                with open(path, 'r', encoding='utf-8') as f:
                    return json.load(f)
        except Exception:
            pass
        return default

    def _save_json(self, path, data):
        target = os.path.abspath(os.fspath(path))
        parent = os.path.dirname(target)
        os.makedirs(parent, exist_ok=True)
        with _JSON_SAVE_LOCKS_GUARD:
            target_lock = _JSON_SAVE_LOCKS.setdefault(target, threading.Lock())
        with target_lock:
            fd, tmp_path = tempfile.mkstemp(prefix=f'.{os.path.basename(target)}.', suffix='.tmp', dir=parent, text=True)
            try:
                with os.fdopen(fd, 'w', encoding='utf-8') as f:
                    json.dump(data, f, ensure_ascii=False, indent=2)
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(tmp_path, target)
            finally:
                try:
                    os.unlink(tmp_path)
                except FileNotFoundError:
                    pass

    def _current_mode_key(self, side):
        key = str(self.config.get(f'{side.upper()}_MODE', '') or '').strip().lower()
        if not key and side == 'qq':
            key = str(self.config.get('CURRENT_MODE', '') or '').strip().lower()
        return key or 'normal'

    def _load_json(self, path, default=None):
        if default is None:
            default = {}
        try:
            if os.path.exists(path):
                with open(path, 'r', encoding='utf-8') as f:
                    return json.load(f)
        except Exception:
            pass
        return default

    async def _mode_apply(self, side, key):
        modes = self._modes_load(side, refresh=True)
        mode = modes.get(key)
        if not mode:
            return f'未知模式：{key}'
        notes = []
        if side == 'qq':
            prompt = str((mode.get('persona') or {}).get('system_prompt') or '').strip()
            if prompt:
                persona_id = str(self.config.get('MODE_PERSONA_ID', '') or DEFAULT_MODE_PERSONA_ID).strip()
                pm = getattr(self.context, 'persona_manager', None)
                if pm is None:
                    return '当前 AstrBot 未提供人格管理，无法热换人格。'
                try:
                    await pm.update_persona(persona_id, system_prompt=prompt)
                    notes.append('人格已换')
                except ValueError:
                    try:
                        await pm.create_persona(persona_id, prompt)
                        notes.append(f'人格「{persona_id}」不存在，已按模式文案创建')
                    except Exception as exc:
                        return f'人格更新失败：{exc}'
                except Exception as exc:
                    return f'人格更新失败：{exc}'
        changed = []
        whitelist = MODE_OVERRIDE_WHITELIST.get(side, set())
        for k, v in (mode.get('overrides') or {}).items():
            if k in whitelist:
                self.config[k] = v
                changed.append(k)
            else:
                logger.warning(f"[BiliBot] 模式「{mode.get('name')}」尝试覆盖非白名单键 {k}，已忽略")
        self.config[f'{side.upper()}_MODE'] = key
        self.config.save_config()
        self._modes_cache = None
        line = f"已切换到「{mode.get('name') or key}」"
        if notes:
            line += '（' + '，'.join(notes) + '）'
        if changed:
            line += '\n行为覆盖：' + '，'.join(changed)
        return line

    def _mode_find(self, modes, word):
        w = str(word or '').strip().lower()
        if not w:
            return None

        def all_names(key, cfg):
            return [key.lower(), str(cfg.get('name') or '').lower()] + [str(a).lower() for a in cfg.get('aliases') or []]
        for key, cfg in modes.items():
            if w in all_names(key, cfg):
                return key
        for key, cfg in modes.items():
            if any((n and n.startswith(w) for n in all_names(key, cfg))):
                return key
        return None

    async def _modes_command_text(self, event, side):
        parts = event.message_str.strip().split(maxsplit=1)
        modes = self._modes_load(side, refresh=True)
        cur = self._current_mode_key(side)
        label = '🐳 QQ 聊天' if side == 'qq' else '📺 B站'
        cmd = '/qq模式' if side == 'qq' else '/bili模式'
        if len(parts) < 2:
            lines = [f'{label} 可切换的模式：']
            for k, cfg in modes.items():
                mark = '  ← 当前' if k == cur else ''
                lines.append(f"  {cfg.get('name') or k}{mark}")
                if cfg.get('desc'):
                    lines.append(f"    {cfg['desc']}")
            lines += ['', f'用法: {cmd} <模式名>']
            return '\n'.join(lines)
        key = self._mode_find(modes, parts[1])
        if not key:
            names = '、'.join((str(c.get('name') or k) for k, c in modes.items()))
            return f'❌ 不认识的模式：{parts[1]}\n可选项：{names}'
        return await self._mode_apply(side, key)

    def _modes_dir(self, side):
        base = os.path.dirname(os.path.abspath(__file__))
        builtin = os.path.join(base, 'modes', side)
        override = os.path.join(DATA_DIR, 'modes', side)
        return [d for d in (builtin, override) if os.path.isdir(d)]

    def _modes_load(self, side, refresh=False):
        cache = getattr(self, '_modes_cache', None)
        if cache is None:
            cache = self._modes_cache = {}
        if not refresh and side in cache:
            return cache[side]
        modes = {}
        for d in self._modes_dir(side):
            for fn in sorted(os.listdir(d)):
                if not fn.endswith('.json'):
                    continue
                try:
                    with open(os.path.join(d, fn), encoding='utf-8') as f:
                        cfg = json.load(f)
                    key = str(cfg.get('key') or fn[:-5]).strip().lower()
                    if key and (isinstance(cfg.get('persona'), dict) or isinstance(cfg.get('overrides'), dict)):
                        modes[key] = cfg
                except Exception as exc:
                    logger.warning(f'[BiliBot] 模式文件加载失败 {side}/{fn}: {exc}')
        cache[side] = modes
        return modes

    @staticmethod
    def _qq_doc_title(metadata_json, idx):
        try:
            md = json.loads(metadata_json or '{}')
            fp = str(md.get('file_path') or md.get('title') or '')
            if fp:
                return os.path.splitext(os.path.basename(fp))[0]
        except Exception:
            pass
        return f'条目{idx}'

    def _qq_group_pref(self, gid, key, default):
        try:
            ent = (self._load_json(GROUP_PREFS_FILE, {}) or {}).get(str(gid)) or {}
            v = ent.get(key)
            return default if v is None else v
        except Exception:
            return default

    def _qq_group_pref_set(self, gid, key, value):
        prefs = dict(self._load_json(GROUP_PREFS_FILE, {}) or {})
        ent = dict(prefs.get(str(gid)) or {})
        if value is None:
            ent.pop(key, None)
        else:
            ent[key] = value
        if ent:
            prefs[str(gid)] = ent
        else:
            prefs.pop(str(gid), None)
        self._save_json(GROUP_PREFS_FILE, prefs)

    async def _qq_kb_list(self, kb_root):
        out = []
        for d in sorted(os.listdir(kb_root)):
            docdb = os.path.join(kb_root, d, 'doc.db')
            if not os.path.isfile(docdb):
                continue
            try:
                n = self._qq_view_ro(docdb, 'SELECT COUNT(*) FROM documents')[0][0]
                rows = self._qq_view_ro(docdb, 'SELECT metadata FROM documents ORDER BY id LIMIT 1')
                kbname = ''
                if rows:
                    try:
                        md = json.loads(rows[0][0] or '{}')
                        kbname = str(md.get('kb_name') or md.get('name') or '')
                        if not kbname and md.get('file_path'):
                            kbname = os.path.splitext(os.path.basename(str(md['file_path'])))[0]
                    except Exception:
                        pass
                out.append((d, kbname or f'kb-{d[:8]}', n))
            except Exception:
                out.append((d, f'kb-{d[:8]}', -1))
        return out

    def _qq_quiet_window(self):
        spec = str(self.config.get('QQ_QUIET_HOURS', '') or '').strip()
        if not spec or '-' not in spec:
            return (False, spec)
        try:
            sh, sm = (int(x) for x in spec.split('-', 1)[0].strip().split(':', 1))
            eh, em = (int(x) for x in spec.split('-', 1)[1].strip().split(':', 1))
            if not (0 <= sh <= 23 and 0 <= eh <= 23 and (0 <= sm <= 59) and (0 <= em <= 59)):
                return (False, spec)
        except Exception:
            return (False, spec)
        now = datetime.now()
        cur = now.hour * 60 + now.minute
        start, end = (sh * 60 + sm, eh * 60 + em)
        active = start <= cur < end if start < end else cur >= start or cur < end
        return (active, spec)

    def _qq_target_gid(self, event, toks):
        rest = list(toks)
        gid = ''
        if rest and str(rest[-1]).isdigit() and (len(str(rest[-1])) >= 4):
            gid = str(rest.pop())
        if not gid:
            try:
                gid = str(event.get_group_id() or '')
            except Exception:
                gid = ''
        return (gid, rest)

    def _qq_view_allowed(self, kind, name):
        key = 'QQ_VIEW_WHITELIST_PERSONAS' if kind == 'p' else 'QQ_VIEW_WHITELIST_KBS'
        return name in [str(x).strip() for x in self.config.get(key, []) or []]

    @staticmethod
    def _qq_view_chunks(text, size=1800):
        text = str(text or '').strip()
        return [text[i:i + size] for i in range(0, len(text), size)] or ['（空）']

    def _qq_view_ro(self, path, sql, args=()):
        con = sqlite3.connect(f'file:{path}?mode=ro', uri=True)
        try:
            return con.execute(sql, args).fetchall()
        finally:
            con.close()

    def _save_json(self, path, data):
        target = os.path.abspath(os.fspath(path))
        parent = os.path.dirname(target)
        os.makedirs(parent, exist_ok=True)
        with _JSON_SAVE_LOCKS_GUARD:
            target_lock = _JSON_SAVE_LOCKS.setdefault(target, threading.Lock())
        with target_lock:
            fd, tmp_path = tempfile.mkstemp(prefix=f'.{os.path.basename(target)}.', suffix='.tmp', dir=parent, text=True)
            try:
                with os.fdopen(fd, 'w', encoding='utf-8') as f:
                    json.dump(data, f, ensure_ascii=False, indent=2)
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(tmp_path, target)
            finally:
                try:
                    os.unlink(tmp_path)
                except FileNotFoundError:
                    pass

    async def api_cmd_qq_active(self, event: AstrMessageEvent):
        toks = event.message_str.strip().split(maxsplit=1)
        cur = int(self.config.get('QQ_ACTIVE_SCORE', 50) or 0)
        if len(toks) < 2 or not toks[1].strip().isdigit():
            yield event.plain_result(f'当前活跃值：{cur}/100（越低越爱答不理，越高有话就接）\n用法：/qq活跃 30')
            return
        v = max(0, min(100, int(toks[1].strip())))
        self.config['QQ_ACTIVE_SCORE'] = v
        self.config.save_config()
        mood = '进入高冷模式，装死本鲸专业得很' if v <= 30 else '放开手脚，有话就接' if v >= 70 else '中庸之道，咕噜'
        yield event.plain_result(f'✅ 活跃值已设为 {v}/100：{mood}')

    async def api_cmd_qq_ctx(self, event: AstrMessageEvent):
        toks = event.message_str.strip().split(maxsplit=1)
        cur = int(self.config.get('QQ_GROUP_OWNER_CTX', 5) or 0)
        if len(toks) < 2 or not toks[1].strip().isdigit():
            yield event.plain_result(f'当前群判定上下文上限：{cur} 条（默认带最近3条，5秒内连发的会全部压进上下文，总和不超本上限）\n用法：/qq上下文 5（0=不带上下文）')
            return
        v = max(0, min(10, int(toks[1].strip())))
        self.config['QQ_GROUP_OWNER_CTX'] = v
        self.config.save_config()
        yield event.plain_result(f'✅ 群判定上下文上限已设为 {v} 条')

    async def api_cmd_qq_group_forget(self, event: AstrMessageEvent):
        toks = event.message_str.strip().split()[1:]
        gid, _ = self._qq_target_gid(event, toks)
        if not gid:
            yield event.plain_result('本命令需在群内使用，或在尾部指定群号：/qq群忘记 123456')
            return
        prefs = dict(self._load_json(GROUP_PREFS_FILE, {}) or {})
        if gid in prefs:
            prefs.pop(gid)
            self._save_json(GROUP_PREFS_FILE, prefs)
            yield event.plain_result(f'✅ 群 {gid} 的专属配置已清空，恢复跟随全局')
        else:
            yield event.plain_result(f'群 {gid} 本来就没有专属配置')

    async def api_cmd_qq_group_localmute(self, event: AstrMessageEvent):
        toks = event.message_str.strip().split()[1:]
        gid, rest = self._qq_target_gid(event, toks)
        if not gid:
            yield event.plain_result('本命令需在群内使用，或在尾部指定群号：/qq群静音 开 123456')
            return
        arg = rest[0].strip() if rest else ''
        if arg in {'开', '开启', 'on', '1', '禁'}:
            self._qq_group_pref_set(gid, 'mute', True)
            yield event.plain_result(f'🔇 群 {gid} 已静音：群里说什么都不理，只有主人@肥鱼会回（命令不受影响）')
        elif arg in {'关', '关闭', 'off', '0'}:
            self._qq_group_pref_set(gid, 'mute', False)
            yield event.plain_result(f'🔊 群 {gid} 静音关闭（可单独豁免全局全禁；全局没开时此设置无感）')
        elif arg in {'默认', 'default'}:
            self._qq_group_pref_set(gid, 'mute', None)
            yield event.plain_result(f"✅ 群 {gid}：静音恢复跟随全局（当前全局={('🔇全禁' if self.config.get('QQ_GROUP_MUTE', False) else '🔊正常')}）")
        else:
            cur = bool(self._qq_group_pref(gid, 'mute', self.config.get('QQ_GROUP_MUTE', False)))
            yield event.plain_result(f"群 {gid} 当前静音：{('开' if cur else '关')}\n用法：/qq群静音 开（该群装死，主人@除外）| 关 | 默认 [群号]")

    async def api_cmd_qq_group_mute(self, event: AstrMessageEvent):
        toks = event.message_str.strip().split(maxsplit=1)
        cur = bool(self.config.get('QQ_GROUP_MUTE', False))
        if len(toks) < 2:
            yield event.plain_result(f"当前群聊回复：{('🔇 全禁（群里说什么都不理，@也不理）' if cur else '🔊 正常（按要@/静默规则回复）')}\n用法：/qq群聊 关（全禁）或 /qq群聊 开（恢复回复）")
            return
        arg = toks[1].strip()
        if arg in {'关', '关闭', 'off', '0', '禁'}:
            mute = True
        elif arg in {'开', '开启', 'on', '1'}:
            mute = False
        else:
            yield event.plain_result('❌ 用法：/qq群聊 开（恢复回复）或 /qq群聊 关（群里全禁）')
            return
        self.config['QQ_GROUP_MUTE'] = mute
        self.config.save_config()
        yield event.plain_result('🔇 群聊全禁已开启：群里说什么本鱼都装死，私聊和命令不受影响' if mute else '🔊 群聊回复已恢复：按要@和静默时段规则正常接话')

    async def api_cmd_qq_group_needat(self, event: AstrMessageEvent):
        toks = event.message_str.strip().split()[1:]
        gid, rest = self._qq_target_gid(event, toks)
        if not gid:
            yield event.plain_result('本命令需在群内使用，或在尾部指定群号：/qq群@ 开 123456')
            return
        arg = rest[0].strip() if rest else ''
        if arg in {'开', '开启', 'on', '1'}:
            self._qq_group_pref_set(gid, 'need_at', True)
            yield event.plain_result(f'✅ 群 {gid}：必须@肥鱼才接话（覆盖全局）')
        elif arg in {'关', '关闭', 'off', '0'}:
            self._qq_group_pref_set(gid, 'need_at', False)
            yield event.plain_result(f'✅ 群 {gid}：不用@也正常接话（覆盖全局）')
        elif arg in {'默认', 'default'}:
            self._qq_group_pref_set(gid, 'need_at', None)
            yield event.plain_result(f"✅ 群 {gid}：要@恢复跟随全局（当前全局={('开' if self.config.get('QQ_NEED_AT', False) else '关')}）")
        else:
            cur = bool(self._qq_group_pref(gid, 'need_at', self.config.get('QQ_NEED_AT', False)))
            yield event.plain_result(f"群 {gid} 当前要@：{('开' if cur else '关')}\n用法：/qq群@ 开（必须@才回）| 关（免@也回）| 默认（撤销覆盖）[群号]")

    async def api_cmd_qq_group_show(self, event: AstrMessageEvent):
        toks = event.message_str.strip().split()
        if len(toks) >= 2 and toks[1] == '列表':
            prefs = self._load_json(GROUP_PREFS_FILE, {}) or {}
            if not prefs:
                yield event.plain_result('📋 群级覆盖：（空）所有群都走全局配置\n改法：群里发 /qq群@ 、/qq群静音 、/qq群意愿 ，均支持「默认」撤销')
                return
            lines = [f'📋 群级覆盖（{len(prefs)} 个群）：']
            for gid, ent in prefs.items():
                rows = []
                if 'need_at' in ent:
                    rows.append('要@=' + ('开' if ent['need_at'] else '关'))
                if 'willing' in ent:
                    rows.append(f"意愿={ent['willing']}")
                if 'mute' in ent:
                    rows.append('静音=' + ('开' if ent['mute'] else '关'))
                lines.append(f"  {gid}：{'、'.join(rows) or '（空条目）'}")
            lines.append('整群清空：/qq群忘记 <群号>')
            yield event.plain_result('\n'.join(lines))
            return
        gid, _rest = self._qq_target_gid(event, toks)
        if not gid:
            yield event.plain_result('本命令需在群内使用，或在尾部指定群号：/qq群 123456；/qq群 列表 可总览全部覆盖')
            return
        ent = (self._load_json(GROUP_PREFS_FILE, {}) or {}).get(gid) or {}
        na_eff = bool(self._qq_group_pref(gid, 'need_at', self.config.get('QQ_NEED_AT', False)))
        mute_eff = bool(self._qq_group_pref(gid, 'mute', self.config.get('QQ_GROUP_MUTE', False)))
        w_eff = int(self._qq_group_pref(gid, 'willing', int(self.config.get('QQ_GROUP_GUEST_WILLING', 100) or 0)))
        src = '有专属覆盖' if ent else '跟随全局配置'
        yield event.plain_result(f"🏠 群 {gid} 生效配置（{src}）：\n  要@：{('开（没@不理）' if na_eff else '关（免@也回）')}\n  静音：{('开（仅主人@豁免）' if mute_eff else '关')}\n  群友意愿：{w_eff}/100（100=免检直回）\n改法：/qq群@ 开|关|默认 · /qq群静音 开|关|默认 · /qq群意愿 0-100|默认 · /qq群忘记")

    async def api_cmd_qq_group_willing(self, event: AstrMessageEvent):
        toks = event.message_str.strip().split()[1:]
        gid, rest = self._qq_target_gid(event, toks)
        if not gid:
            yield event.plain_result('本命令需在群内使用，或在尾部指定群号：/qq群意愿 80 123456')
            return
        arg = rest[0].strip() if rest else ''
        if arg in {'默认', 'default'}:
            self._qq_group_pref_set(gid, 'willing', None)
            yield event.plain_result(f"✅ 群 {gid}：群友意愿恢复跟随全局（当前全局={int(self.config.get('QQ_GROUP_GUEST_WILLING', 100) or 0)}/100）")
        elif arg.isdigit() and 0 <= int(arg) <= 100:
            self._qq_group_pref_set(gid, 'willing', int(arg))
            note = '（100=免检直回）' if int(arg) >= 100 else ''
            yield event.plain_result(f'✅ 群 {gid}：群友意愿覆盖为 {arg}/100{note}')
        else:
            cur = int(self._qq_group_pref(gid, 'willing', int(self.config.get('QQ_GROUP_GUEST_WILLING', 100) or 0)))
            yield event.plain_result(f'群 {gid} 当前群友意愿：{cur}/100\n用法：/qq群意愿 0-100（100=免检直回，0=低价值闲聊全装死）| 默认 [群号]')

    async def api_cmd_qq_guest_willing(self, event: AstrMessageEvent):
        toks = event.message_str.strip().split(maxsplit=1)
        cur = int(self.config.get('QQ_GROUP_GUEST_WILLING', 100) or 0)
        if len(toks) < 2 or not toks[1].strip().isdigit():
            yield event.plain_result(f'当前群聊群友意愿值：{cur}/100（100=群友消息都回；低于100只回价值分>{100 - cur}的，被@必高分）\n用法：/qq群友意愿 60（评分自动带群上下文，同群友消息5秒内只判一次；主人消息不受此值影响）')
            return
        v = max(0, min(100, int(toks[1].strip())))
        self.config['QQ_GROUP_GUEST_WILLING'] = v
        self.config.save_config()
        mood = '群友说啥都接' if v >= 100 else '挑有价值的接，闲聊装死' if v > 0 else '群里对群友彻底装死（@也没用）'
        yield event.plain_result(f'✅ 群聊群友意愿值已设为 {v}/100（回话门槛：价值分>{100 - v}）：{mood}')

    async def api_cmd_qq_kb(self, event: AstrMessageEvent):
        try:
            if event.get_group_id():
                yield event.plain_result('🔒 仅支持主人私聊查看知识库，喵~')
                return
        except Exception:
            pass
        kb_root = os.path.join(_QQ_VIEW_DATA_DIR, 'knowledge_base')
        if not os.path.isdir(kb_root):
            yield event.plain_result('❌ 未找到知识库目录 knowledge_base')
            return
        toks = event.message_str.strip().split(maxsplit=2)
        kbs = await asyncio.to_thread(self._qq_kb_list, kb_root)
        if not kbs:
            yield event.plain_result('📚 还没有任何知识库')
            return
        if len(toks) < 2:
            lines = ['📚 知识库列表（🔓白名单内可查）：']
            for kb_id, kbname, n in kbs:
                lock = '🔓' if self._qq_view_allowed('k', kbname) or self._qq_view_allowed('k', kb_id) else '🔒'
                lines.append(f"{lock} {kbname}（{(n if n >= 0 else '?')}篇，{kb_id[:8]}）")
            lines.append('查看：/qq知识库 <库名> [编号]（管理：/qq白名单）')
            yield event.plain_result('\n'.join(lines))
            return
        target = toks[1].strip()
        hit = next(((k, nm, n) for k, nm, n in kbs if nm == target or k == target or k.startswith(target)), None)
        if not hit:
            yield event.plain_result(f'❌ 没有名为「{target}」的知识库')
            return
        kb_id, kbname, _ = hit
        if not (self._qq_view_allowed('k', kbname) or self._qq_view_allowed('k', kb_id)):
            yield event.plain_result(f'🔒 此条目不可查看。主人可先添加：/qq白名单 +知识库:{kbname}')
            return
        docdb = os.path.join(kb_root, kb_id, 'doc.db')
        if len(toks) < 3:
            docs = await asyncio.to_thread(self._qq_view_ro, docdb, 'SELECT id, substr(text,1,40), metadata FROM documents ORDER BY id')
            lines = [f'📚「{kbname}」共 {len(docs)} 条：']
            for did, prev, md in docs:
                lines.append(f"{did}. {self._qq_doc_title(md, did)}｜{str(prev or '').replace(chr(10), ' ')[:36]}…")
            lines.append('查看全文：/qq知识库 ' + target + ' <编号>')
            yield event.plain_result('\n'.join(lines))
            return
        if not toks[2].strip().isdigit():
            yield event.plain_result('❌ 编号要用数字，例：/qq知识库 大肥鱼人设 3')
            return
        doc = await asyncio.to_thread(self._qq_view_ro, docdb, 'SELECT text FROM documents WHERE id=?', (int(toks[2].strip()),))
        if not doc:
            yield event.plain_result('❌ 没有这个编号的文档')
            return
        for chunk in self._qq_view_chunks(doc[0][0]):
            yield event.plain_result(chunk)

    async def api_cmd_qq_mode(self, event: AstrMessageEvent):
        yield event.plain_result(await self._modes_command_text(event, 'qq'))

    async def api_cmd_qq_needat(self, event: AstrMessageEvent):
        toks = event.message_str.strip().split(maxsplit=1)
        cur = bool(self.config.get('QQ_NEED_AT', False))
        if len(toks) < 2:
            yield event.plain_result(f"当前群聊要@：{('✅ 开' if cur else '关')}\n用法：/qq要@ 开（群里没@肥鱼一律装死，私聊不受影响）或 /qq要@ 关")
            return
        arg = toks[1].strip()
        if arg in {'开', '开启', 'on', '1'}:
            on = True
        elif arg in {'关', '关闭', 'off', '0'}:
            on = False
        else:
            yield event.plain_result('❌ 用法：/qq要@ 开 或 /qq要@ 关')
            return
        self.config['QQ_NEED_AT'] = on
        self.config.save_config()
        yield event.plain_result('✅ 群聊要@已开启：没 @ 肥鱼的话人家装死给你看，喵~' if on else '✅ 群聊要@已关闭：恢复自由搭话模式')

    async def api_cmd_qq_persona(self, event: AstrMessageEvent):
        try:
            if event.get_group_id():
                yield event.plain_result('🔒 仅支持主人私聊查看，防止人设发到群里被围观，喵~')
                return
        except Exception:
            pass
        db = os.path.join(_QQ_VIEW_DATA_DIR, 'data_v4.db')
        if not os.path.isfile(db):
            yield event.plain_result('❌ 找不到 AstrBot 主库 data_v4.db')
            return
        toks = event.message_str.strip().split(maxsplit=1)
        cur = str(self.config.get('MODE_PERSONA_ID', '') or '')
        try:
            rows = await asyncio.to_thread(self._qq_view_ro, db, 'SELECT persona_id, LENGTH(system_prompt) FROM personas ORDER BY persona_id')
        except Exception as exc:
            yield event.plain_result(f'❌ 读取失败：{str(exc)[:80]}')
            return
        if len(toks) < 2:
            lines = ['🎭 AstrBot 人格列表（🔓白名单内可查 / 🔒不可查）：']
            for pid, plen in rows:
                lines.append(f"{('🐟' if pid == cur else '・')}{('🔓' if self._qq_view_allowed('p', pid) else '🔒')} {pid}（{plen}字）")
            lines.append('查看：/qq人格 <名字>（仅限白名单，管理：/qq白名单）')
            yield event.plain_result('\n'.join(lines))
            return
        name = toks[1].strip()
        if not any((r[0] == name for r in rows)):
            yield event.plain_result(f'❌ 没有名为「{name}」的人格')
            return
        if not self._qq_view_allowed('p', name):
            yield event.plain_result(f'🔒 此条目不可查看。主人可先添加：/qq白名单 +人格:{name}')
            return
        pr = await asyncio.to_thread(self._qq_view_ro, db, 'SELECT system_prompt FROM personas WHERE persona_id=?', (name,))
        if not pr:
            yield event.plain_result('❌ 查询失败')
            return
        yield event.plain_result(f'🎭 人格「{name}」system_prompt：')
        for chunk in self._qq_view_chunks(pr[0][0]):
            yield event.plain_result(chunk)

    async def api_cmd_qq_quiet(self, event: AstrMessageEvent):
        toks = event.message_str.strip().split(maxsplit=1)
        if len(toks) < 2:
            active, spec = self._qq_quiet_window()
            yield event.plain_result(f"当前静默时段：{spec or '关'}{('（现在就在窗口内）' if active else '')}\n用法：/qq静默 23:30-08:00（支持跨午夜）或 /qq静默 关")
            return
        arg = toks[1].strip()
        if arg in {'关', '关闭', 'off', '0'}:
            self.config['QQ_QUIET_HOURS'] = ''
            self.config.save_config()
            yield event.plain_result('✅ 静默时段已关闭，肥鱼恢复全天活动')
            return
        spec = arg.replace('—', '-').replace('~', '-')
        halves = spec.split('-', 1)
        fmt = ''
        ok = len(halves) == 2
        if ok:
            try:
                sh, sm = (int(x) for x in halves[0].strip().split(':', 1))
                eh, em = (int(x) for x in halves[1].strip().split(':', 1))
                ok = 0 <= sh <= 23 and 0 <= eh <= 23 and (0 <= sm <= 59) and (0 <= em <= 59)
                if ok:
                    fmt = f'{sh:02d}:{sm:02d}-{eh:02d}:{em:02d}'
            except Exception:
                ok = False
        if not ok:
            yield event.plain_result('❌ 时间格式不对，示例：/qq静默 23:30-08:00（支持跨午夜）')
            return
        self.config['QQ_QUIET_HOURS'] = fmt
        self.config.save_config()
        active, _ = self._qq_quiet_window()
        yield event.plain_result(f"✅ 静默时段已设为 {fmt}（仅群聊，私聊豁免）{('; 当前正处于窗口内，立刻开始装死' if active else '')}")

    async def api_cmd_qq_settings(self, event: AstrMessageEvent):
        quiet_active, quiet_spec = self._qq_quiet_window()
        per_min = int(self.config.get('QQ_RATE_PER_MIN', 0) or 0)
        cooldown = int(self.config.get('QQ_RATE_COOLDOWN_SEC', 0) or 0)
        lines = ['🎛️ 肥鱼 QQ 风控配置：', f"静默时段：{quiet_spec or '关'}{(' ← 当前在窗口内，群里装死中' if quiet_active else '')}（改法：/qq静默 23:30-08:00 或 /qq静默 关）", f"活跃值：{int(self.config.get('QQ_ACTIVE_SCORE', 50) or 0)}/100，越高越爱搭话（改法：/qq活跃 30）", f"限流：{('关' if per_min <= 0 else f'每分钟最多 {per_min} 条，超限冷却 {cooldown} 秒')}（改法：/qq限流 2 180 或 /qq限流 0 0）", f"群聊要@：{('✅ 开（没@肥鱼一律不理，含主人）' if self.config.get('QQ_NEED_AT', False) else '关')}（改法：/qq要@ 开/关）", f"群聊回复：{('🔇 全禁（群里说什么都不理）' if self.config.get('QQ_GROUP_MUTE', False) else '🔊 正常')}（改法：/qq群聊 开/关）", f"群聊主人意愿：{int(self.config.get('QQ_GROUP_OWNER_WILLING', 100) or 0)}/100（100=必回，低于100按消息价值评分，判定自带上下文、同群5秒只判一次；改法：/qq意愿 80）", f"群聊群友意愿：{int(self.config.get('QQ_GROUP_GUEST_WILLING', 100) or 0)}/100（100=都回，低于100低价值群友闲聊装死且零花费；改法：/qq群友意愿 60）", f"群判定上下文：上限 {int(self.config.get('QQ_GROUP_OWNER_CTX', 5) or 0)} 条（默认带最近3条，5秒内连发的会全部压进上下文；改法：/qq上下文 5）", f'群级覆盖：{len(self._load_json(GROUP_PREFS_FILE, {}) or {})} 个群有专属设置（/qq群 列表；单群：/qq群@ /qq群静音 /qq群意愿）', f'私聊闸门：{_core_gate_state(self, event)}（/qq联系人 管理）', f"当前 QQ 模式：{self.config.get('QQ_MODE', 'normal')}（改法：/qq模式）", '注：静默与要@只限制群聊，私聊永远理主人；/ 开头命令永远放行。']
        yield event.plain_result('\n'.join(lines))

    async def api_cmd_qq_viewlist(self, event: AstrMessageEvent):
        pk = 'QQ_VIEW_WHITELIST_PERSONAS'
        kk = 'QQ_VIEW_WHITELIST_KBS'
        toks = event.message_str.strip().split(maxsplit=1)
        if len(toks) < 2:
            p = self.config.get(pk, []) or []
            k = self.config.get(kk, []) or []
            yield event.plain_result(f"🗝️ 查看白名单（为空=什么都不可查看）\n人格：{('、'.join(p) if p else '（空）')}\n知识库：{('、'.join(k) if k else '（空）')}\n用法：/qq白名单 +人格:<名> 或 -人格:<名>；知识库同理（/qq白名单 +知识库:<名>）")
            return
        arg = toks[1].strip().replace('：', ':', 1)
        if arg[:1] not in {'+', '-'} or ':' not in arg:
            yield event.plain_result('❌ 用法：/qq白名单 +人格:<名> / -知识库:<名>')
            return
        sign = arg[0]
        kind = arg[1:arg.index(':')]
        name = arg[arg.index(':') + 1:].strip()
        key = pk if kind in {'人格', '人设'} else kk if kind in {'知识库', '库'} else ''
        if not key or not name:
            yield event.plain_result('❌ 类别只支持 人格/人设/知识库/库')
            return
        cur = [str(x).strip() for x in self.config.get(key, []) or []]
        if sign == '+':
            if name not in cur:
                cur.append(name)
        else:
            cur = [x for x in cur if x != name]
        self.config[key] = cur
        self.config.save_config()
        yield event.plain_result(f"✅ 已{('加入' if sign == '+' else '移出')}白名单：{name}")

    async def api_cmd_qq_willing(self, event: AstrMessageEvent):
        toks = event.message_str.strip().split(maxsplit=1)
        cur = int(self.config.get('QQ_GROUP_OWNER_WILLING', 100) or 0)
        if len(toks) < 2 or not toks[1].strip().isdigit():
            yield event.plain_result(f'当前群聊主人意愿值：{cur}/100（100=必回；低于100只回价值分>{100 - cur}的群消息）\n用法：/qq意愿 80（评分自动带群上下文，同群5秒内只判一次；私聊不受影响）')
            return
        v = max(0, min(100, int(toks[1].strip())))
        self.config['QQ_GROUP_OWNER_WILLING'] = v
        self.config.save_config()
        mood = '群里句句必回主人' if v >= 100 else '按消息价值挑着回' if v > 0 else '群里对主人装死（命令除外）'
        yield event.plain_result(f'✅ 群聊主人意愿值已设为 {v}/100（回话门槛：价值分>{100 - v}）：{mood}')

    def api_get_rate(self):
        return (int(self.config.get('QQ_RATE_PER_MIN', 0) or 0), int(self.config.get('QQ_RATE_COOLDOWN_SEC', 0) or 0))

    def api_set_rate(self, per: int, cool: int) -> None:
        self.config['QQ_RATE_PER_MIN'] = per
        self.config['QQ_RATE_COOLDOWN_SEC'] = cool
        self._qq_rate_marks = []
        self._qq_rate_block_until = 0.0
        self.config.save_config()

    async def _read_prefs(self) -> dict:
        try:
            return await asyncio.to_thread(self._load_json, GROUP_PREFS_FILE, {}) or {}
        except Exception:
            return {}

    @staticmethod
    def _is_qq_event(event) -> bool:
        try:
            pn = str(event.get_platform_name() or "").lower()
            pi = str(event.get_platform_id() or "").lower()
            if pn in {"aiocqhttp", "qq", "napcat"} or pi in {"snowluma-qq", "aiocqhttp", "napcat-qq", "qq"}:
                return True
            return False
        except Exception:
            return False

    @filter.event_message_type(filter.EventMessageType.ALL, priority=9999)
    async def on_qq_mute_gate(self, event: AstrMessageEvent) -> None:
        if not self._is_qq_event(event):
            return
        until = read_mute_until(QQ_MUTE_FILE)
        if until is not None:
            event.stop_event()
            logger.info(f"[qq_gatekeeper] QQ mute active ({int(until - time.time())}s left)")

    @filter.event_message_type(filter.EventMessageType.ALL, priority=65)
    async def on_qq_safety_gate(self, event: AstrMessageEvent) -> None:
        if not self.config.get("enable_rules", True):
            return
        if not self._is_qq_event(event):
            return
        first_text = ""
        try:
            for comp in event.get_messages() or []:
                t = getattr(comp, "text", None)
                if t is not None and str(t).strip():
                    first_text = str(t)
                    break
        except Exception:
            first_text = ""
        if is_command_text(event.message_str, first_text):
            return
        raw_ts = 0.0
        try:
            raw = getattr(event.message_obj, "raw_message", None)
            raw_ts = float(raw.get("time", 0) or 0) if hasattr(raw, "get") else 0.0
        except Exception:
            raw_ts = 0.0
        prefs = await self._read_prefs()
        drop, reason = evaluate_safety(
            self.config, prefs, self._rate_state,
            is_group=bool(event.get_group_id()),
            gid=str(event.get_group_id() or ""),
            is_admin=bool(event.is_admin()),
            is_at=bool(event.is_at_or_wake_command),
            raw_ts=raw_ts, now=time.time(),
        )
        if drop:
            event.stop_event()
            logger.info(f"[qq_gatekeeper] drop by rule: {reason}")

    @filter.on_llm_request()
    async def on_llm_rule_veto(self, event: AstrMessageEvent, req) -> None:
        if not self.config.get("enable_rules", True):
            return
        if not self._is_qq_event(event) or not event.get_group_id():
            return
        prefs = await self._read_prefs()
        drop, reason = evaluate_llm_veto(
            self.config, prefs, is_group=True,
            gid=str(event.get_group_id()),
            is_admin=bool(event.is_admin()),
            is_at=bool(event.is_at_or_wake_command),
        )
        if drop:
            event.stop_event()
            logger.info(f"[qq_gatekeeper] LLM rule veto: {reason}")

    async def terminate(self) -> None:
        logger.info("[qq_gatekeeper] unloaded")

